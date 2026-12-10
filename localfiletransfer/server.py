#!/usr/bin/env python3

import os
import sys
import base64
import cgi
import html
import hmac
import threading
import time
from urllib.parse import parse_qs, unquote, quote
from wsgiref.util import setup_testing_defaults
from wsgiref.headers import Headers

# CONFIG
UPLOAD_FOLDER = os.path.abspath(
    os.environ.get("LFS_DIR", os.path.expanduser("~/shared"))
)
AUTH_USER = os.environ.get("LFS_USER", "admin")
AUTH_PASS = os.environ.get("LFS_PASS", "admin")
MAX_MB = int(os.environ.get("LFS_MAX_MB", "2048"))
MAX_BYTES = MAX_MB * 1024 * 1024

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
ROOT = os.path.realpath(UPLOAD_FOLDER)

CHUNK_SIZE = 64 * 1024

# Files uploaded by this process, used by the cleanup thread. Pre-existing
# files in the shared folder are never deleted.
_uploaded = {}
_uploaded_lock = threading.Lock()
_cleanup_started = False
_cleanup_lock = threading.Lock()

HTML_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LAN File Server</title>
<style>
body {{ font-family: -apple-system, system-ui, sans-serif; margin: 0; padding: 1.25rem; }}
a {{ word-break: break-all; }}
li {{ margin: .35rem 0; }}
#progressWrap {{ display: none; margin-top: .75rem; }}
#progressBar {{ width: 100%; height: 1.1rem; }}
#status {{ display: inline-block; margin-top: .35rem; }}
#error {{ color: #b00020; }}
</style>
</head>
<body>
<h1>LAN File Server</h1>
<p>Upload file (max {max_mb} MB). Remote: {remote}</p>
<form id="uploadForm" method="POST" enctype="multipart/form-data">
  <input type="file" name="file" id="fileInput" multiple onchange="toggleUpload()">
  <input type="submit" value="Upload" id="uploadBtn" style="display: none;">
</form>
<div id="progressWrap">
  <progress id="progressBar" max="100" value="0"></progress>
  <span id="status">0%</span>
</div>
<p id="error"></p>
<hr>
<h2>Files</h2>
<ul>
{file_list}
</ul>
<script>
function toggleUpload() {{
  const input = document.getElementById("fileInput");
  const btn = document.getElementById("uploadBtn");
  btn.style.display = input.files.length ? "inline" : "none";
}}

