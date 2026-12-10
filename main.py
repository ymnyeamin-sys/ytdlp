"""
YouTube 360p Downloader API (yt-dlp + Flask)

- Always downloads 360p (format 18 = 360p MP4 with audio, no ffmpeg needed).
- No cookies are used.
- Endpoints:
    GET  /                      -> health check
    POST /video_info            -> {"url": "..."}  video details
    POST /download              -> {"url": "..."}  downloads 360p mp4
    POST /download/<resolution> -> same as /download (resolution is ignored, kept for old clients)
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

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
QJS_PATH = os.path.join(BASE_DIR, "qjs")


def base_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": FORMAT_360P,
    }
    # Use the bundled QuickJS runtime if present (helps yt-dlp solve YouTube JS challenges)
    if os.path.isfile(QJS_PATH):
        try:
            os.chmod(QJS_PATH, 0o755)
        except OSError:
            pass
        opts["js_runtimes"] = {"quickjs": {"path": QJS_PATH}}
    return opts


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
        with YoutubeDL({**base_opts(), "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False)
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
            }
        )
    except DownloadError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 500


@app.route("/available_resolutions", methods=["POST"])
def available_resolutions():
    # Only 360p is supported by this service.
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
        opts = {
            **base_opts(),
            "outtmpl": os.path.join(tmp_dir, "%(id)s.%(ext)s"),
        }
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            file_path = ydl.prepare_filename(info)

        if not os.path.exists(file_path):
            return jsonify({"error": "Download failed"}), 500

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
