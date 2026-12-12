"""
YouTube 360p search and download API (yt-dlp + Flask).

    GET /api/search?q=<words or YouTube link>    header: X-API-Key
    GET /api/direct?q=<YouTube link or id>       header: X-API-Key
    GET /dl/<id>/<token>/<name>.mp4              signed link, valid 6 hours
                                                 add ?play=1 to play online
                                                 add ?size=240 (240x320) or ?size=360 (360x480),
                                                 full screen; &upright=1 to not rotate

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
CACHE_SECONDS = 2 * 60 * 60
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


# size -> (long side, short side, video bitrate)
SIZES = {"240": (320, 240, "350k"), "360": (480, 360, "700k")}


def full_screen_video(vid, size, upright):
    """A 240x320 or 360x480 copy with no black bars.

    Normally the picture is turned sideways (hold the phone sideways), which
    stretches it only a little. With upright=True it is stretched to fill the
    screen while the phone is held normally, so people look tall and thin.
    """
    long_side, short_side, bitrate = SIZES[size]
    name = f"{vid}_{size}{'u' if upright else ''}"
    final = os.path.join(CACHE_DIR, f"{name}.mp4")
    if os.path.exists(final):
        return final
    source = fetch_video(vid)
    with _video_locks[name]:
        if os.path.exists(final):
            return final
        work = tempfile.mkdtemp(prefix="ytsmall_")
        out = os.path.join(work, "small.mp4")
        if upright:
            picture = f"scale={short_side}:{long_side},setsar=1"
        else:
            picture = f"scale={long_side}:{short_side},transpose=1,setsar=1"
        # MPEG-4 Simple Profile + AAC is what cheap phones are most likely to play.
        command = [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", source,
            "-vf", picture,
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
        if os.path.isfile(path):
            st = os.stat(path)
            files.append((st.st_mtime, st.st_size, path))
    total = sum(f[1] for f in files)
    for mtime, size, path in sorted(files):
        if path != keep and (mtime < time.time() - CACHE_SECONDS or total > CACHE_BYTES):
            try:
                os.remove(path)
                total -= size
            except OSError:
                pass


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
        raise DownloadError("YouTube theke video ana gelo na.")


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


@app.route("/dl/<vid>/<token>/<name>.mp4")
def download(vid, token, name):
    if not VIDEO_ID_RE.match(vid) or not token_ok(vid, token):
        return fail("Link ta purono. Abar search koren.", 403)
    try:
        size = request.args.get("size")
        if size in SIZES:
            path = full_screen_video(vid, size, request.args.get("upright") == "1")
        else:
            size = None
            path = fetch_video(vid)
    except Refused as e:
        return fail(str(e), 400)
    except DownloadError as e:
        return fail(str(e), 502)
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
