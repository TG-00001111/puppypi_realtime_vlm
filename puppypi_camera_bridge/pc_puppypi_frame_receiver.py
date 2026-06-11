#!/usr/bin/env python3
"""Receive PuppyPi camera frames over HTTP.

This script is intentionally independent from the existing realtime VLM demo.
It accepts POST /frame requests containing JPEG bytes, saves every frame, and
serves the newest frame for quick browser verification.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


STATE = {
    "count": 0,
    "latest_path": None,
    "latest_name": None,
    "latest_size": 0,
    "latest_ts_ms": 0,
}


def now_ms() -> int:
    return int(time.time() * 1000)


def safe_name(name: str) -> str:
    cleaned = "".join(ch for ch in name if ch.isalnum() or ch in "._-")
    return cleaned or "puppypi_frame.jpg"


def json_bytes(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


class FrameReceiver(BaseHTTPRequestHandler):
    server_version = "PuppyPiFrameReceiver/0.1"

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, data: dict) -> None:
        self._send_bytes(status, json_bytes(data), "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"ok": True, **STATE})
            return

        if parsed.path == "/latest_info":
            self._send_json(200, {"ok": True, **STATE})
            return

        if parsed.path == "/latest":
            latest = STATE.get("latest_path")
            if not latest or not os.path.exists(latest):
                self._send_json(404, {"ok": False, "error": "no frame received yet"})
                return
            body = Path(latest).read_bytes()
            content_type = mimetypes.guess_type(latest)[0] or "image/jpeg"
            self._send_bytes(200, body, content_type)
            return

        if parsed.path in {"/", "/preview"}:
            html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>PuppyPi Camera Preview</title>
  <style>
    body {{ margin: 0; font-family: sans-serif; background: #161813; color: #f4f0df; }}
    main {{ max-width: 1100px; margin: 32px auto; padding: 0 20px; }}
    img {{ width: 100%; max-height: 75vh; object-fit: contain; background: #000; border-radius: 16px; }}
    code {{ color: #b7f0c1; }}
  </style>
</head>
<body>
  <main>
    <h1>PuppyPi Camera Preview</h1>
    <p>latest: <code>/latest</code>, health: <code>/health</code></p>
    <img id="frame" src="/latest?ts={now_ms()}" />
  </main>
  <script>
    setInterval(() => {{
      document.getElementById("frame").src = "/latest?ts=" + Date.now();
    }}, 500);
  </script>
</body>
</html>"""
            self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return

        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path != "/frame":
            self._send_json(404, {"ok": False, "error": "not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            self._send_json(400, {"ok": False, "error": "empty body"})
            return

        data = self.rfile.read(length)
        query = parse_qs(parsed.query)
        filename = safe_name(query.get("filename", [""])[0])
        if "." not in filename:
            filename += ".jpg"

        STATE["count"] += 1
        stem = Path(filename).stem
        suffix = Path(filename).suffix or ".jpg"
        numbered = f"{stem}_{STATE['count']:06d}{suffix}"
        save_path = self.server.save_dir / numbered  # type: ignore[attr-defined]
        latest_path = self.server.save_dir / "latest.jpg"  # type: ignore[attr-defined]

        save_path.write_bytes(data)
        latest_path.write_bytes(data)

        STATE.update(
            {
                "latest_path": str(latest_path),
                "latest_name": numbered,
                "latest_size": len(data),
                "latest_ts_ms": now_ms(),
            }
        )

        print(f"[PUPPYPI_CAMERA] saved={save_path} size={len(data)}", flush=True)
        self._send_json(
            200,
            {
                "ok": True,
                "count": STATE["count"],
                "saved_path": str(save_path),
                "latest": "/latest",
                "size": len(data),
            },
        )

    def log_message(self, fmt: str, *args) -> None:
        # Keep the terminal focused on frame receive logs.
        return


def main() -> None:
    parser = argparse.ArgumentParser(description="Receive PuppyPi camera frames")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument(
        "--save-dir",
        default=str(Path(__file__).resolve().parent / "received_frames"),
    )
    args = parser.parse_args()

    save_dir = Path(args.save_dir)
    save_dir.mkdir(parents=True, exist_ok=True)

    server = ThreadingHTTPServer((args.host, args.port), FrameReceiver)
    server.save_dir = save_dir  # type: ignore[attr-defined]

    print(f"[PUPPYPI_CAMERA] listening on http://{args.host}:{args.port}/frame")
    print(f"[PUPPYPI_CAMERA] preview: http://127.0.0.1:{args.port}/preview")
    print(f"[PUPPYPI_CAMERA] save_dir={save_dir}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[PUPPYPI_CAMERA] stopped")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
