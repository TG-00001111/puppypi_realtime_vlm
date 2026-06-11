const $ = (id) => document.getElementById(id);

let stream = null;
let uploadTimer = null;
let recorder = null;
let frameCount = 0;
let audioCount = 0;
let rtcEngine = null;
let rtcJoined = false;
let dialogActive = false;
let rtcConfig = null;
let devicesReady = false;
let micAudioContext = null;
let micAnalyser = null;
let micSource = null;
let micMonitorTimer = null;
let micWasSpeaking = false;
let micLastVoiceLogMs = 0;
let voiceChatStateTimer = null;
let lastVoiceChatStateSummary = '';

const API_BASE = window.location.protocol.startsWith('http') ? '' : 'http://127.0.0.1:8787';

function api(path) {
  return `${API_BASE}${path}`;
}

function log(message) {
  const line = `[${new Date().toLocaleTimeString()}] ${message}`;
  $('log').textContent = `${line}\n${$('log').textContent}`;
}

function setMediaState(text) { $('mediaState').textContent = text; }
function setRtcState(text) { $('rtcState').textContent = text; }
function setDialogState(text) { $('dialogState').textContent = text; }

function addMessage(role, text) {
  const box = $('chatMessages');
  const item = document.createElement('div');
  item.className = `bubble ${role}`;
  item.textContent = text;
  box.appendChild(item);
  box.scrollTop = box.scrollHeight;
}

