#!/usr/bin/env python3
"""YOLOv8s vision sidecar for PuppyPi camera frames.

This script intentionally does not modify the existing PuppyPi realtime VLM
stack. It reads the latest JPEG from the PC frame receiver and exposes YOLO
detections over small HTTP endpoints for later control logic.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen

import cv2
import numpy as np
from ultralytics import YOLO


ROOT = Path(__file__).resolve().parent
DEFAULT_MODEL = ROOT / "yolov8s.pt"

STATE_LOCK = threading.Lock()
STATE: dict[str, Any] = {
    "ok": False,
    "running": False,
    "error": None,
    "detections": [],
    "best": None,
    "targets_by_label": {},
    "image_width": None,
    "image_height": None,
    "frame_ts_ms": None,
    "detect_ts_ms": None,
    "annotated_jpg": None,
}

ALIASES = {
    "person": {"person", "people", "human", "人", "人体", "行人"},
    "bottle": {"bottle", "瓶子", "水瓶", "矿泉水", "饮料瓶", "瓶"},
    "cup": {"cup", "杯子", "水杯", "茶杯", "杯"},
    "chair": {"chair", "椅子", "座椅"},
    "laptop": {"laptop", "电脑", "笔记本", "笔记本电脑"},
    "cell phone": {"cell phone", "phone", "手机"},
}


def now_ms() -> int:
    return int(time.time() * 1000)


def json_bytes(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def normalize_label(value: str | None) -> str:
    return (value or "").strip().lower()


def label_matches(detection_label: str, target_label: str) -> bool:
    target = normalize_label(target_label)
    label = normalize_label(detection_label)
    if not target:
        return True
    if label == target:
        return True
    alias_set = ALIASES.get(label, set())
    return target in {normalize_label(item) for item in alias_set}


def fetch_jpeg(url: str, timeout_sec: float) -> np.ndarray:
    req = Request(url, headers={"User-Agent": "PuppyPi-YOLOv8s-Vision/1.0"})
    with urlopen(req, timeout=timeout_sec) as resp:
        data = resp.read()
    arr = np.frombuffer(data, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None:
        raise RuntimeError("latest frame is not a valid JPEG")
    return frame


def detection_to_dict(box: Any, names: dict[int, str], width: int, height: int) -> dict[str, Any]:
    cls_id = int(box.cls[0].item())
    score = float(box.conf[0].item())
    x1, y1, x2, y2 = [float(v) for v in box.xyxy[0].tolist()]
    w = max(0.0, x2 - x1)
    h = max(0.0, y2 - y1)
    return {
        "label": names.get(cls_id, str(cls_id)),
        "class_id": cls_id,
        "score": round(score, 4),
        "bbox_xyxy": [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)],
        "cx": round(((x1 + x2) / 2.0) / width, 4),
        "cy": round(((y1 + y2) / 2.0) / height, 4),
        "w": round(w / width, 4),
        "h": round(h / height, 4),
        "area": round((w * h) / float(width * height), 4),
    }


def best_by_label(detections: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for det in detections:
        label = str(det["label"])
        old = result.get(label)
        if old is None or float(det["score"]) > float(old["score"]):
            result[label] = det
    return result


def pick_best(detections: list[dict[str, Any]], target_label: str | None = None) -> dict[str, Any] | None:
    candidates = [
        det for det in detections
        if not target_label or label_matches(str(det.get("label", "")), target_label)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda det: (float(det.get("score", 0.0)), float(det.get("area", 0.0))))


class DetectorWorker(threading.Thread):
    def __init__(self, args: argparse.Namespace, model: YOLO) -> None:
        super().__init__(daemon=True)
        self.args = args
        self.model = model
        self.names = {int(k): str(v) for k, v in model.names.items()}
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
                height, width = frame.shape[:2]
                results = self.model.predict(frame, conf=self.args.conf, verbose=False)
                result = results[0]
                detections = [
                    detection_to_dict(box, self.names, width, height)
                    for box in result.boxes
                ]

                annotated = result.plot()
                ok, encoded = cv2.imencode(
                    ".jpg",
                    annotated,
                    [int(cv2.IMWRITE_JPEG_QUALITY), int(self.args.jpeg_quality)],
                )
                annotated_jpg = encoded.tobytes() if ok else None
                best = pick_best(detections)

                with STATE_LOCK:
                    STATE.update({
                        "ok": True,
                        "error": None,
                        "detections": detections,
                        "best": best,
                        "targets_by_label": best_by_label(detections),
                        "image_width": width,
                        "image_height": height,
                        "frame_ts_ms": now_ms(),
                        "detect_ts_ms": now_ms(),
                        "annotated_jpg": annotated_jpg,
                    })

                self._log(detections, best)
            except Exception as exc:
                with STATE_LOCK:
                    STATE.update({
                        "ok": False,
                        "error": str(exc),
                        "detect_ts_ms": now_ms(),
                    })
                self._log_error(str(exc))

            elapsed = time.time() - start
            time.sleep(max(0.0, period - elapsed))

    def _log(self, detections: list[dict[str, Any]], best: dict[str, Any] | None) -> None:
        if not self.args.debug:
            return
        t = now_ms()
        if t - self.last_log_ms < 1000:
            return
        self.last_log_ms = t
        if best:
            print(
                "[YOLO_VISION] best={label} score={score:.3f} cx={cx:.3f} area={area:.3f} count={count}".format(
                    label=best["label"],
                    score=float(best["score"]),
                    cx=float(best["cx"]),
                    area=float(best["area"]),
                    count=len(detections),
                ),
                flush=True,
            )
        else:
            print("[YOLO_VISION] no detection", flush=True)

    def _log_error(self, message: str) -> None:
        if self.args.debug:
            print(f"[YOLO_VISION] error: {message}", flush=True)


class VisionHandler(BaseHTTPRequestHandler):
    server_version = "PuppyPiYOLOv8sVision/1.0"

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        if path == "/health":
            self.send_json({"ok": True, "service": "yolov8s_vision", "ts_ms": now_ms()})
        elif path == "/classes":
            self.send_json(self.classes_payload())
        elif path in {"/latest_detection", "/latest_vision_state"}:
            target = unquote(qs.get("target", [""])[0]).strip()
            self.send_json(self.state_payload(target_label=target))
        elif path == "/annotated.jpg":
            self.send_annotated()
        elif path == "/preview":
            self.send_preview()
        else:
            self.send_error(404, "not found")

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "debug", False):
            super().log_message(fmt, *args)

    def classes_payload(self) -> dict[str, Any]:
        names = getattr(self.server, "names", {})
        labels = [names[k] for k in sorted(names)]
        return {
            "ok": True,
            "count": len(labels),
            "classes": labels,
            "aliases": {k: sorted(v) for k, v in ALIASES.items()},
            "note": "YOLOv8s COCO includes person/cup/bottle etc.; face is not a separate COCO class.",
            "ts_ms": now_ms(),
        }

    def state_payload(self, target_label: str = "") -> dict[str, Any]:
        with STATE_LOCK:
            state = {k: v for k, v in STATE.items() if k != "annotated_jpg"}
        detections = state.get("detections") or []
        target = pick_best(detections, target_label) if target_label else state.get("best")
        return {
            **state,
            "target_label": target_label or None,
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
        html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>PuppyPi YOLOv8s Vision</title>
  <style>
    body {{ margin: 0; font-family: "Microsoft YaHei", sans-serif; background: #1f241f; color: #f7f1df; }}
    main {{ max-width: 1100px; margin: 24px auto; padding: 0 18px; }}
    img {{ max-width: 100%; border-radius: 18px; border: 1px solid rgba(255,255,255,.18); }}
    pre {{ white-space: pre-wrap; background: #11150f; padding: 16px; border-radius: 14px; }}
    a {{ color: #8fe0b5; }}
  </style>
</head>
<body>
  <main>
    <h1>PuppyPi YOLOv8s Vision</h1>
    <p>检测结果：<a href="/latest_vision_state">/latest_vision_state</a>，类别列表：<a href="/classes">/classes</a></p>
    <img id="view" src="/annotated.jpg?ts={now_ms()}" />
    <pre id="json">loading...</pre>
  </main>
  <script>
    async function refresh() {{
      document.getElementById('view').src = '/annotated.jpg?ts=' + Date.now();
      const res = await fetch('/latest_vision_state');
      document.getElementById('json').textContent = JSON.stringify(await res.json(), null, 2);
    }}
    refresh();
    setInterval(refresh, 800);
  </script>
</body>
</html>"""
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run YOLOv8s detection on PuppyPi camera frames.")
    parser.add_argument("--image-url", default="http://127.0.0.1:8877/latest", help="JPEG URL from frame receiver")
    parser.add_argument("--model", default=str(DEFAULT_MODEL), help="YOLO model path, default: yolo_detection/yolov8s.pt")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host")
    parser.add_argument("--port", type=int, default=8890, help="HTTP port")
    parser.add_argument("--conf", type=float, default=0.35, help="YOLO confidence threshold")
    parser.add_argument("--detect-hz", type=float, default=2.0, help="Detection frequency")
    parser.add_argument("--fetch-timeout-sec", type=float, default=2.0, help="Frame fetch timeout")
    parser.add_argument("--jpeg-quality", type=int, default=82, help="Annotated JPEG quality")
    parser.add_argument("--debug", type=int, choices=[0, 1], default=1, help="Print detection logs")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    model_path = Path(args.model)
    if not model_path.exists():
        raise FileNotFoundError(f"model not found: {model_path}")

    print("[YOLO_VISION] loading model:", model_path, flush=True)
    model = YOLO(str(model_path))
    worker = DetectorWorker(args, model)
    worker.start()

    server = ThreadingHTTPServer((args.host, args.port), VisionHandler)
    server.debug = bool(args.debug)
    server.names = {int(k): str(v) for k, v in model.names.items()}
    print(f"[YOLO_VISION] listening on http://{args.host}:{args.port}", flush=True)
    print("[YOLO_VISION] preview: /preview", flush=True)
    print("[YOLO_VISION] classes: /classes", flush=True)
    print("[YOLO_VISION] latest: /latest_vision_state?target=cup", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        worker.stop_event.set()
        server.server_close()
        print("[YOLO_VISION] stopped", flush=True)


if __name__ == "__main__":
    main()
