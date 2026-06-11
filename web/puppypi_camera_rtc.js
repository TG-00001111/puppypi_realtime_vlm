(function () {
  const $ = (id) => document.getElementById(id);

  const els = {
    statusPill: $("statusPill"),
    imageUrl: $("imageUrl"),
    canvas: $("puppyCanvas"),
    canvasEmpty: $("canvasEmpty"),
    frameCount: $("frameCount"),
    rtcState: $("rtcState"),
    log: $("log"),
    startPuppyVideoBtn: $("startPuppyVideoBtn"),
    stopPuppyVideoBtn: $("stopPuppyVideoBtn"),
    snapshotBtn: $("snapshotBtn"),
    loadSdkBtn: $("loadSdkBtn"),
    joinRtcBtn: $("joinRtcBtn"),
    startDialogBtn: $("startDialogBtn"),
    stopDialogBtn: $("stopDialogBtn"),
    leaveRtcBtn: $("leaveRtcBtn"),
    micSelect: $("micSelect"),
    refreshMicsBtn: $("refreshMicsBtn"),
    switchMicBtn: $("switchMicBtn"),
    micStatus: $("micStatus"),
    chatMessages: $("chatMessages"),
    clearChatBtn: $("clearChatBtn"),
    clearLogBtn: $("clearLogBtn"),
  };

  const state = {
    config: null,
    rtcSdk: null,
    rtcEngine: null,
    rtcJoined: false,
    puppyTimer: null,
    puppyFps: 2,
    frameCount: 0,
    lastFrameAt: 0,
    canvasStream: null,
    canvasVideoTrack: null,
    micPermissionStream: null,
    selectedMicId: "",
    voiceChatTaskId: null,
    chatLast: null,
  };

  const ctx = els.canvas.getContext("2d");

  function nowTime() {
    return new Date().toLocaleTimeString("zh-CN", { hour12: false });
  }

  function log(message) {
    els.log.textContent = `[${nowTime()}] ${message}\n${els.log.textContent}`;
  }

  function clearChatMessages() {
    if (!els.chatMessages) return;
    els.chatMessages.innerHTML = '<div class="chat-empty">开始对话后，你说的话和 AI 的回复会出现在这里。</div>';
    state.chatLast = null;
  }

  function ensureChatReady() {
    if (!els.chatMessages) return false;
    const empty = els.chatMessages.querySelector(".chat-empty");
    if (empty) empty.remove();
    return true;
  }

  function getChatRole(event) {
    if (!event || !event.text) return "";
    if (event.is_user === true || event.speaker_reason === "target_user_id") return "user";
    if (event.speaker_reason === "agent_user_id") return "assistant";
    return "";
  }

  function isStreamingUpdate(previous, next) {
    if (!previous || !next) return false;
    if (previous === next) return true;
    return next.startsWith(previous) || previous.startsWith(next);
  }

  function renderChatEvent(rawEvent) {
    const event = rawEvent && (rawEvent.event || rawEvent.last_event || rawEvent);
    const text = String((event && event.text) || "").trim();
    const role = getChatRole(event);
    if (!text || !role || !ensureChatReady()) return;

    const now = Date.now();
    const last = state.chatLast;
    const canUpdateLast = last
      && last.role === role
      && now - last.updatedAt < 9000
      && isStreamingUpdate(last.text, text);

    if (canUpdateLast) {
      if (text !== last.text) {
        last.text = text;
        last.updatedAt = now;
        last.textEl.textContent = text;
      }
      els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
      return;
    }

    const row = document.createElement("div");
    row.className = `chat-row ${role}`;

    const bubble = document.createElement("div");
    bubble.className = "chat-bubble";

    const roleLabel = document.createElement("div");
    roleLabel.className = "chat-role";
    roleLabel.textContent = role === "user" ? "我" : "PuppyPi";

    const textEl = document.createElement("div");
    textEl.className = "chat-text";
    textEl.textContent = text;

    bubble.append(roleLabel, textEl);
    row.appendChild(bubble);
    els.chatMessages.appendChild(row);
    els.chatMessages.scrollTop = els.chatMessages.scrollHeight;

    state.chatLast = { role, text, textEl, updatedAt: now };
  }

  function appendChatNotice(text) {
    if (!text || !ensureChatReady()) return;
    const row = document.createElement("div");
    row.className = "chat-row assistant";
    const bubble = document.createElement("div");
    bubble.className = "chat-bubble";
    const textEl = document.createElement("div");
    textEl.className = "chat-text";
    textEl.textContent = text;
    bubble.appendChild(textEl);
    row.appendChild(bubble);
    els.chatMessages.appendChild(row);
    els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
    state.chatLast = null;
  }

  function setStatus(text) {
    els.statusPill.textContent = text;
  }

  function setBusy(button, busy) {
    button.disabled = Boolean(busy);
  }

  async function fetchJson(url, options) {
    const response = await fetch(url, options);
    const text = await response.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch (_err) {
      data = text;
    }
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}: ${typeof data === "string" ? data : JSON.stringify(data)}`);
    }
    return data;
  }

  function jsonSafe(value, depth = 0) {
    if (value === null || value === undefined) return value;
    if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") return value;
    if (depth > 4) return String(value);
    try {
      if (typeof ArrayBuffer !== "undefined" && value instanceof ArrayBuffer) {
        return new TextDecoder("utf-8").decode(new Uint8Array(value));
      }
      if (ArrayBuffer.isView && ArrayBuffer.isView(value)) {
        return new TextDecoder("utf-8").decode(value);
      }
    } catch (_err) {
      return String(value);
    }
    if (Array.isArray(value)) {
      return value.slice(0, 20).map((item) => jsonSafe(item, depth + 1));
    }
    if (typeof value === "object") {
      const out = {};
      for (const key of Object.keys(value).slice(0, 80)) {
        try {
          out[key] = jsonSafe(value[key], depth + 1);
        } catch (err) {
          out[key] = `[unserializable: ${err.message || err}]`;
        }
      }
      return out;
    }
    return String(value);
  }

  function shortLogValue(value, maxLen = 900) {
    let text = "";
    try {
      text = typeof value === "string" ? value : JSON.stringify(value);
    } catch (_err) {
      text = String(value);
    }
    if (text.length > maxLen) {
      return `${text.slice(0, maxLen)}...`;
    }
    return text;
  }

  async function forwardRtcTextEvent(source, args) {
    try {
      const result = await fetchJson("/api/voice_text/callback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source, args: jsonSafe(args) }),
      });
      renderChatEvent(result);
      const event = result && (result.event || result.last_event || result);
      if (event && event.text) {
        const who = event.is_user ? "user" : "non-user";
        const queued = event.enqueued ? ` queued=${event.actions.length}` : "";
        log(`[VOICE_TEXT] ${source} ${who}: ${event.text}${queued}`);
      }
    } catch (err) {
      log(`[VOICE_TEXT] forward failed ${source}: ${err.message || err}`);
    }
  }

  function bytesToText(value) {
    if (value instanceof ArrayBuffer) {
      return new TextDecoder("utf-8").decode(new Uint8Array(value));
    }
    if (ArrayBuffer.isView(value)) {
      return new TextDecoder("utf-8").decode(new Uint8Array(value.buffer, value.byteOffset, value.byteLength));
    }
    if (Array.isArray(value) && value.every((item) => typeof item === "number")) {
      return new TextDecoder("utf-8").decode(new Uint8Array(value));
    }
    return "";
  }

  function parseMaybeJson(text) {
    const trimmed = String(text || "").trim();
    if (!trimmed) return null;
    try {
      return JSON.parse(trimmed);
    } catch (_err) {
      return null;
    }
  }

  function decodeRtcBinaryPayload(value) {
    let raw = "";
    try {
      raw = bytesToText(value);
    } catch (_err) {
      return null;
    }
    if (!raw) return null;
    const directJson = parseMaybeJson(raw);
    if (directJson) {
      return { encoding: "json", text: raw, json: directJson };
    }

    const view = value instanceof ArrayBuffer
      ? new Uint8Array(value)
      : ArrayBuffer.isView(value)
        ? new Uint8Array(value.buffer, value.byteOffset, value.byteLength)
        : Array.isArray(value)
          ? new Uint8Array(value)
          : null;
    if (!view || view.byteLength < 8) {
      return { encoding: "text", text: raw };
    }

    const type = String.fromCharCode(view[0], view[1], view[2], view[3]).replace(/\0/g, "");
    const beLength = ((view[4] << 24) | (view[5] << 16) | (view[6] << 8) | view[7]) >>> 0;
    const leLength = ((view[7] << 24) | (view[6] << 16) | (view[5] << 8) | view[4]) >>> 0;
    const remaining = view.byteLength - 8;
    const length = beLength <= remaining ? beLength : leLength <= remaining ? leLength : remaining;
    const tlvText = new TextDecoder("utf-8").decode(view.subarray(8, 8 + length));
    return {
      encoding: "tlv",
      type,
      length,
      text: tlvText,
      json: parseMaybeJson(tlvText),
    };
  }

  function collectBinaryPayloads(value, out = []) {
    if (!value) return out;
    if (value instanceof ArrayBuffer || ArrayBuffer.isView(value)) {
      const decoded = decodeRtcBinaryPayload(value);
      if (decoded) out.push(decoded);
      return out;
    }
    if (Array.isArray(value)) {
      if (value.every((item) => typeof item === "number")) {
        const decoded = decodeRtcBinaryPayload(value);
        if (decoded) out.push(decoded);
        return out;
      }
      for (const item of value) {
        collectBinaryPayloads(item, out);
      }
      return out;
    }
    if (typeof value === "object") {
      for (const item of Object.values(value)) {
        collectBinaryPayloads(item, out);
      }
    }
    return out;
  }

  async function forwardRtcBinaryEvent(source, args) {
    const payloads = collectBinaryPayloads(args);
    if (!payloads.length) {
      await forwardRtcTextEvent(source, args);
      return;
    }
    for (const payload of payloads) {
      const body = payload.json || { text: payload.text || "", raw: payload.text || "" };
      await forwardRtcTextEvent(source, [{ ...body, __binary: { source, encoding: payload.encoding, type: payload.type || "" } }]);
      log(`[RTC_BINARY] ${source} encoding=${payload.encoding}${payload.type ? ` type=${payload.type}` : ""}`);
      if (payload.type === "conv" || payload.type === "err" || payload.type === "stat") {
        log(`[RTC_STATE_DETAIL] type=${payload.type || "-"} ${shortLogValue(payload.json || payload.text || "")}`);
      }
    }
  }

  function getNestedEnum(root, keys) {
    let current = root;
    for (const key of keys) {
      if (!current || typeof current !== "object") return undefined;
      current = current[key];
    }
    return current;
  }

  function getRtcEnum(name, fallback, paths) {
    const roots = [window.VERTC, window.ByteRTC, window.VolcEngineRTC, window.RTCSDK, state.rtcSdk];
    for (const root of roots) {
      for (const path of paths) {
        const value = getNestedEnum(root, [...path, name]);
        if (value !== undefined) return value;
      }
    }
    return fallback;
  }

  function mediaType(name, fallback) {
    return getRtcEnum(name, fallback, [["MediaType"], ["default", "MediaType"]]);
  }

  function streamIndex(name, fallback) {
    return getRtcEnum(name, fallback, [["StreamIndex"], ["default", "StreamIndex"]]);
  }

  function videoSourceType(name, fallback) {
    return getRtcEnum(name, fallback, [["VideoSourceType"], ["default", "VideoSourceType"]]);
  }

  function pickCreateEngine(sdk) {
    const candidates = [
      sdk && sdk.createEngine,
      sdk && sdk.default && sdk.default.createEngine,
      sdk && sdk.RTCVideo && sdk.RTCVideo.createRTCVideo,
      sdk && sdk.createRTCVideo,
      window.VERTC && window.VERTC.createEngine,
      window.ByteRTC && window.ByteRTC.createEngine,
      window.VolcEngineRTC && window.VolcEngineRTC.createEngine,
    ].filter(Boolean);
    if (!candidates.length) {
      throw new Error("没有找到 RTC SDK 创建引擎的方法");
    }
    return candidates[0];
  }

  function configIsReady(config) {
    return Boolean(config && config.rtc && config.rtc.app_id && config.rtc.room_id && config.rtc.user_id && config.rtc.token);
  }

  async function loadRtcConfig() {
    const config = await fetchJson("/api/rtc/config");
    state.config = config;
    els.rtcState.textContent = JSON.stringify(config, null, 2);
    if (!configIsReady(config)) {
      log("RTC 配置不完整：请检查 config/doubao_rtc_config.json");
      return false;
    }
    log(`RTC 配置已加载：room=${config.rtc.room_id}, user=${config.rtc.user_id}`);
    return true;
  }

  async function loadScript(src) {
    if (document.querySelector(`script[data-rtc-sdk="${src}"]`)) return;
    await new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = src;
      script.async = true;
      script.dataset.rtcSdk = src;
      script.onload = resolve;
      script.onerror = () => reject(new Error(`加载脚本失败：${src}`));
      document.head.appendChild(script);
    });
  }

  async function loadRtcSdk() {
    setBusy(els.loadSdkBtn, true);
    try {
      if (!state.config) await loadRtcConfig();
      const sdkUrl = state.config?.rtc?.sdk_url || "/vendor/vertc/index.min.js";
      await loadScript(sdkUrl);
      state.rtcSdk = window.VERTC || window.ByteRTC || window.VolcEngineRTC || window.RTCSDK || window.VERTCWeb;
      log(`RTC SDK 加载成功：${sdkUrl}`);
      setStatus("SDK 已加载");
    } finally {
      setBusy(els.loadSdkBtn, false);
    }
  }

  async function ensureMicPermission() {
    if (state.micPermissionStream && state.micPermissionStream.getAudioTracks().some((track) => track.readyState === "live")) {
      return state.micPermissionStream;
    }
    state.micPermissionStream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
    log("浏览器麦克风权限已获取，可显示完整设备名称");
    return state.micPermissionStream;
  }

  async function refreshMicrophones() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) {
      throw new Error("当前浏览器不支持 enumerateDevices");
    }
    try {
      await ensureMicPermission();
    } catch (err) {
      log(`获取麦克风权限失败：${err.message || err}`);
    }

    const previous = els.micSelect.value || state.selectedMicId || "";
    const devices = await navigator.mediaDevices.enumerateDevices();
    const mics = devices.filter((device) => device.kind === "audioinput");
    els.micSelect.innerHTML = "";

    for (const [index, mic] of mics.entries()) {
      const option = document.createElement("option");
      option.value = mic.deviceId;
      option.textContent = mic.label || `麦克风 ${index + 1}`;
      els.micSelect.appendChild(option);
    }

    if (!mics.length) {
      const option = document.createElement("option");
      option.value = "";
      option.textContent = "未发现麦克风";
      els.micSelect.appendChild(option);
      els.micStatus.textContent = "未发现可用麦克风设备";
      log("未发现可用麦克风设备");
      return;
    }

    const nextValue = mics.some((mic) => mic.deviceId === previous) ? previous : mics[0].deviceId;
    els.micSelect.value = nextValue;
    state.selectedMicId = nextValue;
    const current = mics.find((mic) => mic.deviceId === nextValue);
    els.micStatus.textContent = `当前选择：${current?.label || "默认麦克风"}`;
    log(`麦克风设备已刷新：${mics.length} 个，当前=${current?.label || nextValue}`);
  }

  async function setRtcMicrophoneDevice() {
    const engine = state.rtcEngine;
    const deviceId = els.micSelect.value || state.selectedMicId || "";
    state.selectedMicId = deviceId;
    if (!deviceId) {
      log("未选择麦克风，RTC 将使用默认输入设备");
      return;
    }
    if (engine && typeof engine.setAudioCaptureDevice === "function") {
      await engine.setAudioCaptureDevice(deviceId);
      const label = els.micSelect.selectedOptions[0]?.textContent || deviceId;
      els.micStatus.textContent = `RTC 上行麦克风：${label}`;
      log(`RTC SDK setAudioCaptureDevice 调用成功：${label}`);
      return;
    }
    log("RTC SDK 未暴露 setAudioCaptureDevice，无法显式切换麦克风");
  }

  async function loadImageOnce() {
    const baseUrl = els.imageUrl.value.trim();
    if (!baseUrl) throw new Error("图片源 URL 不能为空");
    const img = new Image();
    img.crossOrigin = "anonymous";
    const url = `${baseUrl}${baseUrl.includes("?") ? "&" : "?"}_=${Date.now()}`;
    await new Promise((resolve, reject) => {
      img.onload = resolve;
      img.onerror = () => reject(new Error(`读取 PuppyPi 画面失败：${url}`));
      img.src = url;
    });
    if (els.canvas.width !== img.naturalWidth || els.canvas.height !== img.naturalHeight) {
      els.canvas.width = img.naturalWidth || 640;
      els.canvas.height = img.naturalHeight || 480;
    }
    ctx.drawImage(img, 0, 0, els.canvas.width, els.canvas.height);
    els.canvasEmpty.classList.add("hidden");
    state.frameCount += 1;
    state.lastFrameAt = Date.now();
    els.frameCount.textContent = String(state.frameCount);
  }

  async function refreshLoopTick() {
    try {
      await loadImageOnce();
    } catch (err) {
      log(err.message || String(err));
    }
  }

  function ensureCanvasStream() {
    if (!state.canvasStream) {
      state.canvasStream = els.canvas.captureStream(state.puppyFps);
      state.canvasVideoTrack = state.canvasStream.getVideoTracks()[0] || null;
      if (!state.canvasVideoTrack) {
        throw new Error("canvas.captureStream 未产生视频轨道");
      }
      log(`canvas 视频轨道已创建：${state.canvasVideoTrack.label || "canvas"} readyState=${state.canvasVideoTrack.readyState}`);
    }
    return state.canvasVideoTrack;
  }

  async function startPuppyVideo() {
    setBusy(els.startPuppyVideoBtn, true);
    try {
      await loadImageOnce();
      ensureCanvasStream();
      stopPuppyVideoTimerOnly();
      state.puppyTimer = window.setInterval(refreshLoopTick, Math.max(100, 1000 / state.puppyFps));
      log(`PuppyPi 画面刷新已启动：${state.puppyFps} FPS`);
      setStatus("PuppyPi 画面中");
    } finally {
      setBusy(els.startPuppyVideoBtn, false);
    }
  }

  function stopPuppyVideoTimerOnly() {
    if (state.puppyTimer) {
      window.clearInterval(state.puppyTimer);
      state.puppyTimer = null;
    }
  }

  function stopPuppyVideo() {
    stopPuppyVideoTimerOnly();
    log("PuppyPi 画面刷新已停止，canvas 轨道保留");
  }

  function installRtcEvents() {
    const engine = state.rtcEngine;
    if (!engine || engine.__puppyEventsInstalled) return;
    engine.__puppyEventsInstalled = true;

    const on = (name, handler) => {
      if (typeof engine.on === "function") {
        try {
          engine.on(name, handler);
        } catch (_err) {
          // Some SDK builds expose different event names; keep trying others.
        }
      }
    };

    const onRtcEvent = (name, handler) => {
      on(name, handler);
      const enumName = getNestedEnum(window.VERTC, ["events", name])
        || getNestedEnum(window.VERTC, ["default", "events", name])
        || getNestedEnum(state.rtcSdk, ["events", name])
        || getNestedEnum(state.rtcSdk, ["default", "events", name]);
      if (enumName && enumName !== name) {
        on(enumName, handler);
      }
    };

    on("onUserJoined", (event) => log(`RTC 用户加入：${JSON.stringify(event)}`));
    on("onUserLeave", (event) => log(`RTC 用户离开：${JSON.stringify(event)}`));
    on("onError", (event) => log(`RTC 错误：${JSON.stringify(event)}`));
    on("onLocalVideoFirstFrameCaptured", (event) => log(`本地视频首帧已采集：${JSON.stringify(event)}`));
    on("onFirstLocalVideoFrameCaptured", (event) => log(`本地视频首帧已采集：${JSON.stringify(event)}`));
    on("onRemoteAudioFirstFrame", (event) => log(`收到远端音频首帧：${JSON.stringify(event)}`));
    on("onAudioFirstFrameDecoded", (event) => log(`远端音频已解码：${JSON.stringify(event)}`));
    on("onAutoplayFailed", (event) => log(`自动播放失败，请点击页面任意位置后重试：${JSON.stringify(event)}`));
    on("onUserPublishStream", (...args) => {
      log(`RTC 用户发布流：${JSON.stringify(args)}`);
      subscribePublishedStream(args).catch((err) => log(`订阅远端流失败：${err.message || err}`));
    });
    on("onStreamAdd", (...args) => {
      log(`RTC 远端流加入：${JSON.stringify(args)}`);
      subscribePublishedStream(args).catch((err) => log(`订阅远端流失败：${err.message || err}`));
    });
    RTC_BINARY_EVENT_NAMES.forEach((eventName) => {
      onRtcEvent(eventName, (...args) => {
        forwardRtcBinaryEvent(eventName, args).catch((err) => {
          log(`[RTC_BINARY] forward failed ${eventName}: ${err.message || err}`);
        });
      });
    });
    RTC_TEXT_EVENT_NAMES.forEach((eventName) => {
      onRtcEvent(eventName, (...args) => {
        forwardRtcTextEvent(eventName, args);
      });
    });
  }

  const RTC_BINARY_EVENT_NAMES = [
    "onRoomBinaryMessageReceived",
    "onUserBinaryMessageReceived",
    "onBinaryMessageReceived",
    "onStreamBinaryMessageReceived",
  ];

  const RTC_TEXT_EVENT_NAMES = [
    "onMessageReceived",
    "onUserMessageReceived",
    "onRoomMessageReceived",
    "onStreamMessage",
    "onStreamMessageReceived",
    "onSEIMessageReceived",
    "onSubtitleMessageReceived",
    "onSubtitleStateChanged",
    "onVoiceChatMessage",
    "onVoiceChatSubtitle",
    "onConversationStateChanged",
    "onUserMessage",
  ];

  async function subscribePublishedStream(event) {
    const first = Array.isArray(event) ? event[0] : event;
    const userId = first?.userId || first?.userInfo?.userId || first?.stream?.userId;
    if (!userId) return;
    const audioOnly = mediaType("AUDIO", 1);
    try {
      await state.rtcEngine.subscribeStream(userId, audioOnly);
      log(`RTC SDK subscribeStream 调用成功 user=${userId}, mediaType=${audioOnly}`);
    } catch (err) {
      log(`RTC SDK subscribeStream 失败 user=${userId}: ${err.message || err}`);
    }
  }

  async function createRtcEngineIfNeeded() {
    if (state.rtcEngine) return state.rtcEngine;
    if (!state.rtcSdk) await loadRtcSdk();
    if (!state.config) await loadRtcConfig();
    const createEngine = pickCreateEngine(state.rtcSdk || window.VERTC || {});
    const appId = state.config.rtc.app_id;
    state.rtcEngine = createEngine(appId);
    installRtcEvents();
    log("RTC 引擎已创建");
    return state.rtcEngine;
  }

  async function callWithVariants(name, variants) {
    const engine = state.rtcEngine;
    if (!engine || typeof engine[name] !== "function") {
      throw new Error(`SDK 没有 ${name} 方法`);
    }
    let lastError = null;
    for (const args of variants) {
      try {
        const ret = engine[name](...args);
        if (ret && typeof ret.then === "function") await ret;
        log(`RTC SDK ${name} 调用成功 args=${args.map((arg) => arg && arg.kind ? `${arg.kind}:${arg.readyState}` : JSON.stringify(arg)).join(", ")}`);
        return true;
      } catch (err) {
        lastError = err;
        log(`RTC SDK ${name} 尝试失败：${err.message || err}`);
      }
    }
    throw lastError || new Error(`${name} 所有参数形式都失败`);
  }

  async function installExternalVideoTrack() {
    const engine = state.rtcEngine;
    const track = ensureCanvasStream();
    const mainIndex = streamIndex("STREAM_INDEX_MAIN", 0);
    const externalType = videoSourceType("VIDEO_SOURCE_TYPE_EXTERNAL", 0);

    log(`RTC 外部视频能力检查：setVideoSourceType=${typeof engine.setVideoSourceType}, setExternalVideoTrack=${typeof engine.setExternalVideoTrack}, setExternalVideoSource=${typeof engine.setExternalVideoSource}, setVideoSource=${typeof engine.setVideoSource}`);

    if (typeof engine.setVideoSourceType === "function") {
      await callWithVariants("setVideoSourceType", [
        [mainIndex, externalType],
        [externalType],
      ]);
    }

    if (typeof engine.setExternalVideoTrack === "function") {
      await callWithVariants("setExternalVideoTrack", [
        [track],
        [mainIndex, track],
        [track, mainIndex],
      ]);
      return;
    }

    if (typeof engine.setExternalVideoSource === "function") {
      await callWithVariants("setExternalVideoSource", [
        [track],
        [mainIndex, track],
        [track, mainIndex],
      ]);
      return;
    }

    if (typeof engine.setVideoSource === "function") {
      await callWithVariants("setVideoSource", [
        [track],
        [mainIndex, track],
        [track, mainIndex],
      ]);
      return;
    }

    throw new Error("当前 RTC SDK 未暴露外部视频轨道接口");
  }

  async function startRtcAudioCapture() {
    const engine = state.rtcEngine;
    await setRtcMicrophoneDevice();
    if (typeof engine.startAudioCapture === "function") {
      await engine.startAudioCapture();
      log("RTC SDK startAudioCapture 调用成功");
    }
  }

  async function restartRtcAudioUplink() {
    const engine = await createRtcEngineIfNeeded();
    await setRtcMicrophoneDevice();

    if (typeof engine.stopAudioCapture === "function") {
      try {
        await engine.stopAudioCapture();
        log("RTC SDK stopAudioCapture 调用成功");
      } catch (err) {
        log(`RTC SDK stopAudioCapture 失败，可忽略后继续：${err.message || err}`);
      }
    }

    if (typeof engine.startAudioCapture === "function") {
      await engine.startAudioCapture();
      log("RTC SDK startAudioCapture 重新启动成功");
    }

    if (state.rtcJoined) {
      if (typeof engine.unpublishStream === "function") {
        try {
          await engine.unpublishStream(mediaType("AUDIO_AND_VIDEO", 3));
          log("RTC SDK unpublishStream 调用成功，准备重新发布");
        } catch (err) {
          log(`RTC SDK unpublishStream 失败，可忽略后继续：${err.message || err}`);
        }
      }
      await publishLocalStream();
      log("麦克风切换后已重新发布本地音视频流");
    } else {
      log("麦克风已切换；当前尚未进房，加入房间时会使用该设备");
    }
  }

  async function publishLocalStream() {
    const engine = state.rtcEngine;
    if (typeof engine.publishStream !== "function") {
      throw new Error("RTC SDK 没有 publishStream 方法");
    }
    const avType = mediaType("AUDIO_AND_VIDEO", 3);
    await engine.publishStream(avType);
    log(`RTC SDK publishStream 调用成功 mediaType=${avType}`);
  }

  async function joinRtcRoom() {
    setBusy(els.joinRtcBtn, true);
    try {
      if (!state.config) await loadRtcConfig();
      const engine = await createRtcEngineIfNeeded();
      await startPuppyVideo();
      await installExternalVideoTrack();
      await startRtcAudioCapture();

      const rtc = state.config.rtc;
      if (typeof engine.joinRoom !== "function") {
        throw new Error("RTC SDK 没有 joinRoom 方法");
      }
      const joinOptions = {
        isAutoPublish: true,
        isAutoSubscribeAudio: true,
        isAutoSubscribeVideo: true,
      };
      await engine.joinRoom(rtc.token, rtc.room_id, { userId: rtc.user_id }, joinOptions);
      state.rtcJoined = true;
      log(`已加入 RTC 房间 room=${rtc.room_id}, user=${rtc.user_id}`);
      await publishLocalStream();
      setStatus("RTC 已进房");
    } finally {
      setBusy(els.joinRtcBtn, false);
    }
  }

  async function leaveRtcRoom() {
    setBusy(els.leaveRtcBtn, true);
    try {
      if (state.rtcEngine && state.rtcJoined && typeof state.rtcEngine.leaveRoom === "function") {
        await state.rtcEngine.leaveRoom();
      }
      state.rtcJoined = false;
      log("已离开 RTC 房间");
      setStatus("已离房");
    } finally {
      setBusy(els.leaveRtcBtn, false);
    }
  }

  async function startDialog() {
    setBusy(els.startDialogBtn, true);
    try {
      if (!state.rtcJoined) {
        await joinRtcRoom();
      }
      const data = await fetchJson("/api/voice_chat/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rtc_joined: state.rtcJoined }),
      });
      state.voiceChatTaskId = data.task_id || data.voice_chat_task_id || null;
      appendChatNotice("对话已开始，我会把你说的话和 AI 的回复显示在这里。");
      log(`AI 智能体入房请求已发送：task=${state.voiceChatTaskId || "-"}`);
      setStatus("对话中");
    } catch (err) {
      log(`开始对话失败：${err.message || err}`);
      throw err;
    } finally {
      setBusy(els.startDialogBtn, false);
    }
  }

  async function stopDialog() {
    setBusy(els.stopDialogBtn, true);
    try {
      const data = await fetchJson("/api/voice_chat/stop", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ task_id: state.voiceChatTaskId }),
      });
      log(`AI 智能体停止请求已发送：${JSON.stringify(data)}`);
      state.voiceChatTaskId = null;
      appendChatNotice("对话已停止。");
      setStatus("对话停止");
    } catch (err) {
      log(`停止对话失败：${err.message || err}`);
    } finally {
      setBusy(els.stopDialogBtn, false);
    }
  }

  function bindEvents() {
    els.startPuppyVideoBtn.addEventListener("click", () => startPuppyVideo().catch((err) => log(err.message || err)));
    els.stopPuppyVideoBtn.addEventListener("click", stopPuppyVideo);
    els.snapshotBtn.addEventListener("click", () => loadImageOnce().catch((err) => log(err.message || err)));
    els.loadSdkBtn.addEventListener("click", () => loadRtcSdk().catch((err) => log(`加载 RTC SDK 失败：${err.message || err}`)));
    els.joinRtcBtn.addEventListener("click", () => joinRtcRoom().catch((err) => log(`加入 RTC 失败：${err.message || err}`)));
    els.startDialogBtn.addEventListener("click", () => startDialog().catch(() => {}));
    els.stopDialogBtn.addEventListener("click", () => stopDialog());
    els.leaveRtcBtn.addEventListener("click", () => leaveRtcRoom().catch((err) => log(`离开房间失败：${err.message || err}`)));
    els.refreshMicsBtn.addEventListener("click", () => refreshMicrophones().catch((err) => log(`刷新麦克风失败：${err.message || err}`)));
    els.switchMicBtn.addEventListener("click", () => restartRtcAudioUplink().catch((err) => log(`切换麦克风失败：${err.message || err}`)));
    els.micSelect.addEventListener("change", () => {
      state.selectedMicId = els.micSelect.value;
      const label = els.micSelect.selectedOptions[0]?.textContent || state.selectedMicId || "默认麦克风";
      els.micStatus.textContent = `已选择：${label}。点击“切换麦克风并上行”后生效。`;
      log(`已选择麦克风：${label}`);
    });
    if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
      navigator.mediaDevices.addEventListener("devicechange", () => {
        refreshMicrophones().catch((err) => log(`设备变化后刷新麦克风失败：${err.message || err}`));
      });
    }
    els.clearLogBtn.addEventListener("click", () => {
      els.log.textContent = "";
    });
    if (els.clearChatBtn) {
      els.clearChatBtn.addEventListener("click", clearChatMessages);
    }
  }

  async function init() {
    bindEvents();
    try {
      await loadRtcConfig();
    } catch (err) {
      log(`读取 RTC 配置失败：${err.message || err}`);
    }
    refreshMicrophones().catch((err) => log(`初始化麦克风列表失败：${err.message || err}`));
    log("页面就绪。先启动 PuppyPi 摄像头上传和 PC 接收服务，再点击“启动 PuppyPi 画面”。");
  }

  init();
})();
