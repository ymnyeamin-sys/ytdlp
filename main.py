"""
YouTube 360p Downloader API (yt-dlp + Flask)

- Always downloads 360p (format 18 = 360p MP4 with audio, no ffmpeg needed).
- No cookies are used.
- Tries several YouTube player clients one by one, because datacenter IPs
  (Railway, Vercel, etc.) are often blocked on the default client.
- Endpoints:
    GET  /                      -> health check
    POST /video_info            -> {"url": "..."}  video details
    POST /download              -> {"url": "..."}  downloads 360p mp4
    POST /download/<resolution> -> same as /download (resolution is ignored)
"""

import os
import re
import shutil
import tempfile

from flask import Flask, jsonify, request, send_file, after_this_request
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

app = Flask(__name__)

YOUTUBE_RE = re.compile(
    r"^(https?://)?(www\.|m\.|music\.)?"
    r"(youtube\.com/(watch\?v=|shorts/|live/|embed/)|youtu\.be/)[\w\-]{11}"
)

# 18 = 360p mp4 (video+audio in one file). Fallbacks stay at <=360p.
FORMAT_360P = "18/best[height<=360][ext=mp4]/best[height<=360]/worst"

# Player clients to try in order (no cookies needed for these).
CLIENT_ORDER = [
    ["android_vr"],
    ["tv"],
    ["mweb"],
    ["web_safari"],
    ["ios"],
    ["web_embedded"],
    None,  # yt-dlp default
]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
QJS_PATH = os.path.join(BASE_DIR, "qjs")


def base_opts(clients=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": FORMAT_360P,
        "socket_timeout": 20,
        "retries": 2,
        # Chunked (Range) download avoids many 403 errors from googlevideo
        "http_chunk_size": 10 * 1024 * 1024,
    }
    if clients:
        opts["extractor_args"] = {"youtube": {"player_client": clients}}
    # Use the bundled QuickJS runtime if present (Linux only)
    if os.path.isfile(QJS_PATH) and os.name != "nt":
        try:
            os.chmod(QJS_PATH, 0o755)
        except OSError:
            pass
        opts["js_runtimes"] = {"quickjs": {"path": QJS_PATH}}
    return opts


def extract_with_fallback(url, download=False, outtmpl=None):
    """Try each player client until one works. Returns (info, file_path, used_client)."""
    errors = []
    for clients in CLIENT_ORDER:
        name = clients[0] if clients else "default"
        opts = base_opts(clients)
        if download:
            # clean leftovers from a previous failed attempt
            for f in os.listdir(os.path.dirname(outtmpl)):
                try:
                    os.remove(os.path.join(os.path.dirname(outtmpl), f))
                except OSError:
                    pass
            opts["outtmpl"] = outtmpl
        else:
            opts["skip_download"] = True
            opts["ignore_no_formats_error"] = True
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=download)
                path = ydl.prepare_filename(info) if download else None
            if download and (not path or not os.path.exists(path)):
                raise DownloadError("File was not created")
            return info, path, name
        except DownloadError as e:
            errors.append(f"[{name}] {str(e)[:150]}")
            continue
    raise DownloadError(" | ".join(errors) or "All clients failed")


def get_url():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return None, (jsonify({"error": "'url' is required"}), 400)
    if not YOUTUBE_RE.match(url):
        return None, (jsonify({"error": "Invalid YouTube URL"}), 400)
    return url, None


@app.route("/", methods=["GET"])
def home():
    return jsonify({"status": "ok", "quality": "360p"})


@app.route("/video_info", methods=["POST"])
def video_info():
    url, err = get_url()
    if err:
        return err
    try:
        info, _, client = extract_with_fallback(url, download=False)
        return jsonify(
            {
                "title": info.get("title"),
                "author": info.get("uploader"),
                "length": info.get("duration"),
                "views": info.get("view_count"),
                "description": info.get("description"),
                "publish_date": info.get("upload_date"),
                "thumbnail": info.get("thumbnail"),
                "quality": "360p",
                "client_used": client,
            }
        )
    except DownloadError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 500


@app.route("/available_resolutions", methods=["POST"])
def available_resolutions():
    _, err = get_url()
    if err:
        return err
    return jsonify({"resolutions": ["360p"]})


@app.route("/download", methods=["POST"])
@app.route("/download/<resolution>", methods=["POST"])
def download(resolution=None):
    url, err = get_url()
    if err:
        return err

    tmp_dir = tempfile.mkdtemp(prefix="ytdl_")

    @after_this_request
    def cleanup(response):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return response

    try:
        info, file_path, _ = extract_with_fallback(
            url, download=True, outtmpl=os.path.join(tmp_dir, "%(id)s.%(ext)s")
        )
        safe_title = re.sub(r'[\\/*?:"<>|]', "", info.get("title") or "video").strip() or "video"
        ext = os.path.splitext(file_path)[1] or ".mp4"
        return send_file(
            file_path,
            as_attachment=True,
            download_name=f"{safe_title} (360p){ext}",
        )
    except DownloadError as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
