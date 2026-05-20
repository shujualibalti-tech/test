#!/usr/bin/env python3
"""
SAB Media Downloader — local & cloud backend
====================================
A tiny cobalt-compatible HTTP server that powers the SAB downloader UI.
It uses yt-dlp under the hood, so it actually works.
"""

import json
import os
import re
import sys
import uuid
import time
import threading
import traceback
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import unquote

# ---- Dependency check ----------------------------------------------------
try:
    import yt_dlp
except ImportError:
    print("=" * 60)
    print("ERROR: yt-dlp is not installed.")
    print()
    print("Install it with one of these commands:")
    print("    pip install yt-dlp")
    print("    py -m pip install yt-dlp")
    print("    python3 -m pip install yt-dlp")
    print("=" * 60)
    sys.exit(1)

# ---- Config --------------------------------------------------------------
HERE     = os.path.dirname(os.path.abspath(__file__))
DL_DIR   = os.path.join(HERE, "downloads")
PORT     = int(os.environ.get("PORT", os.environ.get("SAB_PORT", 9000)))
HOST     = "0.0.0.0"

os.makedirs(DL_DIR, exist_ok=True)

# Thread-safe task storage
tasks = {}
tasks_lock = threading.Lock()


def safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", name).strip()


def make_opts(payload: dict, out_template: str) -> dict:
    """Translate cobalt-style payload into yt-dlp options."""
    mode      = payload.get("downloadMode", "auto")
    quality   = str(payload.get("videoQuality", "720"))
    a_format  = payload.get("audioFormat", "mp3")
    a_bitrate = str(payload.get("audioBitrate", "128"))

    opts = {
        "outtmpl": out_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": False,
        "nocheckcertificate": True,
    }

    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": a_format,
            "preferredquality": a_bitrate,
        }]
    else:
        if quality == "max":
            opts["format"] = (
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
                "best[ext=mp4]/best"
            )
        else:
            opts["format"] = (
                f"bestvideo[height<={quality}][ext=mp4]+bestaudio[ext=m4a]/"
                f"best[height<={quality}][ext=mp4]/"
                f"best[height<={quality}]"
            )
        opts["merge_output_format"] = "mp4"

    return opts


def find_output_file(info, payload, base_template):
    """Resolve the actual filename yt-dlp ended up writing."""
    mode = payload.get("downloadMode", "auto")
    # The most reliable approach: re-build the path the way yt-dlp would,
    # then probe for the actual extension on disk.
    with yt_dlp.YoutubeDL({"outtmpl": base_template, "quiet": True}) as ydl:
        guess = ydl.prepare_filename(info)
    stem = os.path.splitext(guess)[0]

    if mode == "audio":
        exts_to_try = [payload.get("audioFormat", "mp3"), "mp3", "m4a", "webm", "opus", "ogg", "wav"]
    else:
        exts_to_try = ["mp4", "mkv", "webm"]

    for ext in exts_to_try:
        candidate = stem + "." + ext
        if os.path.exists(candidate):
            return candidate

    # Fallback: scan dir for newest matching uid
    return guess if os.path.exists(guess) else None