async function fetchJson(path, options = {}) {
  let resp;
  try {
    resp = await fetch(api(path), options);
  } catch (err) {
    throw new Error(`无法连接本地服务 ${api(path)}。请确认 start_pc_camera_validation.bat 还在运行，并用 http://127.0.0.1:8787/ 打开页面。原始错误：${err.message}`);
  }
  const text = await resp.text();
  let data = {};
  if (text) {
    try { data = JSON.parse(text); } catch (_) { data = { raw: text }; }
  }
  if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${JSON.stringify(data)}`);
  return data;
}

function maskToken(token) {
  if (!token) return '未填写';
  if (token.length <= 10) return '已填写';
  return `${token.slice(0, 6)}...${token.slice(-4)}`;
}

function updateRtcConfigSummary(data) {
  const box = $('rtcConfigSummary');
  if (!data || !data.ok) {
    box.innerHTML = '<b>配置读取失败</b><span>请检查 config/doubao_rtc_config.json。</span>';
    return;
  }
  const rtc = data.rtc || {};
  const configuredText = data.configured ? '已配置' : '未完整配置';
  const voiceText = data.voice_chat_configured ? '已配置' : ((rtc.voice_chat && rtc.voice_chat.enabled) ? '缺少 AK/SK 或参数' : '未启用');
  box.innerHTML = `
    <div><b>状态</b><span>${configuredText}</span></div>
    <div><b>AI 入房</b><span>${voiceText}</span></div>
    <div><b>SDK</b><span>${rtc.sdk_url || '-'}</span></div>
    <div><b>Room</b><span>${rtc.room_id || '-'}</span></div>
    <div><b>User</b><span>${rtc.user_id || '-'}</span></div>
    <div><b>Token</b><span>${maskToken(rtc.token)}</span></div>
  `;
}

async function loadRtcConfig() {
  const data = await fetchJson('/api/rtc/config');
  rtcConfig = data.rtc || null;
  updateRtcConfigSummary(data);
  if (data.configured) {
    log(`RTC 配置已加载：room=${rtcConfig.room_id}, user=${rtcConfig.user_id}`);
  } else {
    log(`RTC 配置未完整：请填写 config/doubao_rtc_config.json`);
  }
  return rtcConfig;
}

async function ensureRtcConfig() {
  if (!rtcConfig) await loadRtcConfig();
  if (!rtcConfig) throw new Error('RTC 配置不存在');
  return rtcConfig;
}

async function checkServer() {
  const data = await fetchJson('/api/health');
  log(`本地服务连接正常：frames=${data.state.frame_count}, audio=${data.state.audio_count}`);
}

async function startMedia() {
  await checkServer();
  if (!devicesReady) await populateDeviceSelectors();
  if (stream) stopMediaStream();
  const cameraId = $('cameraSelect') ? $('cameraSelect').value : '';
  const micId = $('micSelect') ? $('micSelect').value : '';
  stream = await navigator.mediaDevices.getUserMedia({
    video: cameraId
      ? { deviceId: { exact: cameraId }, width: { ideal: 1280 }, height: { ideal: 720 }, frameRate: { ideal: 30 } }
      : { width: { ideal: 1280 }, height: { ideal: 720 }, frameRate: { ideal: 30 } },
    audio: micId
      ? { deviceId: { exact: micId }, echoCancellation: true, noiseSuppression: true, autoGainControl: true }
      : { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  $('preview').srcObject = stream;
  await populateDeviceSelectors();
  logActiveMediaTracks();
  installAudioTrackDebug();
  startMicMonitor();
  if (rtcJoined && rtcEngine) {
    await refreshRtcCaptureAfterMediaChange();
  }
  $('captureOnceBtn').disabled = false;
  $('startUploadBtn').disabled = false;
  setMediaState('采集中');
  log('摄像头和麦克风已启动');
}

function stopMediaStream() {
  stopMicMonitor();
  if (!stream) return;
  stream.getTracks().forEach((track) => track.stop());
  stream = null;
}

async function populateDeviceSelectors() {
  if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return;
  const devices = await navigator.mediaDevices.enumerateDevices();
  fillDeviceSelect('cameraSelect', devices.filter((d) => d.kind === 'videoinput'), '摄像头');
  fillDeviceSelect('micSelect', devices.filter((d) => d.kind === 'audioinput'), '麦克风');
  devicesReady = true;
}

function fillDeviceSelect(id, devices, fallbackName) {
  const select = $(id);
  if (!select) return;
  const current = select.value;
  select.innerHTML = '';
  devices.forEach((device, index) => {
    const option = document.createElement('option');
    option.value = device.deviceId;
    option.textContent = device.label || `${fallbackName} ${index + 1}`;
    select.appendChild(option);
  });
  if (current && devices.some((device) => device.deviceId === current)) {
    select.value = current;
  }
}

function logActiveMediaTracks() {
  if (!stream) return;
  const video = stream.getVideoTracks()[0];
  const audio = stream.getAudioTracks()[0];
  log(`当前摄像头：${video ? (video.label || '未命名') : '无'}`);
  if (audio) {
    log(`当前麦克风：${audio.label || '未命名'} enabled=${audio.enabled} muted=${audio.muted} readyState=${audio.readyState}`);
  } else {
    log('当前麦克风：无');
  }
}

function installAudioTrackDebug() {
  if (!stream) return;
  const audio = stream.getAudioTracks()[0];
  if (!audio) return;
  audio.onmute = () => log('麦克风轨道事件：mute');
  audio.onunmute = () => log('麦克风轨道事件：unmute');
  audio.onended = () => log('麦克风轨道事件：ended');
}

function setMicMeter(rms, peak, stateText) {
  if (!$('micLevelBar')) return;
  const percent = Math.max(0, Math.min(100, rms * 520));
  $('micLevelBar').style.width = `${percent.toFixed(1)}%`;
  $('micRms').textContent = rms.toFixed(4);
  $('micPeak').textContent = peak.toFixed(4);
  $('micVoiceState').textContent = stateText;
  $('micLevelText').textContent = `${percent.toFixed(0)}%`;
}

function startMicMonitor() {
  stopMicMonitor();
  if (!stream) return;
  const audioTrack = stream.getAudioTracks()[0];
  if (!audioTrack) {
    setMicMeter(0, 0, '无音频轨道');
    return;
  }
  try {
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (!AudioContextClass) {
      setMicMeter(0, 0, '浏览器不支持');
      log('麦克风检测不可用：浏览器不支持 AudioContext');
      return;
    }
    micAudioContext = new AudioContextClass();
    micAnalyser = micAudioContext.createAnalyser();
    micAnalyser.fftSize = 1024;
    micSource = micAudioContext.createMediaStreamSource(new MediaStream([audioTrack]));
    micSource.connect(micAnalyser);
    const buffer = new Uint8Array(micAnalyser.fftSize);
    micMonitorTimer = setInterval(() => {
      micAnalyser.getByteTimeDomainData(buffer);
      let sum = 0;
      let peak = 0;
      for (let i = 0; i < buffer.length; i += 1) {
        const v = (buffer[i] - 128) / 128;
        sum += v * v;
        peak = Math.max(peak, Math.abs(v));
      }
      const rms = Math.sqrt(sum / buffer.length);
      const speaking = rms >= 0.012 || peak >= 0.08;
      setMicMeter(rms, peak, speaking ? '检测到声音' : '安静');
      const now = Date.now();
      if (speaking && (!micWasSpeaking || now - micLastVoiceLogMs > 1800)) {
        log(`麦克风本地检测到声音：rms=${rms.toFixed(4)} peak=${peak.toFixed(4)}`);
        micLastVoiceLogMs = now;
      }
      if (!speaking && micWasSpeaking) {
        log(`麦克风本地声音结束：rms=${rms.toFixed(4)} peak=${peak.toFixed(4)}`);
      }
      micWasSpeaking = speaking;
    }, 120);
    log('麦克风本地音量检测已启动');
  } catch (err) {
    setMicMeter(0, 0, '检测失败');
    log(`麦克风本地检测启动失败：${err.message}`);
  }
}

function stopMicMonitor() {
  if (micMonitorTimer) clearInterval(micMonitorTimer);
  micMonitorTimer = null;
  micWasSpeaking = false;
  micLastVoiceLogMs = 0;
  try { if (micSource) micSource.disconnect(); } catch (_) {}
  micSource = null;
  micAnalyser = null;
  if (micAudioContext && micAudioContext.state !== 'closed') {
    micAudioContext.close().catch(() => {});
  }
  micAudioContext = null;
  if ($('micLevelText')) {
    $('micLevelText').textContent = '未启动';
    $('micLevelBar').style.width = '0%';
    $('micRms').textContent = '-';
    $('micPeak').textContent = '-';
    $('micVoiceState').textContent = '-';
  }
}

function captureDataUrl() {
  const video = $('preview');
  const canvas = $('captureCanvas');
  const width = video.videoWidth || 1280;
  const height = video.videoHeight || 720;
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext('2d');
  ctx.drawImage(video, 0, 0, width, height);
  const quality = Math.max(0.2, Math.min(1, Number($('jpegQuality').value || 0.75)));
  return canvas.toDataURL('image/jpeg', quality);
}

async function uploadFrame(reason = 'loop') {
  const start = performance.now();
  const dataUrl = captureDataUrl();
  const data = await fetchJson('/api/frame', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ data_url: dataUrl, reason, browser_ts_ms: Date.now() }),
  });
  if (!data.ok) throw new Error(JSON.stringify(data));
  frameCount += 1;
  $('frameCount').textContent = String(frameCount);
  $('lastLatency').textContent = `${Math.round(performance.now() - start)}ms`;
  log(`上传视频帧 ${frameCount}: ${data.size} bytes`);
}

function startAudioRecording() {
  if (!stream) return;
  const audioTracks = stream.getAudioTracks();
  if (!audioTracks.length) {
    log('没有可用音频轨道');
    return;
  }
  const audioStream = new MediaStream(audioTracks);
  const options = MediaRecorder.isTypeSupported('audio/webm') ? { mimeType: 'audio/webm' } : undefined;
  recorder = new MediaRecorder(audioStream, options);
  recorder.ondataavailable = async (event) => {
    if (!event.data || event.data.size <= 0) return;
    try {
      const data = await fetchJson('/api/audio', {
        method: 'POST',
        headers: { 'Content-Type': event.data.type || 'audio/webm' },
        body: event.data,
      });
      audioCount += 1;
      $('audioCount').textContent = String(audioCount);
      log(`上传音频片段 ${audioCount}: ${data.size} bytes`);
    } catch (err) {
      log(`上传音频片段失败: ${err.message}`);
    }
  };
  recorder.onerror = (event) => log(`音频录制错误: ${event.error ? event.error.message : event}`);
  const sliceMs = Math.max(1, Number($('audioSliceSec').value || 3)) * 1000;
  recorder.start(sliceMs);
  log(`音频切片上传已启动，每 ${sliceMs / 1000}s 一段`);
}

function stopAudioRecording() {
  if (recorder && recorder.state !== 'inactive') {
    recorder.stop();
    log('音频切片上传已停止');
  }
  recorder = null;
}

function startUpload() {
  if (!stream || uploadTimer) return;
  const fps = Math.max(0.2, Math.min(5, Number($('frameFps').value || 1)));
  const intervalMs = Math.round(1000 / fps);
  uploadTimer = setInterval(() => uploadFrame('loop').catch((err) => log(`上传视频帧失败: ${err.message}`)), intervalMs);
  startAudioRecording();
  $('startUploadBtn').disabled = true;
  $('stopUploadBtn').disabled = false;
  setMediaState(`上传中 ${fps} FPS`);
  log(`低频视频帧上传已启动：${fps} FPS`);
}

function stopUpload() {
  if (uploadTimer) clearInterval(uploadTimer);
  uploadTimer = null;
  stopAudioRecording();
  $('startUploadBtn').disabled = false;
  $('stopUploadBtn').disabled = true;
  setMediaState('采集中');
  log('低频上传已停止');
}

async function sendMockAction() {
  const payload = JSON.parse($('mockAction').value);
  const data = await fetchJson('/api/mock_action', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  log(`模拟动作 JSON 已发送: ${JSON.stringify(data.received)}`);
}

function getVertcGlobal() {
  return window.VERTC || window.VERTCSDK || window.ByteRTC || window.RTC || null;
}

async function loadRtcSdk() {
  const config = await ensureRtcConfig();
  if (getVertcGlobal()) {
    log('RTC SDK 已存在，无需重复加载');
    return getVertcGlobal();
  }
  const sdkUrl = String(config.sdk_url || '').trim();
  if (!sdkUrl) throw new Error('RTC 配置缺少 sdk_url，请填写 config/doubao_rtc_config.json');
  await new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = sdkUrl;
    script.async = true;
    script.onload = resolve;
    script.onerror = () => reject(new Error(`SDK 加载失败：${sdkUrl}`));
    document.head.appendChild(script);
  });
  const sdk = getVertcGlobal();
  if (!sdk) throw new Error('SDK 已加载，但没有找到 window.VERTC/window.ByteRTC。请确认 SDK 文件是否为火山 RTC Web SDK。');
  log(`RTC SDK 加载成功：${sdkUrl}`);
  return sdk;
}

function pickCreateEngine(sdk) {
  if (sdk.createEngine) return sdk.createEngine.bind(sdk);
  if (sdk.default && sdk.default.createEngine) return sdk.default.createEngine.bind(sdk.default);
  throw new Error('当前 SDK 未暴露 createEngine，可能 SDK 文件不匹配。');
}

async function joinRtcRoom() {
  const config = await ensureRtcConfig();
  const appId = String(config.app_id || '').trim();
  const roomId = String(config.room_id || '').trim();
  const userId = String(config.user_id || '').trim();
  const token = String(config.token || '').trim();
  if (!appId || !roomId || !userId || !token) {
    throw new Error('RTC 配置不完整：请填写 config/doubao_rtc_config.json 中的 app_id、room_id、user_id、token。');
  }
  await startMedia();
  const sdk = await loadRtcSdk();
  const createEngine = pickCreateEngine(sdk);
  rtcEngine = createEngine(appId);

  if (rtcEngine.on) {
    rtcEngine.on('onUserJoined', (event) => log(`RTC 用户加入：${JSON.stringify(event)}`));
    rtcEngine.on('onUserLeave', (event) => log(`RTC 用户离开：${JSON.stringify(event)}`));
    rtcEngine.on('onError', (event) => log(`RTC 错误：${JSON.stringify(event)}`));
    rtcEngine.on('onUserPublishStream', (...args) => {
      log(`RTC 用户发布流：${JSON.stringify(args)}`);
      subscribePublishedStream(args).catch((err) => log(`订阅已发布远端流失败：${err.message}`));
    });
    rtcEngine.on('onUserUnpublishStream', (...args) => log(`RTC 用户取消发布流：${JSON.stringify(args)}`));
    rtcEngine.on('onRemoteAudioFirstFrame', (...args) => log(`收到远端音频首帧：${JSON.stringify(args)}`));
    rtcEngine.on('onAudioFirstFrameDecoded', (...args) => log(`远端音频已解码：${JSON.stringify(args)}`));
    rtcEngine.on('onLocalVideoFirstFrameCaptured', (...args) => log(`本地视频首帧已采集：${JSON.stringify(args)}`));
    rtcEngine.on('onLocalVideoSizeChanged', (...args) => log(`本地视频尺寸变化：${JSON.stringify(args)}`));
    rtcEngine.on('onFirstLocalVideoFrameCaptured', (...args) => log(`本地视频首帧已采集：${JSON.stringify(args)}`));
    rtcEngine.on('onAutoplayFailed', (...args) => log(`RTC 自动播放失败，请点击页面任意位置后重试：${JSON.stringify(args)}`));
    rtcEngine.on('onStreamAdd', async (event) => {
      log(`RTC 远端流加入：${JSON.stringify(event)}`);
      try {
        if (rtcEngine.subscribeStream) await rtcEngine.subscribeStream(event.stream);
      } catch (err) {
        log(`订阅远端流失败：${err.message}`);
      }
    });
    rtcEngine.on('onFirstRemoteVideoFrame', (event) => log(`收到远端视频首帧：${JSON.stringify(event)}`));
    rtcEngine.on('onFirstRemoteAudioFrame', (event) => log(`收到远端音频首帧：${JSON.stringify(event)}`));
  }

  if (rtcEngine.setLocalVideoPlayer) {
    try { rtcEngine.setLocalVideoPlayer(userId, $('preview')); } catch (_) {}
  }

  await startRtcCaptureIfAvailable();

  const joinOptions = {
    isAutoPublish: true,
    isAutoSubscribeAudio: true,
    isAutoSubscribeVideo: true,
  };
  await rtcEngine.joinRoom(token, roomId, { userId }, joinOptions);
  await publishLocalStreamIfAvailable();
  rtcJoined = true;
  $('joinRtcBtn').disabled = true;
  $('leaveRtcBtn').disabled = false;
  setRtcState('已进房');
  log(`已加入 RTC 房间 room=${roomId}, user=${userId}。如果 AI 智能体已 StartVoiceChat，它应该会进入同一个房间并开始对话。`);
}

async function publishLocalStreamIfAvailable() {
  if (!rtcEngine || typeof rtcEngine.publishStream !== 'function') return;
  const mediaType = getRtcMediaType('AUDIO_AND_VIDEO', 3);
  try {
    await rtcEngine.publishStream(mediaType);
    log(`RTC SDK publishStream 调用成功 mediaType=${mediaType}`);
    logLocalPublishEvidence();
  } catch (err) {
    log(`RTC SDK publishStream 调用失败：${err && err.message ? err.message : err}`);
  }
}

function logLocalPublishEvidence() {
  if (!stream) {
    log('RTC 上行检查：本地 stream 不存在');
    return;
  }
  const audio = stream.getAudioTracks()[0];
  const video = stream.getVideoTracks()[0];
  if (!audio) {
    log('RTC 上行检查：没有本地音频轨道');
  } else {
    log(`RTC 上行检查：本地音频轨道 enabled=${audio.enabled} muted=${audio.muted} readyState=${audio.readyState} label=${audio.label || '-'}`);
  }
  if (!video) {
    log('RTC 上行检查：没有本地视频轨道');
  } else {
    const settings = video.getSettings ? video.getSettings() : {};
    log(`RTC 上行检查：本地视频轨道 enabled=${video.enabled} muted=${video.muted} readyState=${video.readyState} label=${video.label || '-'} size=${settings.width || '-'}x${settings.height || '-'} fps=${settings.frameRate || '-'}`);
  }
}

async function refreshRtcCaptureAfterMediaChange() {
  if (!rtcEngine) return;
  log('RTC 上行检查：检测到媒体设备已重新启动，正在重新应用麦克风/摄像头到 RTC');
  await startRtcCaptureIfAvailable();
  await publishLocalStreamIfAvailable();
}

async function subscribePublishedStream(args) {
  if (!rtcEngine || typeof rtcEngine.subscribeStream !== 'function') return;
  const event = args && args.length === 1 && typeof args[0] === 'object' ? args[0] : null;
  const userId =
    (event && (event.userId || event.uid || event.userInfo?.userId)) ||
    (typeof args[0] === 'string' ? args[0] : '');
  const mediaType =
    (event && (event.mediaType || event.type)) ||
    (typeof args[1] === 'number' ? args[1] : getRtcMediaType('AUDIO', 1));
  if (!userId) {
    log('RTC 远端发布事件缺少 userId，暂时无法手动订阅');
    return;
  }
  await rtcEngine.subscribeStream(userId, mediaType);
  log(`RTC SDK subscribeStream 调用成功 user=${userId}, mediaType=${mediaType}`);
}

function getRtcMediaType(name, fallback) {
  const sdk = getVertcGlobal();
  return (sdk && sdk.MediaType && typeof sdk.MediaType[name] === 'number') ? sdk.MediaType[name] : fallback;
}

async function startRtcCaptureIfAvailable() {
  if (!rtcEngine) return;
  const calls = [
    ['setAudioCaptureDevice', $('micSelect') ? $('micSelect').value : ''],
    ['setVideoCaptureDevice', $('cameraSelect') ? $('cameraSelect').value : ''],
    ['startAudioCapture'],
    ['startVideoCapture'],
  ];
  for (const [name, arg] of calls) {
    if (typeof rtcEngine[name] !== 'function') continue;
    try {
      if (arg) await rtcEngine[name](arg);
      else await rtcEngine[name]();
      log(`RTC SDK ${name} 调用成功`);
    } catch (err) {
      log(`RTC SDK ${name} 调用失败：${err && err.message ? err.message : err}`);
    }
  }
}

async function leaveRtcRoom() {
  if (!rtcEngine || !rtcJoined) return;
  try {
    if (rtcEngine.leaveRoom) await rtcEngine.leaveRoom();
    if (rtcEngine.destroyEngine) rtcEngine.destroyEngine();
  } finally {
    rtcEngine = null;
    rtcJoined = false;
    $('joinRtcBtn').disabled = false;
    $('leaveRtcBtn').disabled = true;
    setRtcState('未连接');
    log('已离开 RTC 房间');
  }
}

async function startVoiceChat() {
  const data = await fetchJson('/api/voice_chat/start', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ rtc_joined: rtcJoined }),
  });
  log(`AI 智能体入房请求已发送：task=${data.task_id || '-'}`);
  startVoiceChatStatePolling();
  pollVoiceChatStateOnce().catch((err) => log(`读取 AI 任务状态失败：${err.message}`));
  return data;
}

async function stopVoiceChat() {
  const data = await fetchJson('/api/voice_chat/stop', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ rtc_joined: rtcJoined }),
  });
  log(`AI 智能体离房/停止请求已发送：task=${data.task_id || '-'}`);
  stopVoiceChatStatePolling();
  return data;
}

async function pollVoiceChatStateOnce() {
  const data = await fetchJson('/api/voice_chat/state');
  const summary = [
    `active=${data.voice_chat_active ? 1 : 0}`,
    `task=${data.voice_chat_task_id || '-'}`,
    `err=${data.voice_chat_last_error ? 1 : 0}`,
    `result=${data.voice_chat_last_result ? 1 : 0}`,
  ].join(' ');
  if (summary !== lastVoiceChatStateSummary) {
    log(`AI 任务状态：${summary}`);
    if (data.voice_chat_last_error) {
      log(`AI 任务错误详情：${JSON.stringify(data.voice_chat_last_error)}`);
    }
    lastVoiceChatStateSummary = summary;
  }
  return data;
}

function startVoiceChatStatePolling() {
  stopVoiceChatStatePolling();
  lastVoiceChatStateSummary = '';
  voiceChatStateTimer = setInterval(() => {
    pollVoiceChatStateOnce().catch((err) => log(`读取 AI 任务状态失败：${err.message}`));
  }, 2000);
}

function stopVoiceChatStatePolling() {
  if (voiceChatStateTimer) clearInterval(voiceChatStateTimer);
  voiceChatStateTimer = null;
}

async function startDialog() {
  await startMedia();
  const config = await ensureRtcConfig();
  let rtcNote = rtcJoined ? 'RTC 已在房间中。' : 'RTC 未进房，当前只启动本地对话入口。';
  let aiNote = 'AI 智能体未启动。';
  try {
    if (!rtcJoined && config.auto_join_rtc_on_dialog_start) {
      await joinRtcRoom();
      rtcNote = 'RTC 已进房，等待 AI 智能体进入同一房间。';
    }
  } catch (err) {
    rtcNote = `RTC 自动进房失败：${err.message}`;
  }
  if (config.auto_start_voice_chat_on_dialog_start) {
    try {
      const voiceChat = await startVoiceChat();
      aiNote = `AI 智能体入房已触发，task=${voiceChat.task_id || '-'}。`;
    } catch (err) {
      aiNote = `AI 智能体入房失败：${err.message}`;
    }
  }
  const data = await fetchJson('/api/dialog/start', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ rtc_joined: rtcJoined, room_id: config.room_id || '' }),
  });
  dialogActive = true;
  $('startDialogBtn').disabled = true;
  $('stopDialogBtn').disabled = false;
  setDialogState('对话中');
  addMessage('system', `${data.message.text} ${rtcNote} ${aiNote}`);
  log(`对话已开始：${rtcNote} ${aiNote}`);
}

async function stopDialog() {
  const config = await ensureRtcConfig();
  let aiNote = '';
  if (config.auto_stop_voice_chat_on_dialog_stop) {
    try {
      await stopVoiceChat();
      aiNote = ' AI 智能体已请求停止。';
    } catch (err) {
      aiNote = ` AI 智能体停止失败：${err.message}`;
    }
  }
  const data = await fetchJson('/api/dialog/stop', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ rtc_joined: rtcJoined, room_id: config.room_id || '' }),
  });
  dialogActive = false;
  $('startDialogBtn').disabled = false;
  $('stopDialogBtn').disabled = true;
  setDialogState('未开始');
  addMessage('system', `${data.message.text}${aiNote}`);
  log(`对话已停止。${aiNote}`);
}

async function sendTextMessage() {
  const input = $('chatText');
  const text = input.value.trim();
  if (!text) return;
  input.value = '';
  addMessage('user', text);
  if (rtcJoined && dialogActive) {
    log('提示：文本框当前走本地 HTTP 调试通道；豆包实时智能体主要通过 RTC 麦克风/扬声器对话。');
  }
  const data = await fetchJson('/api/dialog/text', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text, dialog_active: dialogActive, rtc_joined: rtcJoined }),
  });
  addMessage('assistant', data.assistant.text);
  log(`文本对话发送成功: ${text}`);
}

$('startMediaBtn').addEventListener('click', () => startMedia().catch((err) => log(`启动媒体失败: ${err.message}`)));
$('cameraSelect').addEventListener('change', () => startMedia().catch((err) => log(`切换摄像头失败: ${err.message}`)));
$('micSelect').addEventListener('change', () => startMedia().catch((err) => log(`切换麦克风失败: ${err.message}`)));
$('captureOnceBtn').addEventListener('click', () => uploadFrame('manual').catch((err) => log(`截图失败: ${err.message}`)));
$('startUploadBtn').addEventListener('click', startUpload);
$('stopUploadBtn').addEventListener('click', stopUpload);
$('sendMockActionBtn').addEventListener('click', () => sendMockAction().catch((err) => log(`发送模拟动作失败: ${err.message}`)));
$('loadRtcSdkBtn').addEventListener('click', () => loadRtcSdk().catch((err) => log(`加载 RTC SDK 失败: ${err.message}`)));
$('joinRtcBtn').addEventListener('click', () => joinRtcRoom().catch((err) => log(`加入 RTC 房间失败: ${err.message}`)));
$('leaveRtcBtn').addEventListener('click', () => leaveRtcRoom().catch((err) => log(`离开 RTC 房间失败: ${err.message}`)));
$('startDialogBtn').addEventListener('click', () => startDialog().catch((err) => log(`开始对话失败: ${err.message}`)));
$('stopDialogBtn').addEventListener('click', () => stopDialog().catch((err) => log(`停止对话失败: ${err.message}`)));
$('sendTextBtn').addEventListener('click', () => sendTextMessage().catch((err) => log(`发送文本失败: ${err.message}`)));
$('chatText').addEventListener('keydown', (event) => {
  if (event.key === 'Enter') {
    event.preventDefault();
    sendTextMessage().catch((err) => log(`发送文本失败: ${err.message}`));
  }
});

loadRtcConfig().catch((err) => log(`读取 RTC 配置失败: ${err.message}`));
log(`页面就绪。API=${API_BASE || '同源服务'}。配置从 config/doubao_rtc_config.json 读取。`);
