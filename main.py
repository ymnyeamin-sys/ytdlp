"""
YouTube 360p search and download API (yt-dlp + Flask).

    GET /api/search?q=<words or YouTube link>    header: X-API-Key
    GET /api/direct?q=<YouTube link or id>       header: X-API-Key
    GET /api/prepare?q=<id>&size=orig|240|360&title=<t>   header: X-API-Key
                                                 gets the file ready in the background
    GET /dl/<id>/<token>/<name>.mp4              signed link, valid 6 hours
                                                 add ?play=1 to play online
                                                 add ?size=240 (320x240) or ?size=360 (480x360),
                                                 stretched to fill

Railway variables:
    API_KEY      required. A long random secret. Keep it on your server only.
    YT_COOKIES_B64 optional. base64 of a cookies.txt from a SPARE Google account.
    YT_PROXY     optional. Proxy used to reach YouTube.
    MAX_MINUTES  optional. Longest video allowed (default 60).
    MAX_PER_HOUR optional. New videos downloaded per hour, all users (default 30).
"""

import base64
import contextlib
import hashlib
import hmac
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import defaultdict, deque
from urllib.parse import parse_qs, urlparse

from flask import Flask, jsonify, request, send_file
from werkzeug.middleware.proxy_fix import ProxyFix
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

app = Flask(__name__)
# Railway terminates HTTPS in front of us; this keeps download links https.
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.json.ensure_ascii = False

API_KEY = os.environ.get("API_KEY", "").strip()
MAX_MINUTES = int(os.environ.get("MAX_MINUTES", "60"))
MAX_PER_HOUR = int(os.environ.get("MAX_PER_HOUR", "30"))

# Secrets for YouTube's "confirm you're not a bot" block. Set them in Railway only.
YT_COOKIES = base64.b64decode(os.environ.get("YT_COOKIES_B64", "").strip())
YT_PROXY = os.environ.get("YT_PROXY", "").strip()

CACHE_DIR = os.path.join(tempfile.gettempdir(), "ytcache")
CACHE_SECONDS = 6 * 60 * 60
CACHE_BYTES = 800 * 1024 * 1024
LINK_SECONDS = 6 * 60 * 60

# 18 = 360p mp4 (video+audio in one file). Fallbacks stay at <=360p.
FORMAT_360P = "18/best[height<=360][ext=mp4]/best[height<=360]/worst"

# Player clients to try in order (no cookies needed).
CLIENT_ORDER = [["android_vr"], ["tv"], ["mweb"], ["web_safari"], ["ios"], ["web_embedded"], None]

VIDEO_ID_RE = re.compile(r"^[\w\-]{11}$", re.ASCII)


class Refused(Exception):
    """A video we will not download (too long, or live)."""


# ---------------------------------------------------------------- limits

_hits = defaultdict(deque)
_hits_lock = threading.Lock()


def recent(name, seconds):
    with _hits_lock:
        q = _hits[name]
        while q and q[0] < time.time() - seconds:
            q.popleft()
        return len(q)


def record(name):
    with _hits_lock:
        _hits[name].append(time.time())


# ---------------------------------------------------------------- keys

def sign(text):
    return hmac.new(API_KEY.encode(), text.encode(), hashlib.sha256).hexdigest()[:24]


def same(a, b):
    return hmac.compare_digest(a.encode(), b.encode())


def make_token(vid):
    # The download link carries its own permission, so the phone can use it
    # directly without ever seeing the API key.
    expires = int(time.time()) + LINK_SECONDS
    return f"{expires}-{sign(f'{vid}:{expires}')}"


def token_ok(vid, token):
    expires, _, signature = token.partition("-")
    if not API_KEY or not expires.isdigit() or int(expires) < time.time():
        return False
    return same(signature, sign(f"{vid}:{expires}"))


# ---------------------------------------------------------------- YouTube

def video_id(text):
    """Return the video id if text is a YouTube link, else None."""
    text = text.strip()
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    try:
        u = urlparse(text)
        host = (u.hostname or "").lower()
    except ValueError:
        return None
    host = re.sub(r"^(www|m|music)\.", "", host)
    vid = ""
    if host == "youtu.be":
        vid = u.path.strip("/").split("/")[0]
    elif host == "youtube.com":
        if u.path == "/watch":
            vid = parse_qs(u.query).get("v", [""])[0]
        else:
            parts = u.path.strip("/").split("/")
            if len(parts) > 1 and parts[0] in ("shorts", "live", "embed"):
                vid = parts[1]
    return vid if VIDEO_ID_RE.match(vid) else None


