#!/usr/bin/env python3
# coding: utf-8
"""Bridge Doubao realtime ASR text to visual approach tasks.

This is a sidecar service. It does not modify the existing PC realtime server.
It polls /api/voice_text/state, recognizes phrases like "走到瓶子面前", and
exposes a queue consumed by the PuppyPi visual motion executor.
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen


TARGET_ALIASES = {
    "red_object": ("草莓", "红色物体", "红色小物体", "红色东西", "红色目标", "红色小方块", "红色方块", "红色球", "红色玩具"),
    "bottle": ("瓶子", "水瓶", "矿泉水", "饮料瓶", "bottle"),
    "person": ("人", "人类", "行人", "前面的人", "person"),
    "cup": ("杯子", "水杯", "茶杯", "cup"),
    "chair": ("椅子", "chair"),
    "keyboard": ("键盘", "keyboard"),
    "laptop": ("电脑", "笔记本", "笔记本电脑", "laptop"),
    "cell phone": ("手机", "电话", "cell phone", "phone"),
    "potted plant": ("绿植", "植物", "盆栽", "potted plant"),
}

APPROACH_CUES = (
    "走到",
    "走去",
    "过去",
    "靠近",
    "到",
    "去",
    "来到",
    "移动到",
    "找",
    "寻找",
)

APPROACH_SUFFIXES = (
    "面前",
    "前面",
    "旁边",
    "那里",
    "附近",
    "跟前",
    "那边",
)

PICK_CUES = (
    "拿",
    "拿起",
    "拿过来",
    "带过来",
    "取",
    "取回",
    "取过来",
    "夹",
    "夹起",
    "夹起来",
    "抓",
    "抓起",
    "捡",
    "捡起",
)

DELIVER_TO_PERSON_CUES = (
    "给我",
    "给人",
    "给前面的人",
    "送给",
    "送到人",
    "送到我",
    "拿给",
    "递给",
    "交给",
    "放到人",
    "放到我",
)

GREETING_CUES = (
    "打招呼",
    "打个招呼",
    "给大家打个招呼",
    "给大家打招呼",
    "和大家打个招呼",
    "向大家打个招呼",
    "跟大家打个招呼",
    "介绍一下自己",
    "自我介绍",
)

STATE_LOCK = threading.Lock()
STATE: dict[str, Any] = {
    "started_ms": int(time.time() * 1000),
    "queue": [],
    "history": [],
    "last_seen_event_ts_ms": 0,
    "last_seen_text": "",
    "last_enqueued_norm": "",
    "last_enqueued_ts_ms": 0,
    "last_task": None,
    "last_error": None,
}


def now_ms() -> int:
    return int(time.time() * 1000)


def json_bytes(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def normalize_text(text: str) -> str:
    return re.sub(r"[\s,，.。!！?？;；:：、]+", "", str(text or ""))


def looks_final(text: str) -> bool:
    return str(text or "").rstrip().endswith(("。", "！", "？", ".", "!", "?"))


def fetch_json(url: str, timeout_sec: float) -> dict[str, Any]:
    req = Request(url, headers={"User-Agent": "PuppyPi-VoiceVisualTaskBridge/1.0"})
    with urlopen(req, timeout=timeout_sec) as resp:
        return json.loads(resp.read().decode("utf-8"))


def label_from_text(text: str) -> tuple[str | None, str | None]:
    for label, aliases in TARGET_ALIASES.items():
        for alias in aliases:
            if alias and alias in text:
                return label, alias
    return None, None


def parse_visual_task(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    label, alias = label_from_text(raw)
    if not label:
        return None
    if not any(cue in raw for cue in APPROACH_CUES):
        return None
    # Prefer phrases that explicitly point to the target, but allow "找瓶子".
    if not any(suffix in raw for suffix in APPROACH_SUFFIXES) and not any(cue in raw for cue in ("找", "寻找", "靠近")):
        return None
    return {
        "action": "vision_approach",
        "target_label": label,
        "target_alias": alias,
        "source_text": raw,
        "duration_sec": 0.0,
    }


def parse_pick_task(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    label, alias = label_from_text(raw)
    if label != "red_object":
        return None
    if not any(cue in raw for cue in PICK_CUES):
        return None
    return_to_person = any(cue in raw for cue in DELIVER_TO_PERSON_CUES)
    return {
        "action": "pick_red_object",
        "target_label": "red_object",
        "target_alias": alias or "红色物体",
        "source_text": raw,
        "return_to_person": return_to_person,
        "duration_sec": 0.0,
    }


def parse_greeting_task(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    normalized = normalize_text(raw)
    if not any(normalize_text(cue) in normalized for cue in GREETING_CUES):
        return None
    return {
        "action": "action_group",
        "action_group_name": "wave.d6ac",
        "target_alias": "挥手打招呼",
        "source_text": raw,
        "duration_sec": 0.0,
        "reply": "大家好，我是 PuppyPi 智能视觉机器狗，很高兴见到大家。",
    }


def enqueue_task(text: str, task: dict[str, Any], source: str) -> dict[str, Any]:
    with STATE_LOCK:
        seq = len(STATE["history"]) + len(STATE["queue"]) + 1
        command_id = "visual_%06d" % seq
        item = dict(task)
        item.update({
            "command_id": command_id,
            "index": 0,
            "source": source,
            "queued_ms": now_ms(),
        })
        STATE["queue"].append(item)
        reply = item.get("reply")
        if not reply:
            if item.get("action") == "action_group":
                reply = "好的，我来%s。" % item.get("target_alias", "执行动作")
            else:
                reply = "好的，我去靠近%s。" % item.get("target_alias", "目标")
        command = {
            "command_id": command_id,
            "text": text,
            "source": source,
            "actions": [item],
            "reply": reply,
            "queued_ms": item["queued_ms"],
        }
        STATE["last_task"] = command
        STATE["history"].append(command)
        STATE["history"] = STATE["history"][-50:]
        STATE["last_enqueued_norm"] = normalize_text(text)
        STATE["last_enqueued_ts_ms"] = item["queued_ms"]
        return command


class VoicePoller(threading.Thread):
    def __init__(self, args: argparse.Namespace) -> None:
        super().__init__(daemon=True)
        self.args = args
        self.stop_event = threading.Event()

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                with STATE_LOCK:
                    STATE["last_error"] = str(exc)
                if self.args.debug:
                    print("[VISUAL_BRIDGE] poll error:", exc, flush=True)
            time.sleep(max(0.1, self.args.poll_sec))

    def poll_once(self) -> None:
        data = fetch_json(self.args.voice_state_url, self.args.fetch_timeout_sec)
        events = data.get("events") or []
        for event in events:
            ts = int(event.get("ts_ms", 0) or 0)
            text = str(event.get("text", "") or "").strip()
            is_user = bool(event.get("is_user"))
            if not is_user or not text:
                continue
            with STATE_LOCK:
                last_seen = int(STATE.get("last_seen_event_ts_ms", 0) or 0)
            if ts <= last_seen:
                continue

            with STATE_LOCK:
                STATE["last_seen_event_ts_ms"] = ts
                STATE["last_seen_text"] = text

            task = parse_greeting_task(text) or parse_pick_task(text) or parse_visual_task(text)
            if not task:
                continue
            if task.get("action") != "action_group" and not looks_final(text):
                continue

            norm = normalize_text(text)
            with STATE_LOCK:
                last_norm = STATE.get("last_enqueued_norm", "")
                last_ts = int(STATE.get("last_enqueued_ts_ms", 0) or 0)
            if norm == last_norm and now_ms() - last_ts < self.args.duplicate_window_ms:
                continue

            command = enqueue_task(text, task, source="voice_visual_bridge")
            if self.args.debug:
                print("[VISUAL_BRIDGE] enqueued:", json.dumps(command, ensure_ascii=False), flush=True)


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "PuppyPiVoiceVisualBridge/1.0"

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/visual_motion/state":
            with STATE_LOCK:
                payload = {**STATE, "queue_len": len(STATE["queue"]), "ts_ms": now_ms()}
            self.send_json({"ok": True, **payload})
        elif path == "/api/visual_motion/next":
            self.handle_next()
        elif path == "/health":
            self.send_json({"ok": True, "service": "voice_visual_task_bridge", "ts_ms": now_ms()})
        else:
            self.send_error(404, "not found")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/visual_motion/clear":
            with STATE_LOCK:
                cleared = len(STATE["queue"])
                STATE["queue"] = []
            self.send_json({"ok": True, "cleared": cleared, "ts_ms": now_ms()})
        elif path == "/api/visual_motion/enqueue":
            payload = self.read_json()
            text = str(payload.get("text", "") or "")
            task = parse_greeting_task(text) or parse_pick_task(text) or parse_visual_task(text) or {
                "action": "vision_approach",
                "target_label": str(payload.get("target_label", "") or "bottle"),
                "target_alias": str(payload.get("target_alias", "") or payload.get("target_label", "") or "bottle"),
                "source_text": text,
                "duration_sec": 0.0,
            }
            command = enqueue_task(text or task["target_alias"], task, source="api")
            self.send_json({"ok": True, "command": command, "ts_ms": now_ms()})
        else:
            self.send_error(404, "not found")

    def handle_next(self) -> None:
        with STATE_LOCK:
            if STATE["queue"]:
                action = STATE["queue"].pop(0)
                action["dequeued_ms"] = now_ms()
                payload = {"ok": True, "has_action": True, "action": action, "queue_len": len(STATE["queue"])}
            else:
                payload = {"ok": True, "has_action": False, "action": {"action": "idle"}, "queue_len": 0}
        payload["ts_ms"] = now_ms()
        self.send_json(payload)

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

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
    parser = argparse.ArgumentParser(description="Voice text to visual approach task bridge")
    parser.add_argument("--voice-state-url", default="http://127.0.0.1:8787/api/voice_text/state")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--poll-sec", type=float, default=0.25)
    parser.add_argument("--fetch-timeout-sec", type=float, default=1.0)
    parser.add_argument("--duplicate-window-ms", type=int, default=6000)
    parser.add_argument("--debug", type=int, choices=[0, 1], default=1)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    poller = VoicePoller(args)
    poller.start()
    server = ThreadingHTTPServer((args.host, args.port), BridgeHandler)
    server.debug = bool(args.debug)
    print("[VISUAL_BRIDGE] listening on http://%s:%d" % (args.host, args.port), flush=True)
    print("[VISUAL_BRIDGE] state: /api/visual_motion/state", flush=True)
    print("[VISUAL_BRIDGE] next : /api/visual_motion/next", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        poller.stop_event.set()
        server.server_close()
        print("[VISUAL_BRIDGE] stopped", flush=True)


if __name__ == "__main__":
    main()