document.getElementById("uploadForm").addEventListener("submit", function (e) {{
  const input = document.getElementById("fileInput");
  if (!input.files.length || !window.XMLHttpRequest) {{
    // No files, or no XHR support: let the normal form POST happen.
    return;
  }}
  e.preventDefault();

  const form = e.target;
  // Build the payload before disabling the input, or the file is omitted.
  const data = new FormData(form);
  const btn = document.getElementById("uploadBtn");
  const bar = document.getElementById("progressBar");
  const status = document.getElementById("status");
  const wrap = document.getElementById("progressWrap");
  const err = document.getElementById("error");

  err.style.display = "none";
  wrap.style.display = "block";
  bar.value = 0;
  status.textContent = "Uploading… 0%";
  btn.disabled = true;
  btn.value = "Uploading…";
  input.disabled = true;

  function reset() {{
    btn.disabled = false;
    btn.value = "Upload";
    input.disabled = false;
  }}

  function fail(msg) {{
    err.textContent = msg;
    err.style.display = "block";
    wrap.style.display = "none";
    reset();
  }}

  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/", true);
  xhr.upload.onprogress = function (ev) {{
    if (ev.lengthComputable) {{
      const pct = Math.round((ev.loaded / ev.total) * 100);
      bar.value = pct;
      status.textContent = "Uploading… " + pct + "%";
    }} else {{
      status.textContent = "Uploading…";
    }}
  }};
  xhr.onload = function () {{
    if (xhr.status >= 200 && xhr.status < 400) {{
      bar.value = 100;
      status.textContent = "Upload complete. Refreshing…";
      window.location.reload();
    }} else {{
      fail("Upload failed (" + xhr.status + "): " + (xhr.responseText || ""));
    }}
  }};
  xhr.onerror = function () {{ fail("Upload failed — check the connection."); }};
  xhr.ontimeout = function () {{ fail("Upload timed out."); }};

  xhr.send(data);
}});
</script>
</body>
</html>
"""


def auth_required(environ):
    auth = environ.get("HTTP_AUTHORIZATION")
    if not auth or not auth.startswith("Basic "):
        return False
    try:
        encoded = auth.split(" ", 1)[1].strip()
        decoded = base64.b64decode(encoded).decode("utf-8")
        username, password = decoded.split(":", 1)
    except Exception:
        return False
    return hmac.compare_digest(username, AUTH_USER) and hmac.compare_digest(
        password, AUTH_PASS
    )


def unauthorized(start_response):
    start_response(
        "401 Unauthorized",
        [
            ("Content-Type", "text/plain"),
            ("WWW-Authenticate", 'Basic realm="Login Required"'),
        ],
    )
    return [b"Authentication required"]


def not_found(start_response):
    start_response("404 Not Found", [("Content-Type", "text/plain")])
    return [b"Not Found"]


def safe_path(name):
    """Resolve a user-supplied name inside ROOT; return None if it escapes."""
    if not name or "\x00" in name:
        return None
    candidate = os.path.realpath(os.path.join(ROOT, name))
    if candidate != ROOT and not candidate.startswith(ROOT + os.sep):
        return None
    return candidate


def clean_filename(name):
    # Browsers on Windows may send full paths with backslashes.
    return os.path.basename(name.replace("\\", "/"))


def list_files():
    try:
        files = sorted(
            f for f in os.listdir(ROOT) if os.path.isfile(os.path.join(ROOT, f))
        )
    except OSError:
        files = []
    if not files:
        return "<li><em>No files</em></li>"
    rows = []
    for f in files:
        href = "/files/" + html.escape(quote(f, safe=""), quote=True)
        label = html.escape(f)
        rows.append(
            f'<li><a href="{href}">{label}</a> '
            f'(<a href="{href}?dl=1">download</a>)</li>'
        )
    return "\n".join(rows)


def cleanup_old_files(interval=600, max_age=3600):
    """Delete files uploaded by this process that are older than max_age."""
    while True:
        time.sleep(interval)
        now = time.time()
        with _uploaded_lock:
            tracked = list(_uploaded.items())
        for filepath, uploaded_at in tracked:
            if now - uploaded_at <= max_age:
                continue
            try:
                if os.path.isfile(filepath):
                    os.remove(filepath)
            except OSError as e:
                print(f"Failed to delete {filepath}: {e}")
                continue
            with _uploaded_lock:
                _uploaded.pop(filepath, None)


def start_cleanup_once():
    global _cleanup_started
    if _cleanup_started:
        return
    with _cleanup_lock:
        if not _cleanup_started:
            threading.Thread(target=cleanup_old_files, daemon=True).start()
            _cleanup_started = True


def app(environ, start_response):
    setup_testing_defaults(environ)

    if not auth_required(environ):
        return unauthorized(start_response)

    start_cleanup_once()

    method = environ["REQUEST_METHOD"]
    path = environ["PATH_INFO"]

    if method == "GET" and path == "/":
        remote = environ.get("REMOTE_ADDR", "unknown")
        page = HTML_TEMPLATE.format(
            max_mb=MAX_MB, remote=html.escape(remote), file_list=list_files()
        )
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8")])
        return [page.encode("utf-8")]

    if method == "POST" and path == "/":
        try:
            content_length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            content_length = 0
        if content_length > MAX_BYTES:
            start_response("413 Payload Too Large", [("Content-Type", "text/plain")])
            return [b"File too large"]

        try:
            fs = cgi.FieldStorage(
                fp=environ["wsgi.input"], environ=environ, keep_blank_values=True
            )
            items = fs["file"] if "file" in fs else []
            if not isinstance(items, list):
                items = [items]
            if not items:
                start_response("400 Bad Request", [("Content-Type", "text/plain")])
                return [b"No file uploaded"]

            for item in items:
                if not item.filename:
                    continue
                filename = clean_filename(item.filename)
                filepath = safe_path(filename)
                if filepath is None or filepath == ROOT:
                    start_response("400 Bad Request", [("Content-Type", "text/plain")])
                    return [b"Invalid filename"]

                written = 0
                with open(filepath, "wb") as f:
                    while True:
                        chunk = item.file.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_BYTES:
                            f.close()
                            try:
                                os.remove(filepath)
                            except OSError:
                                pass
                            start_response(
                                "413 Payload Too Large",
                                [("Content-Type", "text/plain")],
                            )
                            return [b"File too large"]
                        f.write(chunk)

                with _uploaded_lock:
                    _uploaded[filepath] = time.time()

            start_response("303 See Other", [("Location", "/")])
            return []

        except Exception as e:
            start_response(
                "500 Internal Server Error", [("Content-Type", "text/plain")]
            )
            return [f"Error: {str(e)}".encode("utf-8")]

    if path.startswith("/files/"):
        filename = unquote(path[len("/files/") :])
        filepath = safe_path(filename)
        if filepath is None or not os.path.isfile(filepath):
            return not_found(start_response)

        query = parse_qs(environ.get("QUERY_STRING", ""))
        as_attachment = "dl" in query

        try:
            size = os.path.getsize(filepath)
            display_name = os.path.basename(filepath).replace('"', "")
            headers = Headers()
            headers.add_header("Content-Type", "application/octet-stream")
            headers.add_header("Content-Length", str(size))
            disposition = "attachment" if as_attachment else "inline"
            headers.add_header(
                "Content-Disposition", f'{disposition}; filename="{display_name}"'
            )
            start_response("200 OK", list(headers.items()))
        except Exception as e:
            start_response(
                "500 Internal Server Error", [("Content-Type", "text/plain")]
            )
            return [f"Download error: {str(e)}".encode("utf-8")]

        def stream():
            with open(filepath, "rb") as f:
                while True:
                    chunk = f.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    yield chunk

        return stream()

    return not_found(start_response)


def _lan_ip():
    import socket

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return "127.0.0.1"


def cli_entry():
    import argparse
    import subprocess

    parser = argparse.ArgumentParser(description="Run LAN FileShare via Gunicorn")
    parser.add_argument(
        "--bind",
        default=os.environ.get("LFS_BIND", "0.0.0.0:8000"),
        help="Bind address (host:port), default 0.0.0.0:8000",
    )
    parser.add_argument(
        "--dir",
        default=None,
        help=f"Folder to share (default: {os.path.expanduser('~/shared')})",
    )
    parser.add_argument("--user", default=None, help="Basic-auth username")
    parser.add_argument("--password", default=None, help="Basic-auth password")
    args = parser.parse_args()

    env = os.environ.copy()
    if args.dir:
        env["LFS_DIR"] = os.path.abspath(os.path.expanduser(args.dir))
    if args.user:
        env["LFS_USER"] = args.user
    if args.password:
        env["LFS_PASS"] = args.password
    env.setdefault("LFS_USER", "admin")
    env.setdefault("LFS_PASS", "admin")

    host, _, port = args.bind.rpartition(":")
    if not port.isdigit():
        host, port = "0.0.0.0", "8000"
    shown_host = _lan_ip() if host in ("0.0.0.0", "::", "") else host

    print(f"Sharing:  {env.get('LFS_DIR', os.path.expanduser('~/shared'))}")
    print(f"Open on your phone: http://{shown_host}:{port}/")
    print(f"Login: {env['LFS_USER']} / {env['LFS_PASS']}")
    print("Press Ctrl+C to stop.\n")

    try:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "gunicorn",
                "localfiletransfer.server:app",
                "--bind",
                args.bind,
                "--workers",
                "2",
                "--threads",
                "4",
                "--timeout",
                "300",
            ],
            env=env,
        )
    except KeyboardInterrupt:
        print("\n[INFO] Server stopped by user.")
