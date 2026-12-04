#!/usr/bin/env python3
"""Firmware distribution host for Board 1 / Board 2.

Serves:
  GET /version?board=<id>       -> {"board": id, "version": "x.y.z"}
  GET /firmware/<id>.bin        -> image for that board's current manifest version
  GET /firmware/<id>-<v>.bin    -> that exact image (pinned / manual pull)
  GET /health                   -> {"status": "ok"}

Layout under /data: manifest.json  {"board1": "1.0.0", "board2": "2.0.0"}
and firmware/<board>-<version>.bin.

GET-only by design: there is no write surface to attack, so publishing is a
manifest edit on the host (release.sh), never an HTTP call.
"""
import json
import os
import pathlib
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

# /data in the container (compose mounts). OTA_ROOT points a local test run at
# a copy of the tree.
ROOT = pathlib.Path(os.environ.get("OTA_ROOT", "/data"))
FIRMWARE = ROOT / "firmware"
PORT = 8088


def manifest():
    # Re-read per request: release.sh edits the file, no container restart.
    try:
        raw = json.loads((ROOT / "manifest.json").read_text())
    except (OSError, ValueError):
        return {}
    return {b: v for b, v in raw.items() if isinstance(v, str)}


def firmware_file(boards, name):
    """Resolve a request name to a staged file, or None.

    Only "<board>.bin" (current version) and "<board>-<version>.bin" for a board
    that is a manifest key are allowed - that key is the wrong-firmware guard.
    """
    if not name.endswith(".bin") or "%" in name or ".." in name:
        return None
    for board in boards:
        if name == f"{board}.bin":
            return FIRMWARE / f"{board}-{boards[board]}.bin"
        if name.startswith(f"{board}-"):
            return FIRMWARE / name
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "esp32-ota/1.0"

    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _refuse(self):
        self._send(501, b'{"error": "GET only"}\n')

    do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _refuse

    def do_GET(self):
        u = urlparse(self.path)
        boards = manifest()
        if u.path == "/version":
            board = parse_qs(u.query).get("board", [""])[0]
            if board in boards:
                self._send(200, json.dumps({"board": board, "version": boards[board]}).encode())
            else:
                self._send(404, b'{"error": "unknown board"}\n')
        elif u.path == "/health":
            self._send(200, b'{"status": "ok"}\n')
        elif u.path.startswith("/firmware/"):
            name = u.path.rsplit("/", 1)[-1]
            target = firmware_file(boards, name)
            if target and target.is_file():
                self._send(200, target.read_bytes(), "application/octet-stream")
            else:
                self._send(404, b'{"error": "no such firmware"}\n')
        else:
            self._send(404, b'{"error": "not found"}\n')


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