def bg_download(task_id: str, payload: dict, host_header: str, proto: str):
    """Background thread function for downloading and processing videos."""
    url = (payload.get("url") or "").strip()
    try:
        # Set task status to downloading immediately so frontend shows active progress
        with tasks_lock:
            if task_id in tasks:
                tasks[task_id]["status"] = "downloading"

        uid = uuid.uuid4().hex[:8]
        out_template = os.path.join(DL_DIR, f"%(title).80s__{uid}.%(ext)s")
        opts = make_opts(payload, out_template)

        # Define progress hook for real-time updates
        def progress_hook(d):
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                percent = 0
                if total > 0:
                    percent = round((downloaded / total) * 100, 1)
                
                speed_bytes = d.get("speed")
                speed_str = "0 KB/s"
                if speed_bytes:
                    if speed_bytes > 1024 * 1024:
                        speed_str = f"{round(speed_bytes / (1024 * 1024), 1)} MB/s"
                    else:
                        speed_str = f"{round(speed_bytes / 1024, 1)} KB/s"
                
                eta_val = d.get("eta")
                eta_str = f"{eta_val}s" if eta_val else "unknown"
                
                with tasks_lock:
                    if task_id in tasks:
                        tasks[task_id]["status"] = "downloading"
                        tasks[task_id]["progress"] = percent
                        tasks[task_id]["speed"] = speed_str
                        tasks[task_id]["eta"] = eta_str
            elif d["status"] == "finished":
                with tasks_lock:
                    if task_id in tasks:
                        tasks[task_id]["status"] = "merging"
                        tasks[task_id]["progress"] = 100

        opts["progress_hooks"] = [progress_hook]

        print(f"  -> [Task {task_id}] downloading: {url}")
        
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        final_path = find_output_file(info, payload, out_template)
        if not final_path or not os.path.exists(final_path):
            raise Exception("yt-dlp ran but the output file was not found.")

        fname = os.path.basename(final_path)
        file_url = f"{proto}://{host_header}/file/{fname}"
        print(f"  [OK] [Task {task_id}] ready: {fname}")
        
        with tasks_lock:
            if task_id in tasks:
                tasks[task_id]["status"] = "tunnel"
                tasks[task_id]["filename"] = fname
                tasks[task_id]["url"] = file_url
                tasks[task_id]["progress"] = 100
                
    except Exception as e:
        print(f"  [ERROR] [Task {task_id}] error: {e}")
        traceback.print_exc()
        with tasks_lock:
            if task_id in tasks:
                tasks[task_id]["status"] = "error"
                tasks[task_id]["error"] = str(e)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stdout.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---- CORS ----
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    # ---- GET ----
    def do_GET(self):
        if self.path.startswith("/file/"):
            self._serve_file(unquote(self.path[len("/file/"):]))
            return
        if self.path.startswith("/progress/"):
            task_id = self.path[len("/progress/"):]
            with tasks_lock:
                task = tasks.get(task_id)
            if not task:
                self.send_response(404)
                self._cors()
                self.end_headers()
                return
            self._json(task)
            return
        if self.path in ("/", "/index.html"):
            self._serve_index()
            return
        if self.path == "/health":
            self._json({
                "ok": True,
                "service": "SAB Media Downloader backend",
                "version": "1.0",
                "port": PORT,
            })
            return
        self.send_response(404)
        self._cors()
        self.end_headers()

    def _serve_index(self):
        path = os.path.join(HERE, "index.html")
        if not os.path.exists(path):
            self.send_response(404)
            self._cors()
            self.end_headers()
            self.wfile.write(b"index.html not found")
            return
        size = os.path.getsize(path)
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(path, "rb") as f:
            self.wfile.write(f.read())

    def _serve_file(self, fname):
        fname = os.path.basename(fname)  # no traversal
        path = os.path.join(DL_DIR, fname)
        if not os.path.exists(path):
            self.send_response(404)
            self._cors()
            self.end_headers()
            self.wfile.write(b"not found")
            return
        size = os.path.getsize(path)
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(64 * 1024)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break

    # ---- POST ----
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8", "replace")
        try:
            payload = json.loads(raw) if raw else {}
        except Exception as e:
            self._json({"status": "error", "error": {"code": "bad_json", "message": str(e)}})
            return

        url = (payload.get("url") or "").strip()
        if not url:
            self._json({"status": "error", "error": {"code": "no_url", "message": "missing url"}})
            return

        # Determine proto and host header dynamically
        host_header = self.headers.get("Host", f"localhost:{PORT}")
        proto = "https" if "https" in self.headers.get("X-Forwarded-Proto", "") or self.headers.get("X-Forwarded-Proto", "") == "https" else "http"

        # Generate unique task ID
        task_id = uuid.uuid4().hex[:8]
        with tasks_lock:
            tasks[task_id] = {
                "id": task_id,
                "status": "pending",
                "progress": 0,
                "speed": "0 KB/s",
                "eta": "0s",
                "filename": "",
                "url": "",
                "error": ""
            }

        # Start download in a background thread
        threading.Thread(
            target=bg_download,
            args=(task_id, payload, host_header, proto),
            daemon=True
        ).start()

        self._json({
            "status": "processing",
            "task_id": task_id
        })

    # ---- helpers ----
    def _json(self, payload, code=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def cleanup_worker():
    """Background thread to remove files older than 10 minutes (600 seconds) to save disk space."""
    print("  [Cleanup] Auto-cleanup background thread started.")
    while True:
        try:
            now = time.time()
            if os.path.exists(DL_DIR):
                for f in os.listdir(DL_DIR):
                    path = os.path.join(DL_DIR, f)
                    if os.path.isfile(path):
                        # 10 minutes age limit
                        if now - os.path.getmtime(path) > 600:
                            try:
                                safe_f = f.encode('ascii', errors='replace').decode('ascii')
                                print(f"  [Cleanup] Deleting old download: {safe_f}")
                            except Exception:
                                print("  [Cleanup] Deleting old download (unprintable name)")
                            try:
                                os.remove(path)
                            except Exception as e:
                                print(f"  [Cleanup] Failed to delete: {e}")
        except Exception as e:
            print(f"  [Cleanup] Error: {e}")
        time.sleep(60)


def main():
    # Start cleanup background thread
    threading.Thread(target=cleanup_worker, daemon=True).start()

    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("=" * 60)
    print(f"  SAB Media Downloader backend")
    print(f"  running at  http://{HOST}:{PORT}/")
    print(f"  downloads -> {DL_DIR}")
    print(f"  open index.html in your browser, then press 'download'.")
    print(f"  press Ctrl+C to stop.")
    print("=" * 60)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
        server.shutdown()


if __name__ == "__main__":
    main()