@contextlib.contextmanager
def youtube(opts):
    """YoutubeDL with the optional proxy and cookies added."""
    opts = dict(opts)
    if YT_PROXY:
        opts["proxy"] = YT_PROXY
    if not YT_COOKIES:
        with YoutubeDL(opts) as ydl:
            yield ydl
        return
    # yt-dlp writes back to the cookie file, so each call gets its own copy.
    with tempfile.TemporaryDirectory() as folder:
        opts["cookiefile"] = os.path.join(folder, "cookies.txt")
        with open(opts["cookiefile"], "wb") as f:
            f.write(YT_COOKIES)
        with YoutubeDL(opts) as ydl:
            yield ydl


def entry(e):
    seconds = int(e.get("duration") or 0)
    vid = e["id"]
    title = e.get("title") or vid
    # Old phones handle plain English file names best.
    slug = re.sub(r"[^A-Za-z0-9]+", "_", title).strip("_")[:30] or vid
    too_long = seconds > MAX_MINUTES * 60
    link = None if too_long else f"{request.url_root}dl/{vid}/{make_token(vid)}/{slug}.mp4"
    return {
        "id": vid,
        "title": title,
        "channel": e.get("channel") or e.get("uploader") or "",
        "duration": seconds,
        "thumbnail": f"https://i.ytimg.com/vi/{vid}/default.jpg",
        "download_url": link,
        "download_240_url": link + "?size=240" if link else None,
        "download_480_url": link + "?size=360" if link else None,
    }


def search(query):
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "socket_timeout": 20}
    with youtube(opts) as ydl:
        info = ydl.extract_info(f"ytsearch10:{query}", download=False)
    return [entry(e) for e in info.get("entries") or [] if VIDEO_ID_RE.match(e.get("id") or "")]


def lookup(vid):
    """Details of one video, for when the query is a YouTube link."""
    for clients in CLIENT_ORDER:
        opts = {"quiet": True, "no_warnings": True, "socket_timeout": 20,
                "ignore_no_formats_error": True}
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        try:
            with youtube(opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}",
                                        download=False, process=False)
            return [entry({**info, "id": vid})]
        except DownloadError:
            continue
    raise DownloadError("Video paoa gelo na.")


def check_allowed(info, *, incomplete=False):
    if info.get("is_live"):
        raise Refused("Live video download kora jay na.")
    if (info.get("duration") or 0) > MAX_MINUTES * 60:
        raise Refused(f"Video ta {MAX_MINUTES} minute er cheye boro.")
    return None


_video_locks = defaultdict(threading.Lock)
_slots = threading.Semaphore(2)  # at most 2 downloads from YouTube at once


_convert_slot = threading.Semaphore(1)  # converting uses a lot of CPU


# size -> (width, height, video bitrate)
SIZES = {"240": (320, 240, "350k"), "360": (480, 360, "700k")}


def full_screen_video(vid, size):
    """A 320x240 or 480x360 copy, stretched to fill with no black bars."""
    width, height, bitrate = SIZES[size]
    name = f"{vid}_{size}"
    final = os.path.join(CACHE_DIR, f"{name}.mp4")
    if os.path.exists(final):
        return final
    source = fetch_video(vid)
    with _video_locks[name]:
        if os.path.exists(final):
            return final
        work = tempfile.mkdtemp(prefix="ytsmall_")
        out = os.path.join(work, "small.mp4")
        # MPEG-4 Simple Profile + AAC is what cheap phones are most likely to play.
        command = [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", source,
            "-vf", f"scale={width}:{height},setsar=1",
            "-r", "20", "-c:v", "mpeg4", "-b:v", bitrate, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart", "-threads", "2", out,
        ]
        try:
            with _convert_slot:
                subprocess.run(command, check=True, capture_output=True, timeout=900)
            shutil.move(out, final)
        except (OSError, subprocess.SubprocessError) as e:
            app.logger.error("convert failed for %s: %s", vid, getattr(e, "stderr", e))
            raise DownloadError("Video choto kora gelo na.")
        finally:
            shutil.rmtree(work, ignore_errors=True)
        clean_cache(keep=final)
        return final


