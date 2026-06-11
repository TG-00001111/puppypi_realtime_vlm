#!/usr/bin/env python3
# coding: utf-8
"""Local PC camera/microphone + RTC/dialog validation server."""

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import json
import re
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "web"
CONFIG_DIR = ROOT / "config"
RTC_CONFIG_PATH = CONFIG_DIR / "doubao_rtc_config.json"
CAPTURE_DIR = ROOT / "captures"
FRAME_DIR = CAPTURE_DIR / "frames"
AUDIO_DIR = CAPTURE_DIR / "audio"

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webm": "audio/webm",
}

STATE = {
    "started_ms": int(time.time() * 1000),
    "frame_count": 0,
    "audio_count": 0,
    "latest_frame": None,
    "latest_audio": None,
    "dialog_active": False,
    "dialog_messages": [],
    "voice_chat_active": False,
    "voice_chat_task_id": None,
    "voice_chat_last_request": None,
    "voice_chat_last_result": None,
    "voice_chat_last_error": None,
    "voice_text_events": [],
    "voice_text_last_event": None,
    "voice_text_last_enqueued": None,
    "voice_text_pending_motion": None,
    "motion_queue": [],
    "motion_history": [],
    "motion_last_command": None,
    "motion_seq": 0,
}


def now_ms():
    return int(time.time() * 1000)


def normalize_motion_text(text):
    """Normalize streaming ASR text so partial/final variants dedupe together."""
    text = str(text or "")
    return re.sub(r"[\s,，.。!！?？;；:：、]+", "", text)


def text_looks_final(text):
    return str(text or "").rstrip().endswith(("。", "！", "？", ".", "!", "?"))


def payload_has_final_flag(value):
    if isinstance(value, dict):
        for key, item in value.items():
            key_norm = str(key).replace("_", "").replace("-", "").lower()
            if key_norm in (
                "definite",
                "isfinal",
                "final",
                "completed",
                "sentenceend",
                "speechend",
                "utteranceend",
            ) and bool(item):
                return True
            if payload_has_final_flag(item):
                return True
    elif isinstance(value, list):
        return any(payload_has_final_flag(item) for item in value)
    return False


