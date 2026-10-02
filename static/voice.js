/* Cyron Terminal —— 语音：朗读回答 + 语音输入
 *
 * 语音输入：点麦克风 -> 浏览器录成 16k 单声道 WAV -> /api/asr 转文字 -> 自动发送。
 * 服务器没配语音识别时，退回浏览器自带的语音识别（iPhone 的 Safari 支持）。
 * 依赖 app.js 里的 state、ask()。
 */
'use strict';

/* ------------------------------------------------------------------ 朗读 */
function firstLine(answer) {
  const line = String(answer).split('\n').map((s) => s.trim()).find(Boolean) || '';
  return line.replace(/[*_#>`|]/g, '').slice(0, 120);
}

function stopSpeaking() {
  if ('speechSynthesis' in window) window.speechSynthesis.cancel();
}

/** iPhone 上第一次发声必须由点击触发，这里借用户的一次点击"解锁" */
function unlockTts() {
  if (!state.tts || state.ttsUnlocked || !('speechSynthesis' in window)) return;
  const silent = new SpeechSynthesisUtterance(' ');
  silent.volume = 0;
  window.speechSynthesis.speak(silent);
  state.ttsUnlocked = true;
}

function speak(text) {
  if (!state.tts || !text || !('speechSynthesis' in window)) return;
  const synth = window.speechSynthesis;
  synth.cancel();
  const utter = new SpeechSynthesisUtterance(text);
  utter.lang = 'zh-CN';
  const voiceZh = synth.getVoices().find((v) => /zh[-_]CN/i.test(v.lang));
  if (voiceZh) utter.voice = voiceZh;
  synth.speak(utter);
}

/* ------------------------------------------------------------------ 语音输入 */
const voice = {
  mode: null,        // 'record'（录音 + 服务器识别）或 'browser'（浏览器自带识别）
  cancelled: false,
  stream: null, ctx: null, proc: null, chunks: [],
  startedAt: 0, floorSum: 0, floorCount: 0, loudMs: 0, lastLoud: 0, spoke: false, finishing: false,
  rec: null, text: '', sendTimer: null, openTimer: null, watchdog: null,
};

function voiceUi(stateText, { thinking = false, text = null, canFinish = true } = {}) {
  $('#voice').hidden = false;
  $('#voice').classList.toggle('thinking', thinking);
  $('#voice-state').textContent = stateText;
  if (text !== null) $('#voice-text').textContent = text;
  $('#voice-done').hidden = !canFinish;
}

function releaseVoice() {
  clearTimeout(voice.sendTimer);
  clearTimeout(voice.openTimer);
  clearInterval(voice.watchdog);
  if (voice.proc) { voice.proc.onaudioprocess = null; try { voice.proc.disconnect(); } catch { /* 已断开 */ } }
  if (voice.stream) voice.stream.getTracks().forEach((t) => t.stop());
  if (voice.ctx) voice.ctx.close().catch(() => {});
  if (voice.rec) { voice.rec.onend = null; try { voice.rec.abort(); } catch { /* 已结束 */ } }
  Object.assign(voice, { stream: null, ctx: null, proc: null, rec: null, chunks: [], mode: null });
}

function closeVoice() {
  releaseVoice();
  $('#voice').hidden = true;
  $('#voice-ring').style.setProperty('--level', 0);
}

function cancelVoice() {
  voice.cancelled = true;
  closeVoice();
}

/** 识别出文字后停一下再发，让人看一眼识别得对不对，不对可以点取消 */
function deliverVoice(text) {
  if (voice.cancelled) return;
  if (!text) {
    closeVoice();
    toast('没有听清，再点一下麦克风试试');
    return;
  }
  voiceUi('马上发送', { text, canFinish: false });
  voice.sendTimer = setTimeout(() => {
    closeVoice();
    ask(text);
  }, 900);
}

function encodeWav(chunks, inRate, outRate = 16000) {
  const total = chunks.reduce((n, c) => n + c.length, 0);
  const flat = new Float32Array(total);
  let offset = 0;
  for (const c of chunks) { flat.set(c, offset); offset += c.length; }

  const ratio = inRate / outRate;
  const outLen = Math.floor(total / ratio);
  const buffer = new ArrayBuffer(44 + outLen * 2);
  const view = new DataView(buffer);
  const ascii = (pos, str) => { for (let i = 0; i < str.length; i++) view.setUint8(pos + i, str.charCodeAt(i)); };
  ascii(0, 'RIFF'); view.setUint32(4, 36 + outLen * 2, true); ascii(8, 'WAVE');
  ascii(12, 'fmt '); view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, outRate, true); view.setUint32(28, outRate * 2, true); view.setUint16(32, 2, true); view.setUint16(34, 16, true);
  ascii(36, 'data'); view.setUint32(40, outLen * 2, true);
  // 降采样：每个输出点取对应输入区间的平均值（顺带起到低通的作用）
  for (let i = 0; i < outLen; i++) {
    const from = Math.floor(i * ratio);
    const to = Math.min(total, Math.max(from + 1, Math.floor((i + 1) * ratio)));
    let sum = 0;
    for (let j = from; j < to; j++) sum += flat[j];
    const sample = Math.max(-1, Math.min(1, sum / (to - from)));
    view.setInt16(44 + i * 2, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true);
  }
  return new Blob([buffer], { type: 'audio/wav' });
}

async function finishRecording() {
  if (voice.finishing || voice.mode !== 'record') return;
  voice.finishing = true;
  const chunks = voice.chunks;
  const rate = voice.ctx.sampleRate;
  const spoke = voice.spoke;
  clearInterval(voice.watchdog);
  voice.proc.onaudioprocess = null;
  voice.stream.getTracks().forEach((t) => t.stop());

  if (!spoke || !chunks.length) {
    closeVoice();
    toast('没有听到声音，再点一下麦克风试试');
    return;
  }
  voiceUi('正在识别…', { thinking: true, canFinish: false });
  try {
    const data = await api('/api/asr', {
      method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: encodeWav(chunks, rate),
    });
    deliverVoice(data.text);
  } catch (err) {
    if (voice.cancelled) return;
    closeVoice();
    toast(err.message || '语音识别失败');
  }
}

function onAudio(event) {
  const input = event.inputBuffer.getChannelData(0);
  voice.chunks.push(new Float32Array(input));
  let sum = 0;
  for (let i = 0; i < input.length; i++) sum += input[i] * input[i];
  const rms = Math.sqrt(sum / input.length);
  const frameMs = (input.length / voice.ctx.sampleRate) * 1000;
  const now = performance.now();

  // 开头 300 毫秒当作环境噪声，说话的判定门槛跟着环境走
  if (now - voice.startedAt < 300) { voice.floorSum += rms; voice.floorCount += 1; }
  const floor = voice.floorCount ? Math.min(voice.floorSum / voice.floorCount, 0.012) : 0.005;
  const threshold = Math.max(0.018, floor * 3.5);
  if (rms > threshold) {
    voice.loudMs += frameMs;
    voice.lastLoud = now;
    if (voice.loudMs > 250 && !voice.spoke) {
      voice.spoke = true;
      voiceUi('听到了，说完会自动发送');
    }
  }
  $('#voice-ring').style.setProperty('--level', Math.min(1, rms * 7).toFixed(2));
}

/** 定时检查该不该收尾。不放在音频回调里，是因为麦克风没数据时回调根本不会来 */
function voiceTick() {
  if (voice.mode !== 'record' || voice.finishing) return;
  const now = performance.now();
  const elapsed = now - voice.startedAt;
  if (voice.spoke && now - voice.lastLoud > 1500) finishRecording();       // 说完停顿 1.5 秒
  else if (!voice.spoke && elapsed > 9000) finishRecording();              // 一直没声音
  else if (elapsed > 30000) finishRecording();                             // 最长 30 秒
}

async function startRecording() {
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  Object.assign(voice, {
    mode: 'record', cancelled: false, chunks: [], floorSum: 0, floorCount: 0,
    loudMs: 0, lastLoud: 0, spoke: false, finishing: false,
  });
  // AudioContext 必须在点击事件里同步创建，否则 iPhone 不让它收音
  voice.ctx = new AudioCtx();
  voiceUi('正在打开麦克风…', { text: '', canFinish: false });
  voice.openTimer = setTimeout(() => {
    if (voice.mode === 'record' && !voice.stream) {
      cancelVoice();
      toast('麦克风没有打开，请在浏览器设置里允许这个网站使用麦克风', 4500);
    }
  }, 15000);
  try {
    voice.stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
  } catch (err) {
    closeVoice();
    toast(err && err.name === 'NotAllowedError'
      ? '需要允许使用麦克风：在浏览器地址栏左边点"网站设置"打开麦克风'
      : '打不开麦克风', 4500);
    return;
  }
  if (voice.cancelled) { releaseVoice(); return; }
  await voice.ctx.resume();
  const source = voice.ctx.createMediaStreamSource(voice.stream);
  voice.proc = voice.ctx.createScriptProcessor(4096, 1, 1);
  const mute = voice.ctx.createGain();
  mute.gain.value = 0;                 // 接到输出端才会触发回调，但不能把自己的声音放出来
  source.connect(voice.proc);
  voice.proc.connect(mute);
  mute.connect(voice.ctx.destination);
  voice.startedAt = performance.now();
  voice.proc.onaudioprocess = onAudio;
  voice.watchdog = setInterval(voiceTick, 300);
  voiceUi('正在听，请说话');
}

function startBrowserRecognition(Recognition) {
  Object.assign(voice, { mode: 'browser', cancelled: false, text: '' });
  const rec = new Recognition();
  voice.rec = rec;
  rec.lang = 'zh-CN';
  rec.interimResults = true;
  rec.continuous = false;
  rec.onresult = (event) => {
    voice.text = [...event.results].map((r) => r[0].transcript).join('');
    voiceUi('听到了，说完会自动发送', { text: voice.text });
  };
  rec.onerror = (event) => {
    if (event.error === 'not-allowed') toast('需要允许使用麦克风', 4000);
  };
  rec.onend = () => deliverVoice(voice.text.trim().replace(/[。.]$/, ''));
  voiceUi('正在听，请说话', { text: '' });
  try { rec.start(); } catch { closeVoice(); toast('语音暂时用不了'); }
}

function startVoice() {
  if (state.busy) { toast('上一个问题还在回答，稍等一下'); return; }
  stopSpeaking();
  unlockTts();
  const canRecord = navigator.mediaDevices && navigator.mediaDevices.getUserMedia &&
    (window.AudioContext || window.webkitAudioContext);
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (state.asr && canRecord) startRecording();
  else if (Recognition) startBrowserRecognition(Recognition);
  else toast('这个浏览器不支持语音，可以用键盘上的麦克风键', 4000);
}

function finishVoice() {
  if (voice.mode === 'record') finishRecording();
  else if (voice.mode === 'browser' && voice.rec) voice.rec.stop();
}