def clean_cache(keep=None):
    files = []
    for name in os.listdir(CACHE_DIR):
        path = os.path.join(CACHE_DIR, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, path))
    total = sum(f[1] for f in files)
    for mtime, size, path in sorted(files):
        if path != keep and (mtime < time.time() - CACHE_SECONDS or total > CACHE_BYTES):
            try:
                os.remove(path)
                total -= size
            except OSError:
                pass


def reason(errors):
    """A short cause the phone can show. Full errors are in the Railway log."""
    text = " ".join(errors).lower()
    for words, message in (
        (("not a bot", "sign in to confirm your"), "(YouTube bot check: cookies dorkar)"),
        (("country", "location"), "(Server er deshe ei video bondho)"),
        (("members-only", "members on", "premium", "purchase"), "(Members/paid video)"),
        (("confirm your age", "age-restricted"), "(Age restricted video)"),
        (("private video",), "(Private video)"),
        (("429", "too many requests"), "(YouTube server ke block koreche, pore try korun)"),
    ):
        if any(w in text for w in words):
            return message
    return "(Karon Railway log e dekhun)"


def fetch_video(vid):
    """Download the 360p file into the cache (once) and return its path."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    final = os.path.join(CACHE_DIR, f"{vid}.mp4")
    with _video_locks[vid]:
        if os.path.exists(final):
            return final
        if recent("downloads", 3600) >= MAX_PER_HOUR:
            raise Refused("Onek download hoyeche. 1 ghonta pore abar try koren.")
        record("downloads")
        errors = []
        with _slots:
            clean_cache()
            for clients in CLIENT_ORDER:
                work = tempfile.mkdtemp(prefix="ytdl_")
                opts = {
                    "quiet": True,
                    "no_warnings": True,
                    "noplaylist": True,
                    "format": FORMAT_360P,
                    "socket_timeout": 20,
                    "retries": 2,
                    "http_chunk_size": 10 * 1024 * 1024,
                    "match_filter": check_allowed,
                    "outtmpl": os.path.join(work, "%(id)s.%(ext)s"),
                }
                if clients:
                    opts["extractor_args"] = {"youtube": {"player_client": clients}}
                try:
                    with youtube(opts) as ydl:
                        info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=True)
                        path = ydl.prepare_filename(info)
                    if not os.path.exists(path):
                        raise DownloadError("File was not created")
                    shutil.move(path, final)
                    os.utime(final)
                    clean_cache(keep=final)
                    return final
                except DownloadError as e:
                    errors.append(str(e)[:150])
                finally:
                    shutil.rmtree(work, ignore_errors=True)
        app.logger.error("download failed for %s: %s", vid, errors)
        raise DownloadError("YouTube theke video ana gelo na. " + reason(errors))


# ---------------------------------------------------------------- background jobs

# The phone must never wait for YouTube or ffmpeg while downloading, so files
# are made ready first and only then handed out.
_jobs = {}  # (vid, size) -> {"error": str or None, "done": time or None}
_jobs_lock = threading.Lock()


def cached_path(vid, size):
    name = f"{vid}_{size}.mp4" if size else f"{vid}.mp4"
    return os.path.join(CACHE_DIR, name)


def run_job(vid, size, job):
    try:
        if size:
            full_screen_video(vid, size)
        else:
            fetch_video(vid)
    except (Refused, DownloadError) as e:
        job["error"] = str(e)
    except Exception:
        app.logger.exception("job failed for %s", vid)
        job["error"] = "Video toiri kora gelo na."
    finally:
        job["done"] = time.time()


def prepare(vid, size):
    """Start making the file if needed. Returns (status, error)."""
    if os.path.exists(cached_path(vid, size)):
        return "ready", None
    with _jobs_lock:
        job = _jobs.get((vid, size))
        # Show a failure for 30 seconds, after that a new request tries again.
        if job and job["done"] and (not job["error"] or time.time() - job["done"] > 30):
            job = None
        if not job:
            job = _jobs[(vid, size)] = {"error": None, "done": None}
            threading.Thread(target=run_job, args=(vid, size, job), daemon=True).start()
    if job["error"]:
        return "error", job["error"]
    return "working", None


# ---------------------------------------------------------------- routes

def fail(message, status):
    return jsonify({"error": message}), status


@app.route("/")
@app.route("/health")
def health():
    return jsonify({"status": "ok", "quality": "360p"})


@app.route("/api/search")
def api_search():
    if not API_KEY:
        return fail("Railway te API_KEY variable set koren.", 503)
    if not same(request.headers.get("X-API-Key", ""), API_KEY):
        return fail("Vul API key", 401)
    q = request.args.get("q", "").strip()[:200]
    if not q:
        return fail("'q' dorkar", 400)
    vid = video_id(q)
    try:
        results = lookup(vid) if vid else search(q)
    except DownloadError:
        app.logger.exception("search failed")
        return fail("Search kaj korlo na. Abar try koren.", 502)
    return jsonify({"results": results})


def direct_url(vid):
    """YouTube's own 360p file address (one file with video and audio)."""
    for clients in CLIENT_ORDER:
        opts = {"quiet": True, "no_warnings": True, "socket_timeout": 20,
                "format": "18/best[height<=360][protocol^=http][vcodec!=none][acodec!=none]"}
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        try:
            with youtube(opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
        except DownloadError as e:
            app.logger.warning("direct url failed for %s: %s", vid, str(e)[:300])
            continue
        check_allowed(info)
        if info.get("url"):
            return info
    raise DownloadError("Direct link paoa gelo na.")


@app.route("/api/direct")
def api_direct():
    if not API_KEY:
        return fail("Railway te API_KEY variable set koren.", 503)
    if not same(request.headers.get("X-API-Key", ""), API_KEY):
        return fail("Vul API key", 401)
    q = request.args.get("q", "").strip()
    vid = q if VIDEO_ID_RE.match(q) else video_id(q)
    if not vid:
        return fail("YouTube link ba video id din", 400)
    try:
        info = direct_url(vid)
    except Refused as e:
        return fail(str(e), 400)
    except DownloadError as e:
        return fail(str(e), 502)
    item = entry({**info, "id": vid})
    # direct_url is YouTube's own link. It is usually tied to this server's
    # IP address, so play_url / download_url are the reliable ones.
    item["direct_url"] = info["url"]
    item["play_url"] = item["download_url"] + "?play=1" if item["download_url"] else None
    return jsonify(item)


@app.route("/api/prepare")
def api_prepare():
    if not API_KEY:
        return fail("Railway te API_KEY variable set koren.", 503)
    if not same(request.headers.get("X-API-Key", ""), API_KEY):
        return fail("Vul API key", 401)
    vid = request.args.get("q", "").strip()
    if not VIDEO_ID_RE.match(vid):
        return fail("Video id din", 400)
    size = request.args.get("size")
    size = size if size in SIZES else None
    status, error = prepare(vid, size)
    result = {"status": status, "error": error}
    if status == "ready":
        title = request.args.get("title", "")
        slug = re.sub(r"[^A-Za-z0-9]+", "_", title).strip("_")[:30] or vid
        url = f"{request.url_root}dl/{vid}/{make_token(vid)}/{slug}.mp4"
        result["url"] = url + (f"?size={size}" if size else "")
        try:
            result["bytes"] = os.path.getsize(cached_path(vid, size))
        except OSError:
            return jsonify({"status": "working", "error": None})
    return jsonify(result)


@app.route("/dl/<vid>/<token>/<name>.mp4")
def download(vid, token, name):
    if not VIDEO_ID_RE.match(vid) or not token_ok(vid, token):
        return fail("Link ta purono. Abar search koren.", 403)
    size = request.args.get("size")
    size = size if size in SIZES else None
    status, error = prepare(vid, size)
    if status == "error":
        return fail(error, 502)
    if status == "working":
        # A resumed download must not get a web page glued into the video file.
        if request.headers.get("Range"):
            return fail("File toiri hocche.", 503)
        return (
            '<meta name="viewport" content="width=device-width">'
            '<meta http-equiv="refresh" content="10">'
            'Video toiri hocche...<br><a href="">Abar check korun</a>'
        ), 200, {"Cache-Control": "no-store"}
    path = cached_path(vid, size)
    # conditional=True lets the phone resume a broken download.
    return send_file(
        path,
        mimetype="video/mp4",
        as_attachment=request.args.get("play") != "1",
        download_name=f"{name}_{size}.mp4" if size else f"{name}.mp4",
        conditional=True,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