def json_bytes(data):
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def compact_json_bytes(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


CN_NUM = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "俩": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

SPEED_PROFILE = {
    "slow": {"forward": 5.0, "yaw": 0.18, "label": "慢速"},
    "medium": {"forward": 8.0, "yaw": 0.25, "label": "中速"},
    "fast": {"forward": 12.0, "yaw": 0.35, "label": "快速"},
}

ACTION_KEYWORDS = [
    ("stop", ("停止", "停下", "停住", "别动", "不要动")),
    ("turn_left", ("左转", "左拐", "往左", "向左", "左边转")),
    ("turn_right", ("右转", "右拐", "往右", "向右", "右边转")),
    ("forward", ("前进", "往前", "向前", "前走", "走")),
    ("backward", ("后退", "往后", "向后", "倒退")),
]


def cn_number_to_float(text):
    text = str(text or "").strip()
    if not text:
        return None
    if text == "半":
        return 0.5
    if "点" in text:
        left, right = text.split("点", 1)
        base = cn_number_to_float(left) or 0
        frac = "".join(str(CN_NUM.get(ch, "")) for ch in right)
        if frac:
            return float("%d.%s" % (int(base), frac))
    if "十" in text:
        left, _, right = text.partition("十")
        tens = CN_NUM.get(left, 1) if left else 1
        ones = CN_NUM.get(right, 0) if right else 0
        return float(tens * 10 + ones)
    if len(text) == 1 and text in CN_NUM:
        return float(CN_NUM[text])
    total = 0
    for ch in text:
        if ch not in CN_NUM:
            return None
        total = total * 10 + CN_NUM[ch]
    return float(total)


def detect_speed_level(text, fallback="medium"):
    text = str(text or "")
    if any(word in text for word in ("快点", "快一点", "快些", "快走", "快速", "跑快", "加速")):
        return "fast"
    if any(word in text for word in ("慢点", "慢一点", "慢些", "慢慢", "低速", "减速")):
        return "slow"
    if any(word in text for word in ("中速", "正常", "不快不慢", "普通")):
        return "medium"
    return fallback


def extract_duration_sec(text, default_sec):
    text = str(text or "")
    match = re.search(r"(\d+(?:\.\d+)?)\s*(?:秒|秒钟|s|sec)", text, flags=re.IGNORECASE)
    if match:
        return max(0.1, min(30.0, float(match.group(1))))
    match = re.search(r"([零〇一二两俩三四五六七八九十半点]+)\s*(?:秒|秒钟)", text)
    if match:
        value = cn_number_to_float(match.group(1))
        if value is not None:
            return max(0.1, min(30.0, float(value)))
    if any(word in text for word in ("一下", "一会", "一会儿")):
        return 1.0
    return float(default_sec)


def find_motion_mentions(text):
    mentions = []
    for action, keywords in ACTION_KEYWORDS:
        for keyword in keywords:
            start = text.find(keyword)
            while start >= 0:
                # "往前走" should be one forward command, not "往前" + generic "走".
                if action == "forward" and keyword == "走":
                    prefix = text[max(0, start - 4):start]
                    if any(cue in prefix for cue in ("前", "后", "左", "右", "往前", "向前", "往后", "向后")):
                        start = text.find(keyword, start + len(keyword))
                        continue
                mentions.append((start, start + len(keyword), action, keyword))
                start = text.find(keyword, start + len(keyword))
    mentions.sort(key=lambda item: item[0])

    deduped = []
    occupied = []
    for item in mentions:
        start, end, action, _ = item
        if any(not (end <= a or start >= b) for a, b in occupied):
            continue
        deduped.append(item)
        occupied.append((start, end))
    return deduped


def parse_motion_actions(text):
    text = str(text or "").strip()
    if not text:
        return []

    global_speed = detect_speed_level(text)
    mentions = find_motion_mentions(text)
    actions = []
    for idx, (start, end, action, keyword) in enumerate(mentions):
        next_start = mentions[idx + 1][0] if idx + 1 < len(mentions) else len(text)
        segment = text[start:next_start]
        speed_level = detect_speed_level(segment, global_speed)
        speed = SPEED_PROFILE[speed_level]
        if action in ("turn_left", "turn_right"):
            duration = extract_duration_sec(segment, 1.0)
            yaw = speed["yaw"] if action == "turn_left" else -speed["yaw"]
            x = 0.0
        elif action == "forward":
            duration = extract_duration_sec(segment, 2.0)
            x = speed["forward"]
            yaw = 0.0
        elif action == "backward":
            duration = extract_duration_sec(segment, 1.5)
            x = -speed["forward"] * 0.7
            yaw = 0.0
        elif action == "stop":
            duration = 0.0
            x = 0.0
            yaw = 0.0
        else:
            continue
        actions.append({
            "action": action,
            "keyword": keyword,
            "duration_sec": round(duration, 2),
            "x": round(x, 3),
            "yaw": round(yaw, 3),
            "speed_level": speed_level,
            "speed_label": speed["label"],
            "source_segment": segment,
        })
    return actions


def motion_reply(actions):
    if not actions:
        return "我还没有识别到明确的运动指令。你可以说：先前进五秒，再左转。"
    names = {
        "forward": "前进",
        "backward": "后退",
        "turn_left": "左转",
        "turn_right": "右转",
        "stop": "停止",
    }
    parts = []
    for action in actions:
        name = names.get(action["action"], action["action"])
        if action["action"] == "stop":
            parts.append("停止")
        else:
            parts.append("%s%s%.1f秒" % (action["speed_label"], name, action["duration_sec"]))
    return "好的，我会" + "，然后".join(parts) + "。"


def enqueue_motion_actions(text, actions, source="unknown"):
    STATE["motion_seq"] += 1
    command_id = "motion_%06d" % STATE["motion_seq"]
    queued = []
    for index, action in enumerate(actions):
        item = dict(action)
        item.update({
            "command_id": command_id,
            "index": index,
            "source": source,
            "source_text": text,
            "queued_ms": now_ms(),
        })
        queued.append(item)
    STATE["motion_queue"].extend(queued)
    command = {
        "command_id": command_id,
        "text": text,
        "source": source,
        "actions": queued,
        "reply": motion_reply(actions),
        "queued_ms": now_ms(),
    }
    STATE["motion_last_command"] = command
    STATE["motion_history"].append(command)
    STATE["motion_history"] = STATE["motion_history"][-50:]
    return command


def enqueue_motion_if_ready(text, actions, payload, source, event_ts):
    """Debounce streaming ASR so only final/stable motion text reaches PuppyPi."""
    norm = normalize_motion_text(text)
    last_enqueued = STATE.get("voice_text_last_enqueued") or {}
    last_ts = int(last_enqueued.get("ts_ms", 0) or 0)
    if last_enqueued.get("norm") == norm and event_ts - last_ts < 5000:
        return None, False, True, "duplicate"

    is_final = text_looks_final(text) or payload_has_final_flag(payload)
    pending = STATE.get("voice_text_pending_motion") or {}
    pending_norm = pending.get("norm", "")

    if pending_norm and (norm.startswith(pending_norm) or pending_norm.startswith(norm)):
        STATE["voice_text_pending_motion"] = {
            "text": text,
            "norm": norm,
            "actions": actions,
            "source": source,
            "ts_ms": event_ts,
        }
        if not is_final:
            return None, False, False, "pending_streaming"
    elif not is_final:
        STATE["voice_text_pending_motion"] = {
            "text": text,
            "norm": norm,
            "actions": actions,
            "source": source,
            "ts_ms": event_ts,
        }
        return None, False, False, "pending_streaming"

    STATE["voice_text_pending_motion"] = None
    command = enqueue_motion_actions(text, actions, source="voice_text_callback")
    STATE["voice_text_last_enqueued"] = {
        "text": text,
        "norm": norm,
        "ts_ms": event_ts,
        "source": source,
        "command_id": command["command_id"],
    }
    return command, True, False, "final_enqueued"


def flush_pending_motion(source, event_ts):
    pending = STATE.get("voice_text_pending_motion")
    if not pending:
        return None
    if event_ts - int(pending.get("ts_ms", 0) or 0) < 300:
        return None
    text = pending.get("text") or ""
    actions = pending.get("actions") or []
    norm = pending.get("norm") or normalize_motion_text(text)
    STATE["voice_text_pending_motion"] = None
    if not text or not actions:
        return None
    last_enqueued = STATE.get("voice_text_last_enqueued") or {}
    if last_enqueued.get("norm") == norm and event_ts - int(last_enqueued.get("ts_ms", 0) or 0) < 5000:
        return None
    command = enqueue_motion_actions(text, actions, source="voice_text_callback")
    STATE["voice_text_last_enqueued"] = {
        "text": text,
        "norm": norm,
        "ts_ms": event_ts,
        "source": source,
        "command_id": command["command_id"],
    }
    return command


TEXT_CANDIDATE_KEYS = {
    "text",
    "Text",
    "transcript",
    "Transcript",
    "asr_text",
    "ASRText",
    "asrText",
    "sentence",
    "Sentence",
    "utterance",
    "Utterance",
    "content",
    "Content",
    "message",
    "Message",
    "body",
    "Body",
    "result",
    "Result",
    "文本",
    "识别文本",
    "字幕",
    "内容",
    "消息",
}

ROLE_KEYS = {
    "role",
    "Role",
    "speaker",
    "Speaker",
    "user_id",
    "userId",
    "UserId",
    "uid",
    "UID",
    "角色",
    "说话人",
    "用户",
    "用户ID",
}


def collect_text_candidates(value, path=""):
    candidates = []
    if value is None:
        return candidates
    if isinstance(value, str):
        text = value.strip()
        key = path.rsplit(".", 1)[-1] if path else ""
        if text and key in TEXT_CANDIDATE_KEYS and len(text) <= 500:
            candidates.append({"path": path, "text": text})
        if text.startswith(("{", "[")):
            try:
                decoded = json.loads(text)
            except Exception:
                decoded = None
            if decoded is not None:
                candidates.extend(collect_text_candidates(decoded, "%s.json" % path if path else "json"))
        return candidates
    if isinstance(value, (int, float, bool)):
        return candidates
    if isinstance(value, list):
        for index, item in enumerate(value):
            candidates.extend(collect_text_candidates(item, "%s[%d]" % (path, index)))
        return candidates
    if isinstance(value, dict):
        for key, item in value.items():
            child_path = ("%s.%s" % (path, key)) if path else str(key)
            candidates.extend(collect_text_candidates(item, child_path))
        return candidates
    return candidates


def flatten_role_values(value):
    values = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ROLE_KEYS and item is not None:
                values.append(str(item).strip())
            values.extend(flatten_role_values(item))
    elif isinstance(value, list):
        for item in value:
            values.extend(flatten_role_values(item))
    return [item for item in values if item]


def infer_voice_text_is_user(payload, text):
    config_response = load_rtc_config()
    rtc = config_response.get("rtc", {}) if config_response.get("ok") else {}
    user_id = str(rtc.get("user_id", "")).strip()
    agent_id = str(rtc.get("voice_chat", {}).get("agent_user_id", "")).strip()
    role_blob = " ".join(flatten_role_values(payload)).lower()
    if agent_id and agent_id.lower() in role_blob:
        return False, "agent_user_id"
    if any(token in role_blob for token in ("assistant", "agent", "bot", "ai")):
        return False, "assistant_role"
    if user_id and user_id.lower() in role_blob:
        return True, "target_user_id"
    if any(token in role_blob for token in ("user", "human", "speaker")):
        return True, "user_role"
    # Some RTC subtitle/message callbacks do not carry a speaker. For motion
    # commands, accept unknown-speaker text but avoid assistant-style echoes.
    if parse_motion_actions(text):
        if text.startswith(("好的", "收到", "我会", "正在", "已经")):
            return False, "assistant_like_confirmation"
        return True, "motion_text_without_role"
    return False, "unknown_non_motion_text"


def choose_voice_text_candidate(payload):
    candidates = collect_text_candidates(payload)
    if not candidates and isinstance(payload, dict):
        direct = str(payload.get("text", "") or "").strip()
        if direct:
            candidates.append({"path": "text", "text": direct})
    if not candidates:
        return "", "", []
    for item in candidates:
        if parse_motion_actions(item["text"]):
            return item["text"], item["path"], candidates
    return candidates[0]["text"], candidates[0]["path"], candidates


def handle_voice_text_payload(payload, source="callback"):
    text, path, candidates = choose_voice_text_candidate(payload)
    event_ts = now_ms()

    if not text:
        command = flush_pending_motion(source, event_ts)
        event = {
            "source": source,
            "text": "",
            "text_path": path,
            "is_user": bool(command),
            "speaker_reason": "flush_pending_motion_on_empty" if command else "no_text",
            "actions": command["actions"] if command else [],
            "enqueued": bool(command),
            "command_id": command["command_id"] if command else None,
            "candidate_count": len(candidates),
            "ts_ms": event_ts,
        }
        STATE["voice_text_last_event"] = event
        STATE["voice_text_events"].append(event)
        STATE["voice_text_events"] = STATE["voice_text_events"][-100:]
        return event, None

    is_user, speaker_reason = infer_voice_text_is_user(payload, text)
    actions = parse_motion_actions(text) if is_user else []
    command = None
    enqueued = False
    duplicate = False
    stream_state = "no_motion"

    if is_user and actions:
        command, enqueued, duplicate, stream_state = enqueue_motion_if_ready(
            text, actions, payload, source, event_ts
        )

    event = {
        "source": source,
        "text": text,
        "text_path": path,
        "is_user": is_user,
        "speaker_reason": speaker_reason,
        "actions": actions,
        "enqueued": enqueued,
        "duplicate": duplicate,
        "stream_state": stream_state,
        "command_id": command["command_id"] if command else None,
        "candidate_count": len(candidates),
        "ts_ms": event_ts,
    }
    STATE["voice_text_last_event"] = event
    STATE["voice_text_events"].append(event)
    STATE["voice_text_events"] = STATE["voice_text_events"][-100:]

    if is_user:
        STATE["dialog_messages"].append(
            {"role": "user", "text": text, "source": "voice_text_callback", "ts_ms": event_ts}
        )
        STATE["dialog_messages"] = STATE["dialog_messages"][-50:]

    print(
        "[VOICE_TEXT] source={source} is_user={is_user} enqueued={enqueued} "
        "duplicate={duplicate} text={text!r}".format(
            source=source,
            is_user=int(is_user),
            enqueued=int(enqueued),
            duplicate=int(duplicate),
            text=text,
        ),
        flush=True,
    )
    return event, command


def load_rtc_config():
    default_config = {
        "sdk_url": "/vendor/vertc/index.min.js",
        "app_id": "",
        "room_id": "roomid_puppypi",
        "user_id": "userid_puppypi",
        "token": "",
        "auto_join_rtc_on_dialog_start": True,
        "auto_start_voice_chat_on_dialog_start": True,
        "auto_stop_voice_chat_on_dialog_stop": True,
        "volcengine": {
            "access_key_id": "",
            "secret_access_key": "",
            "region": "cn-north-1",
            "service": "rtc",
            "endpoint": "https://rtc.volcengineapi.com",
            "api_version": "2024-12-01",
        },
        "voice_chat": {
            "enabled": False,
            "task_id": "",
            "agent_user_id": "ai_puppypi",
            "welcome_message": "你好，我在。",
            "start_body": {
                "AgentConfig": {
                    "AnsMode": 3,
                    "EnableConversationStateCallback": True
                },
                "Config": {
                    "InterruptMode": 0,
                    "ASRConfig": {
                        "Provider": "volcano",
                        "ProviderParams": {
                            "Mode": "bigmodel"
                        },
                        "VADConfig": {
                            "SilenceTime": 600
                        },
                        "VolumeGain": 0.5
                    },
                    "TTSConfig": {
                        "Provider": "volcano",
                        "ProviderParams": {}
                    },
                    "LLMConfig": {
                        "Mode": "ArkV3",
                        "EndPointId": "",
                        "VisionConfig": {
                            "Enable": False
                        }
                    }
                }
            }
        }
    }
    if not RTC_CONFIG_PATH.exists():
        return {
            "ok": True,
            "configured": False,
            "voice_chat_configured": False,
            "message": "RTC config file not found. Please create config/doubao_rtc_config.json.",
            "rtc": default_config,
        }
    try:
        data = json.loads(RTC_CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return {
            "ok": False,
            "configured": False,
            "voice_chat_configured": False,
            "message": "RTC config file is invalid: %r" % (exc,),
            "rtc": default_config,
        }

    rtc = merge_dict(default_config, data)
    configured = bool(
        rtc.get("sdk_url")
        and rtc.get("app_id")
        and rtc.get("room_id")
        and rtc.get("user_id")
        and rtc.get("token")
    )
    ve = rtc.get("volcengine", {})
    vc = rtc.get("voice_chat", {})
    voice_chat_configured = bool(
        vc.get("enabled")
        and ve.get("access_key_id")
        and ve.get("secret_access_key")
        and rtc.get("app_id")
        and rtc.get("room_id")
        and rtc.get("user_id")
        and vc.get("agent_user_id")
        and vc.get("start_body")
    )
    return {
        "ok": True,
        "configured": configured,
        "voice_chat_configured": voice_chat_configured,
        "message": "loaded",
        "rtc": rtc,
    }


def merge_dict(base, override):
    result = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge_dict(result[key], value)
        else:
            result[key] = value
    return result


def public_rtc_config(config_response):
    data = json.loads(json.dumps(config_response, ensure_ascii=False))
    rtc = data.get("rtc", {})
    ve = rtc.get("volcengine", {})
    if ve.get("secret_access_key"):
        ve["secret_access_key"] = "已填写"
    if ve.get("access_key_id"):
        ak = str(ve["access_key_id"])
        ve["access_key_id"] = ak[:6] + "..." + ak[-4:] if len(ak) > 10 else "已填写"
    return data


def hmac_sha256(key, msg):
    if isinstance(key, str):
        key = key.encode("utf-8")
    if isinstance(msg, str):
        msg = msg.encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).digest()


def sha256_hex(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def volcengine_signed_post(config, action, body):
    ve = config.get("volcengine", {})
    access_key = str(ve.get("access_key_id", "")).strip()
    secret_key = str(ve.get("secret_access_key", "")).strip()
    region = str(ve.get("region", "cn-north-1")).strip() or "cn-north-1"
    service = str(ve.get("service", "rtc")).strip() or "rtc"
    endpoint = str(ve.get("endpoint", "https://rtc.volcengineapi.com")).strip().rstrip("/")
    version = str(ve.get("api_version", "2024-12-01")).strip() or "2024-12-01"
    if not access_key or not secret_key:
        raise RuntimeError("volcengine.access_key_id / secret_access_key 未配置")

    parsed = urlparse(endpoint)
    host = parsed.netloc
    canonical_uri = parsed.path or "/"
    query = {"Action": action, "Version": version}
    canonical_query = urlencode(sorted(query.items()))
    request_url = endpoint + "?" + canonical_query
    payload = compact_json_bytes(body)
    payload_hash = sha256_hex(payload)

    now = dt.datetime.utcnow()
    x_date = now.strftime("%Y%m%dT%H%M%SZ")
    short_date = now.strftime("%Y%m%d")
    content_type = "application/json; charset=utf-8"

    signed_headers = "content-type;host;x-content-sha256;x-date"
    canonical_headers = (
        "content-type:%s\n"
        "host:%s\n"
        "x-content-sha256:%s\n"
        "x-date:%s\n"
    ) % (content_type, host, payload_hash, x_date)
    canonical_request = "\n".join([
        "POST",
        canonical_uri,
        canonical_query,
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    credential_scope = "/".join([short_date, region, service, "request"])
    string_to_sign = "\n".join([
        "HMAC-SHA256",
        x_date,
        credential_scope,
        sha256_hex(canonical_request),
    ])
    k_date = hmac_sha256(secret_key, short_date)
    k_region = hmac_sha256(k_date, region)
    k_service = hmac_sha256(k_region, service)
    k_signing = hmac_sha256(k_service, "request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    authorization = (
        "HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s"
        % (access_key, credential_scope, signed_headers, signature)
    )

    headers = {
        "Content-Type": content_type,
        "Host": host,
        "X-Date": x_date,
        "X-Content-Sha256": payload_hash,
        "Authorization": authorization,
    }
    req = Request(request_url, data=payload, headers=headers, method="POST")
    with urlopen(req, timeout=20) as resp:
        raw = resp.read()
        text = raw.decode("utf-8", errors="replace")
        try:
            data = json.loads(text) if text else {}
        except Exception:
            data = {"raw": text}
        return {"status": resp.status, "data": data, "raw": text}


def build_start_voice_chat_body(config):
    body = json.loads(json.dumps(config.get("voice_chat", {}).get("start_body", {}) or {}, ensure_ascii=False))
    task_id = str(config.get("voice_chat", {}).get("task_id") or "").strip()
    if not task_id:
        task_id = "puppypi_%s" % uuid.uuid4().hex[:16]
    agent_user_id = str(config.get("voice_chat", {}).get("agent_user_id") or "ai_puppypi").strip()
    target_user_id = str(config.get("user_id") or "userid_puppypi").strip()

    body["AppId"] = config.get("app_id")
    body["RoomId"] = config.get("room_id")
    body["TaskId"] = task_id
    agent = body.setdefault("AgentConfig", {})
    agent.setdefault("TargetUserId", [target_user_id])
    agent.setdefault("UserId", agent_user_id)
    welcome = config.get("voice_chat", {}).get("welcome_message")
    if welcome and "WelcomeMessage" not in agent:
        agent["WelcomeMessage"] = welcome
    body.setdefault("Config", {})
    return task_id, body


def build_stop_voice_chat_body(config, task_id=None):
    return {
        "AppId": config.get("app_id"),
        "RoomId": config.get("room_id"),
        "TaskId": task_id or config.get("voice_chat", {}).get("task_id") or STATE.get("voice_chat_task_id"),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "PuppyPiRealtimeVLM/0.4"

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/health":
            self.write_json({"ok": True, "state": STATE, "ts_ms": now_ms()})
            return
        if path == "/api/state":
            self.write_json({"ok": True, "state": STATE, "ts_ms": now_ms()})
            return
        if path == "/api/rtc/config":
            config = load_rtc_config()
            self.write_json(public_rtc_config(config), status=200 if config.get("ok") else 500)
            return
        if path == "/api/voice_chat/state":
            config = load_rtc_config()
            self.write_json({
                "ok": True,
                "voice_chat_configured": config.get("voice_chat_configured", False),
                "voice_chat_active": STATE.get("voice_chat_active"),
                "voice_chat_task_id": STATE.get("voice_chat_task_id"),
                "voice_chat_last_request": STATE.get("voice_chat_last_request"),
                "voice_chat_last_result": STATE.get("voice_chat_last_result"),
                "voice_chat_last_error": STATE.get("voice_chat_last_error"),
                "ts_ms": now_ms(),
            })
            return
        if path == "/api/voice_text/state":
            self.write_json({
                "ok": True,
                "last_event": STATE.get("voice_text_last_event"),
                "events": STATE.get("voice_text_events", [])[-50:],
                "last_enqueued": STATE.get("voice_text_last_enqueued"),
                "queue_len": len(STATE.get("motion_queue", [])),
                "ts_ms": now_ms(),
            })
            return
        if path == "/api/motion/state":
            self.write_json({
                "ok": True,
                "queue": STATE.get("motion_queue", []),
                "last_command": STATE.get("motion_last_command"),
                "history": STATE.get("motion_history", [])[-20:],
                "ts_ms": now_ms(),
            })
            return
        if path == "/api/motion/next":
            self.handle_motion_next()
            return
        if path == "/api/latest_frame":
            latest = STATE.get("latest_frame")
            if not latest:
                self.send_error(404, "no frame yet")
                return
            self.write_file(Path(latest))
            return
        if path == "/":
            path = "/index.html"
        target = (WEB_DIR / path.lstrip("/")).resolve()
        if not str(target).startswith(str(WEB_DIR.resolve())) or not target.exists() or not target.is_file():
            self.send_error(404, "not found")
            return
        self.write_file(target)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/frame":
            self.handle_frame()
            return
        if path == "/api/audio":
            self.handle_audio()
            return
        if path == "/api/mock_action":
            self.handle_mock_action()
            return
        if path == "/api/motion/parse":
            self.handle_motion_parse()
            return
        if path == "/api/motion/clear":
            self.handle_motion_clear()
            return
        if path == "/api/dialog/start":
            self.handle_dialog_start()
            return
        if path == "/api/dialog/stop":
            self.handle_dialog_stop()
            return
        if path == "/api/dialog/text":
            self.handle_dialog_text()
            return
        if path == "/api/voice_chat/start":
            self.handle_voice_chat_start()
            return
        if path == "/api/voice_chat/stop":
            self.handle_voice_chat_stop()
            return
        if path in ("/api/voice_text/callback", "/api/voice_chat/text_callback", "/api/voice_chat/callback"):
            self.handle_voice_text_callback()
            return
        self.send_error(404, "not found")

    def handle_voice_chat_start(self):
        config_response = load_rtc_config()
        if not config_response.get("ok"):
            self.write_json({"ok": False, "error": config_response.get("message")}, status=500)
            return
        config = config_response.get("rtc", {})
        if not config.get("voice_chat", {}).get("enabled"):
            self.write_json({"ok": False, "error": "voice_chat.enabled=false，请先在配置文件启用"}, status=400)
            return
        try:
            task_id, body = build_start_voice_chat_body(config)
            STATE["voice_chat_last_request"] = body
            STATE["voice_chat_last_error"] = None
            result = volcengine_signed_post(config, "StartVoiceChat", body)
            STATE["voice_chat_active"] = True
            STATE["voice_chat_task_id"] = task_id
            STATE["voice_chat_last_result"] = result
            print("[VOICE_CHAT_START] task=%s request=%s result=%s" % (
                task_id,
                json.dumps(body, ensure_ascii=False),
                json.dumps(result, ensure_ascii=False),
            ))
            self.write_json({"ok": True, "task_id": task_id, "result": result, "request_body": body})
        except Exception as exc:
            STATE["voice_chat_last_error"] = repr(exc)
            print("[VOICE_CHAT_START_ERROR]", repr(exc))
            self.write_json({"ok": False, "error": repr(exc)}, status=500)

    def handle_voice_chat_stop(self):
        payload = self.read_json()
        config_response = load_rtc_config()
        if not config_response.get("ok"):
            self.write_json({"ok": False, "error": config_response.get("message")}, status=500)
            return
        config = config_response.get("rtc", {})
        task_id = payload.get("task_id") or STATE.get("voice_chat_task_id") or config.get("voice_chat", {}).get("task_id")
        if not task_id:
            self.write_json({"ok": False, "error": "没有可停止的 TaskId"}, status=400)
            return
        try:
            body = build_stop_voice_chat_body(config, task_id=task_id)
            STATE["voice_chat_last_error"] = None
            result = volcengine_signed_post(config, "StopVoiceChat", body)
            STATE["voice_chat_active"] = False
            STATE["voice_chat_last_result"] = result
            print("[VOICE_CHAT_STOP] task=%s result=%s" % (task_id, json.dumps(result, ensure_ascii=False)))
            self.write_json({"ok": True, "task_id": task_id, "result": result})
        except Exception as exc:
            STATE["voice_chat_last_error"] = repr(exc)
            print("[VOICE_CHAT_STOP_ERROR]", repr(exc))
            self.write_json({"ok": False, "error": repr(exc)}, status=500)

    def handle_voice_text_callback(self):
        payload = self.read_json()
        source = str(payload.get("source", "http_callback") or "http_callback")
        event, command = handle_voice_text_payload(payload, source=source)
        self.write_json({
            "ok": True,
            "text": event.get("text", ""),
            "text_path": event.get("text_path", ""),
            "is_user": event.get("is_user", False),
            "speaker_reason": event.get("speaker_reason"),
            "actions": event.get("actions", []),
            "enqueued": event.get("enqueued", False),
            "duplicate": event.get("duplicate", False),
            "command": command,
            "queue_len": len(STATE.get("motion_queue", [])),
            "candidate_count": event.get("candidate_count", 0),
            "event": event,
            "ts_ms": now_ms(),
        })

    def handle_mock_action(self):
        payload = self.read_json()
        print("[MOCK_ACTION]", json.dumps(payload, ensure_ascii=False))
        self.write_json({"ok": True, "received": payload, "ts_ms": now_ms()})

    def handle_motion_parse(self):
        payload = self.read_json()
        text = str(payload.get("text", "")).strip()
        source = str(payload.get("source", "api")).strip() or "api"
        enqueue = bool(payload.get("enqueue", True))
        if not text:
            self.send_error(400, "empty text")
            return
        actions = parse_motion_actions(text)
        if enqueue and actions:
            command = enqueue_motion_actions(text, actions, source=source)
        else:
            command = {
                "command_id": None,
                "text": text,
                "source": source,
                "actions": actions,
                "reply": motion_reply(actions),
                "queued_ms": now_ms(),
            }
        print("[MOTION_PARSE] text=%s actions=%s enqueue=%s" % (
            text,
            json.dumps(actions, ensure_ascii=False),
            enqueue,
        ))
        self.write_json({
            "ok": True,
            "text": text,
            "actions": actions,
            "reply": command["reply"],
            "command": command,
            "queue_len": len(STATE.get("motion_queue", [])),
            "ts_ms": now_ms(),
        })

    def handle_motion_clear(self):
        payload = self.read_json()
        cleared = len(STATE.get("motion_queue", []))
        STATE["motion_queue"] = []
        STATE["motion_last_command"] = {
            "command_id": None,
            "text": str(payload.get("reason", "clear")),
            "source": "clear",
            "actions": [],
            "reply": "已清空动作队列。",
            "queued_ms": now_ms(),
        }
        print("[MOTION_CLEAR] cleared=%d payload=%s" % (cleared, json.dumps(payload, ensure_ascii=False)))
        self.write_json({"ok": True, "cleared": cleared, "queue_len": 0, "ts_ms": now_ms()})

    def handle_motion_next(self):
        queue = STATE.get("motion_queue", [])
        if queue:
            action = queue.pop(0)
            action["dequeued_ms"] = now_ms()
            self.write_json({
                "ok": True,
                "has_action": True,
                "action": action,
                "queue_len": len(queue),
                "ts_ms": now_ms(),
            })
            return
        self.write_json({
            "ok": True,
            "has_action": False,
            "action": {
                "action": "idle",
                "duration_sec": 0.0,
                "x": 0.0,
                "yaw": 0.0,
            },
            "queue_len": 0,
            "ts_ms": now_ms(),
        })

    def handle_dialog_start(self):
        payload = self.read_json()
        STATE["dialog_active"] = True
        msg = {
            "role": "system",
            "text": "对话已开始。浏览器 RTC 和 AI 入房流程由前端依次触发。",
            "ts_ms": now_ms(),
            "payload": payload,
        }
        STATE["dialog_messages"].append(msg)
        print("[DIALOG_START]", json.dumps(payload, ensure_ascii=False))
        self.write_json({"ok": True, "active": True, "message": msg, "ts_ms": now_ms()})

    def handle_dialog_stop(self):
        payload = self.read_json()
        STATE["dialog_active"] = False
        msg = {"role": "system", "text": "对话已停止。", "ts_ms": now_ms(), "payload": payload}
        STATE["dialog_messages"].append(msg)
        print("[DIALOG_STOP]", json.dumps(payload, ensure_ascii=False))
        self.write_json({"ok": True, "active": False, "message": msg, "ts_ms": now_ms()})

    def handle_dialog_text(self):
        payload = self.read_json()
        text = str(payload.get("text", "")).strip()
        if not text:
            self.send_error(400, "empty text")
            return
        user_msg = {"role": "user", "text": text, "ts_ms": now_ms()}
        STATE["dialog_messages"].append(user_msg)
        actions = parse_motion_actions(text)
        command = None
        if actions:
            command = enqueue_motion_actions(text, actions, source="dialog_text")
            reply = command["reply"]
        else:
            reply = self.build_placeholder_reply(text)
        assistant_msg = {"role": "assistant", "text": reply, "ts_ms": now_ms(), "motion_command": command}
        STATE["dialog_messages"].append(assistant_msg)
        print("[DIALOG_TEXT] user=%s reply=%s actions=%d" % (text, reply, len(actions)))
        self.write_json({
            "ok": True,
            "user": user_msg,
            "assistant": assistant_msg,
            "motion_actions": actions,
            "queue_len": len(STATE.get("motion_queue", [])),
            "active": STATE["dialog_active"],
        })

    def build_placeholder_reply(self, text):
        if "前" in text or "走" in text:
            return "收到。文本框当前是本地 HTTP 调试通道，我理解你想让机器狗前进；豆包实时对话请直接对麦克风说。"
        if "左" in text or "右" in text or "转" in text:
            return "收到。文本框当前是本地 HTTP 调试通道，我理解你想让机器狗转向；豆包实时对话请直接对麦克风说。"
        if "看" in text or "看到" in text or "画面" in text:
            return "我这边已经接入了摄像头预览入口。文本框目前不发送给 RTC 智能体，实时视觉语音请直接在房间里说话。"
        return "收到。文本框当前是本地 HTTP 调试回复，不是豆包实时智能体返回；请直接对麦克风说话测试实时对话。"

    def handle_frame(self):
        try:
            payload = self.read_json()
            data_url = str(payload.get("data_url", ""))
            if "," not in data_url:
                self.send_error(400, "missing data_url")
                return
            header, encoded = data_url.split(",", 1)
            if "image/jpeg" not in header and "image/png" not in header:
                self.send_error(400, "unsupported image data_url")
                return
            suffix = ".png" if "image/png" in header else ".jpg"
            raw = base64.b64decode(encoded)
            STATE["frame_count"] += 1
            filename = "pc_frame_%06d%s" % (STATE["frame_count"], suffix)
            path = FRAME_DIR / filename
            path.write_bytes(raw)
            STATE["latest_frame"] = str(path)
            (CAPTURE_DIR / ("latest_frame" + suffix)).write_bytes(raw)
            print("[FRAME] saved=%s size=%d" % (path, len(raw)))
            self.write_json({"ok": True, "saved_path": str(path), "size": len(raw), "count": STATE["frame_count"]})
        except Exception as exc:
            self.write_json({"ok": False, "error": repr(exc)}, status=500)

    def handle_audio(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                self.send_error(400, "empty audio")
                return
            raw = self.rfile.read(length)
            STATE["audio_count"] += 1
            filename = "pc_audio_%06d.webm" % STATE["audio_count"]
            path = AUDIO_DIR / filename
            path.write_bytes(raw)
            STATE["latest_audio"] = str(path)
            print("[AUDIO] saved=%s size=%d" % (path, len(raw)))
            self.write_json({"ok": True, "saved_path": str(path), "size": len(raw), "count": STATE["audio_count"]})
        except Exception as exc:
            self.write_json({"ok": False, "error": repr(exc)}, status=500)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def write_json(self, data, status=200):
        body = json_bytes(data)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def write_file(self, path: Path):
        body = path.read_bytes()
        content_type = MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        if getattr(self.server, "debug", False):
            super().log_message(fmt, *args)


def build_parser():
    parser = argparse.ArgumentParser(description="PC local AV/dialog validation server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--debug", type=int, default=0, choices=[0, 1])
    return parser


def main():
    args = build_parser().parse_args()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    FRAME_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.debug = bool(args.debug)
    print("[PC_AV] listening on http://%s:%d/" % (args.host, args.port))
    print("[PC_AV] captures=%s" % CAPTURE_DIR)
    print("[PC_AV] rtc_config=%s" % RTC_CONFIG_PATH)
    print("[PC_AV] health=http://%s:%d/api/health" % (args.host, args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[PC_AV] stopped")


if __name__ == "__main__":
    main()
