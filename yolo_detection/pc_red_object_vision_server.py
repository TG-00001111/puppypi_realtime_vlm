#!/usr/bin/env python3
# coding: utf-8
"""Detect the largest red object from the latest PuppyPi camera frame.

This sidecar mirrors the small HTTP shape of the YOLO vision server so the
PuppyPi executor can use the same visual approach logic for a first pick demo.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

import cv2
import numpy as np


STATE_LOCK = threading.Lock()
STATE: dict[str, Any] = {
    "ok": False,
    "running": False,
    "error": None,
    "detections": [],
    "best": None,
    "image_width": None,
    "image_height": None,
    "detect_ts_ms": None,
    "annotated_jpg": None,
}


def now_ms() -> int:
    return int(time.time() * 1000)


def json_bytes(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def fetch_jpeg(url: str, timeout_sec: float) -> np.ndarray:
    req = Request(url, headers={"User-Agent": "PuppyPi-RedObjectVision/1.0"})
    with urlopen(req, timeout=timeout_sec) as resp:
        data = resp.read()
    arr = np.frombuffer(data, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None:
        raise RuntimeError("latest frame is not a valid JPEG")
    return frame


def red_mask(frame: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    lower1 = np.array([0, 80, 50], dtype=np.uint8)
    upper1 = np.array([12, 255, 255], dtype=np.uint8)
    lower2 = np.array([168, 80, 50], dtype=np.uint8)
    upper2 = np.array([180, 255, 255], dtype=np.uint8)
    mask = cv2.inRange(hsv, lower1, upper1) | cv2.inRange(hsv, lower2, upper2)
    mask = cv2.medianBlur(mask, 5)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    return mask


def detect_red(frame: np.ndarray, min_area_ratio: float) -> tuple[list[dict[str, Any]], bytes | None]:
    height, width = frame.shape[:2]
    mask = red_mask(frame)
    contours = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[-2]
    detections: list[dict[str, Any]] = []
    min_area = float(width * height) * min_area_ratio

    annotated = frame.copy()
    for contour in contours:
        area_px = float(cv2.contourArea(contour))
        if area_px < min_area:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        score = min(1.0, area_px / max(float(w * h), 1.0))
        det = {
            "label": "red_object",
            "class_id": -1,
            "score": round(score, 4),
            "bbox_xyxy": [x, y, x + w, y + h],
            "cx": round((x + w / 2.0) / width, 4),
            "cy": round((y + h / 2.0) / height, 4),
            "w": round(w / width, 4),
            "h": round(h / height, 4),
            "area": round(area_px / float(width * height), 4),
        }
        detections.append(det)
        cv2.rectangle(annotated, (x, y), (x + w, y + h), (0, 255, 255), 2)
        cv2.putText(
            annotated,
            "red_object %.2f" % det["area"],
            (x, max(18, y - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (0, 255, 255),
            2,
        )

    detections.sort(key=lambda item: (float(item["area"]), float(item["score"])), reverse=True)
    ok, encoded = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    return detections, encoded.tobytes() if ok else None


class DetectorWorker(threading.Thread):
    def __init__(self, args: argparse.Namespace) -> None:
        super().__init__(daemon=True)
        self.args = args
        self.stop_event = threading.Event()
        self.last_log_ms = 0

    def run(self) -> None:
        with STATE_LOCK:
            STATE["running"] = True
        period = 1.0 / max(0.1, float(self.args.detect_hz))
        while not self.stop_event.is_set():
            start = time.time()
            try:
                frame = fetch_jpeg(self.args.image_url, self.args.fetch_timeout_sec)
                detections, annotated = detect_red(frame, self.args.min_area_ratio)
                height, width = frame.shape[:2]
                best = detections[0] if detections else None
                with STATE_LOCK:
                    STATE.update({
                        "ok": True,
                        "error": None,
                        "detections": detections,
                        "best": best,
                        "image_width": width,
                        "image_height": height,
                        "detect_ts_ms": now_ms(),
                        "annotated_jpg": annotated,
                    })
                self.log(best, len(detections))
            except Exception as exc:
                with STATE_LOCK:
                    STATE.update({"ok": False, "error": str(exc), "detect_ts_ms": now_ms()})
                if self.args.debug:
                    print("[RED_VISION] error:", exc, flush=True)
            time.sleep(max(0.0, period - (time.time() - start)))

    def log(self, best: dict[str, Any] | None, count: int) -> None:
        if not self.args.debug:
            return
        t = now_ms()
        if t - self.last_log_ms < 1000:
            return
        self.last_log_ms = t
        if best:
            print(
                "[RED_VISION] cx={cx:.3f} area={area:.3f} count={count}".format(
                    cx=float(best["cx"]),
                    area=float(best["area"]),
                    count=count,
                ),
                flush=True,
            )
        else:
            print("[RED_VISION] no red object", flush=True)


class RedVisionHandler(BaseHTTPRequestHandler):
    server_version = "PuppyPiRedObjectVision/1.0"

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        if path == "/health":
            self.send_json({"ok": True, "service": "red_object_vision", "ts_ms": now_ms()})
        elif path in {"/latest_detection", "/latest_vision_state"}:
            target = qs.get("target", [""])[0] or None
            self.send_json(self.state_payload(target))
        elif path == "/annotated.jpg":
            self.send_annotated()
        elif path == "/preview":
            self.send_preview()
        else:
            self.send_error(404, "not found")

    def state_payload(self, target_label: str | None = None) -> dict[str, Any]:
        with STATE_LOCK:
            state = {k: v for k, v in STATE.items() if k != "annotated_jpg"}
        target = state.get("best")
        if target_label and str(target_label).lower() not in {"red_object", "red", "红色物体", "红色小物体"}:
            target = None
        return {
            **state,
            "target_label": target_label or "red_object",
            "target": target,
            "age_ms": now_ms() - int(state["detect_ts_ms"]) if state.get("detect_ts_ms") else None,
            "ts_ms": now_ms(),
        }

    def send_annotated(self) -> None:
        with STATE_LOCK:
            data = STATE.get("annotated_jpg")
        if not data:
            self.send_error(404, "no annotated image yet")
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_preview(self) -> None:
        html = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>PuppyPi Red Object Vision</title></head>
<body style="font-family:sans-serif;background:#1d211b;color:#f8f2df">
<main style="max-width:1100px;margin:24px auto">
<h1>PuppyPi Red Object Vision</h1>
<p><a style="color:#8fe0b5" href="/latest_vision_state">/latest_vision_state</a></p>
<img id="img" style="max-width:100%" src="/annotated.jpg">
<pre id="json"></pre>
</main>
<script>
async function tick(){
  document.getElementById('img').src='/annotated.jpg?ts='+Date.now();
  const r=await fetch('/latest_vision_state');
  document.getElementById('json').textContent=JSON.stringify(await r.json(),null,2);
}
tick(); setInterval(tick, 800);
</script>
</body></html>"""
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, payload: Any) -> None:
        data = json_bytes(payload)
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "debug", False):
            super().log_message(fmt, *args)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Detect red objects from latest PuppyPi frame")
    parser.add_argument("--image-url", default="http://127.0.0.1:8877/latest")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8891)
    parser.add_argument("--detect-hz", type=float, default=2.0)
    parser.add_argument("--fetch-timeout-sec", type=float, default=1.0)
    parser.add_argument("--min-area-ratio", type=float, default=0.0015)
    parser.add_argument("--debug", type=int, choices=[0, 1], default=1)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    worker = DetectorWorker(args)
    worker.start()
    server = ThreadingHTTPServer((args.host, args.port), RedVisionHandler)
    server.debug = bool(args.debug)
    print("[RED_VISION] listening on http://%s:%d" % (args.host, args.port), flush=True)
    print("[RED_VISION] preview: http://127.0.0.1:%d/preview" % args.port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        worker.stop_event.set()
        server.server_close()
        print("[RED_VISION] stopped", flush=True)


if __name__ == "__main__":
    main()
