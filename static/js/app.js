import { AudioCaptureEngine, POST_ROLL_SEC } from "./audio-engine.js";
import { launchConfetti, stopConfetti } from "./confetti.js";
import { I18N, detectInitialLang } from "./i18n.js";
import { computeClientQC } from "./qc.js";
import { computeWaveformPeaks, decodeWavPCM16, encodeWavPCM16 } from "./wav-encoder.js";

const STORAGE_KEY = "ok_bdx_session_v1";
const WAVE_BARS = 64;
const IKB = "#002FA7";
const IKB_LIGHT = "#C9D6F7";
const IKB_IDLE = "#CBD5E8";
const REC_RED = "#E11D48";
const WEBVIEW_UA_RE = /MicroMessenger|Lark|Feishu|DingTalk|Instagram|FBAN|FBAV|FB_IAB|Line\//i;

const SVG_PLAY = '<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.14v13.72a1 1 0 0 0 1.52.85l10.86-6.86a1 1 0 0 0 0-1.7L9.52 4.29A1 1 0 0 0 8 5.14z"/></svg>';
const SVG_STOP = '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2.5"/></svg>';
const SVG_TRASH = '<svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>';
const SVG_REDO = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg>';
const SVG_NEXT = '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18l6-6-6-6"/></svg>';
const SVG_CHECK = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>';

const RAND_ADJS = ["Sunny", "Blue", "Mint", "Sky", "Coral", "Star", "Warm", "Jade", "Sage", "Cloud", "Swift", "Echo"];
const RAND_NOUNS = ["Fox", "Jay", "Bear", "Owl", "Cat", "Duck", "Bee", "Wolf", "Seal", "Deer", "Hawk", "Lynx"];

function generateRandomNickname() {
  const a = RAND_ADJS[Math.floor(Math.random() * RAND_ADJS.length)];
  const n = RAND_NOUNS[Math.floor(Math.random() * RAND_NOUNS.length)];
  const num = 10 + Math.floor(Math.random() * 90);
  return `${a}${n}${num}`;
}

// ==================== STATE ====================
let lang = detectInitialLang();
let appConfig = { prompts: [], access_code_required: false, max_clip_sec: 6.0, mode: "default" };
let selectedAccent = "US";
let selectedGender = "M";
let defaultRandomName = generateRandomNickname();
let isUsingDefaultName = true;

let currentSession = null;
let currentIdx = 0;
let lastRenderedIdx = -1;
let cardUiState = "idle"; // idle | recording | postroll | uploading | review | failed | upload_error
let lastAttemptClip = null;
let pendingUploadClip = null;
let uploadAbortController = null;
let isCompletingSession = false;
let transientStatusMsg = "";
let transientStatusSaving = false;
let snrRetryCounts = {};

let recStartTime = 0;
let recTimerInterval = null;
let autoStopTimeout = null;
let postRollTimeout = null;
let liveMonitorBars = new Array(WAVE_BARS).fill(0.05);
let recLivePeaks = [];

let activePlaybackAudio = null;
let activePlaybackUrl = null;
let playbackProgress = -1;
let playbackRafId = null;

let sfxAudioCtx = null;
let nextHaloFailTimeout = null;
let isCueSpotlightActive = false;
let cueSpotlightTimeout = null;
let triggerMicReadyPop = false;

const audioEngine = new AudioCaptureEngine({
  onMonitorLevel: (level) => {
    liveMonitorBars.push(level);
    if (liveMonitorBars.length > WAVE_BARS) liveMonitorBars.shift();
    if (cardUiState === "idle" || cardUiState === "recording" || cardUiState === "postroll") {
      drawWaveformCanvas();
    }
  },
  onRecordingChunk: (level) => {
    const elapsed = (performance.now() - recStartTime) / 1000;
    const maxSec = appConfig.max_clip_sec || 6.0;
    const targetBars = Math.min(WAVE_BARS, Math.max(1, Math.floor((elapsed / maxSec) * WAVE_BARS) + 1));
    while (recLivePeaks.length < targetBars) recLivePeaks.push(level);
    recLivePeaks[recLivePeaks.length - 1] = Math.max(recLivePeaks[recLivePeaks.length - 1], level);
  },
  onMicInterrupted: () => {
    if (!currentSession) return;
    if (cardUiState === "recording" || cardUiState === "postroll") {
      clearInterval(recTimerInterval);
      clearTimeout(autoStopTimeout);
      clearTimeout(postRollTimeout);
      audioEngine.cancelRecording();
      cardUiState = currentSession.clips[appConfig.prompts[currentIdx].id] ? "review" : "idle";
    }
    transientStatusMsg = I18N[lang].errMicLost;
    transientStatusSaving = false;
    renderRecorderCard();
  },
});

const $ = (id) => document.getElementById(id);

function fmtSec(sec) {
  const s = Math.max(0, Number(sec) || 0);
  const mins = Math.floor(s / 60);
  const rem = (s % 60).toFixed(1).padStart(4, "0");
  return `${mins}:${rem}`;
}

function checkWebViewGuard() {
  const blocked = WEBVIEW_UA_RE.test(navigator.userAgent || "");
  $("webview-guard").classList.toggle("hidden", !blocked);
}

// ==================== PERSISTENCE ====================
function saveSessionToLocalStorage() {
  if (!currentSession) return;
  try {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        session_id: currentSession.session_id,
        upload_token: currentSession.upload_token,
        folder_name: currentSession.folder_name,
        speaker: currentSession.speaker,
        mode: appConfig.mode || "default",
        completedIds: Object.keys(currentSession.clips),
      })
    );
  } catch (_) {}
}

function clearSessionLocalStorage() {
  try {
    localStorage.removeItem(STORAGE_KEY);
  } catch (_) {}
}

function readSavedSession() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || !parsed.session_id || !parsed.upload_token) return null;
    return parsed;
  } catch (_) {
    return null;
  }
}

async function refreshResumeBanner() {
  const banner = $("resume-banner");
  const saved = readSavedSession();
  const total = appConfig.prompts.length || 20;
  if (
    !saved ||
    (saved.mode && saved.mode !== (appConfig.mode || "default")) ||
    !Array.isArray(saved.completedIds) ||
    saved.completedIds.length === 0 ||
    saved.completedIds.length >= total
  ) {
    banner.classList.add("hidden");
    return;
  }

  try {
    const resp = await fetch(`/api/sessions/${encodeURIComponent(saved.session_id)}`, {
      headers: { Authorization: `Bearer ${saved.upload_token}` },
    });
    if (!resp.ok) {
      if (resp.status === 404 || resp.status === 401 || resp.status === 403) {
        clearSessionLocalStorage();
      }
      banner.classList.add("hidden");
      return;
    }
    const serverState = await resp.json();
    if (serverState.completed_at || (serverState.mode && serverState.mode !== (appConfig.mode || "default"))) {
      clearSessionLocalStorage();
      banner.classList.add("hidden");
      return;
    }
    const validIds = new Set(appConfig.prompts.map((p) => p.id));
    const doneIds = (serverState.completed_clip_ids || []).filter((id) => validIds.has(id));
    const done = doneIds.length;
    if (done === 0 || done >= total) {
      banner.classList.add("hidden");
      return;
    }
    saved.completedIds = doneIds;
    localStorage.setItem(STORAGE_KEY, JSON.stringify(saved));

    const t = I18N[lang];
    $("resume-desc").textContent = t.resumeDesc(done, total);
    $("btn-resume-go").textContent = t.resumeGo;
    $("btn-resume-new").textContent = t.resumeNew;
    banner.classList.remove("hidden");
  } catch (_) {
    banner.classList.add("hidden");
  }
}

// ==================== API HELPERS ====================
async function fetchConfig() {
  const params = new URLSearchParams(window.location.search || "");
  const cleanParams = new URLSearchParams();
  if (params.get("no_neg") === "1") cleanParams.set("no_neg", "1");
  if (params.get("include_neg") === "0") cleanParams.set("include_neg", "0");
  const qs = cleanParams.toString() ? `?${cleanParams.toString()}` : "";

  const resp = await fetch(`/api/config${qs}`);
  if (!resp.ok) throw new Error("Failed to load config");
  appConfig = await resp.json();
  $("access-code-group").classList.toggle("hidden", !appConfig.access_code_required);
}

async function uploadClipToServer(sessionRef, clip, signal) {
  const resp = await fetch(
    `/api/sessions/${encodeURIComponent(sessionRef.session_id)}/clips/${encodeURIComponent(clip.clip_id)}`,
    {
      method: "PUT",
      headers: {
        Authorization: `Bearer ${sessionRef.upload_token}`,
        "Content-Type": "audio/wav",
      },
      body: clip.wavBytes,
      signal,
    }
  );
  if (!resp.ok) {
    let detail = "";
    try {
      const data = await resp.json();
      detail = data.detail || "";
    } catch (_) {}
    throw new Error(detail || `HTTP ${resp.status}`);
  }
  return await resp.json();
}

async function deleteClipFromServer(sessionRef, clipId) {
  const resp = await fetch(
    `/api/sessions/${encodeURIComponent(sessionRef.session_id)}/clips/${encodeURIComponent(clipId)}`,
    {
      method: "DELETE",
      headers: { Authorization: `Bearer ${sessionRef.upload_token}` },
    }
  );
  if (!resp.ok && resp.status !== 404) {
    throw new Error(`Delete failed (${resp.status})`);
  }
}

async function deleteSessionFromServer(sessionId, uploadToken) {
  if (!sessionId || !uploadToken) return true;
  const resp = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
    headers: { Authorization: `Bearer ${uploadToken}` },
  });
  return resp.ok || resp.status === 404;
}

async function ensureClipAudioLoaded(clip) {
  if (!clip || clip.wavBytes || !currentSession) return clip;
  const sessionRef = currentSession;
  try {
    const resp = await fetch(
      `/api/sessions/${encodeURIComponent(sessionRef.session_id)}/clips/${encodeURIComponent(clip.clip_id)}.wav`,
      { headers: { Authorization: `Bearer ${sessionRef.upload_token}` } }
    );
    if (!resp.ok || currentSession !== sessionRef) return clip;
    const buf = await resp.arrayBuffer();
    if (currentSession !== sessionRef) return clip;
    clip.wavBytes = new Uint8Array(buf);
    const decoded = decodeWavPCM16(clip.wavBytes);
    clip.peaks = computeWaveformPeaks(decoded.samples, WAVE_BARS);
  } catch (_) {}
  return clip;
}

// ==================== RECORDING FLOW ====================
function onMainMicTap() {
  unlockSfxAudio();
  if (isCueSpotlightActive) return;
  if (cardUiState === "idle") {
    beginRecording();
  } else if (cardUiState === "recording") {
    stopRecordingWithPostRoll();
  }
}

function beginRecording() {
  stopAnyPlayback();
  transientStatusMsg = "";
  transientStatusSaving = false;
  lastAttemptClip = null;
  pendingUploadClip = null;
  recLivePeaks = [];
  cardUiState = "recording";
  recStartTime = performance.now();

  audioEngine.startRecording();
  renderRecorderCard();

  const maxSec = appConfig.max_clip_sec || 6.0;
  recTimerInterval = setInterval(() => {
    const elapsed = (performance.now() - recStartTime) / 1000;
    $("timer-readout").textContent = fmtSec(Math.min(elapsed, maxSec));
  }, 50);

  autoStopTimeout = setTimeout(() => {
    if (cardUiState === "recording") stopRecordingWithPostRoll();
  }, Math.round(maxSec * 1000));
}

// ==================== FEEDBACK SFX & NEXT-HALO ANIMATION ====================
function unlockSfxAudio() {
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    if (!sfxAudioCtx) sfxAudioCtx = new AC();
    if (sfxAudioCtx.state === "suspended") sfxAudioCtx.resume().catch(() => {});
    return sfxAudioCtx;
  } catch (_) {
    return null;
  }
}

function playFeedbackSound(kind) {
  const ctx = unlockSfxAudio();
  if (!ctx) return;
  const now = ctx.currentTime;

  if (kind === "ready") {
    const notes = [
      { freq: 1174.66, start: 0.0, dur: 0.16, gain: 0.13, type: "sine" },
      { freq: 2349.32, start: 0.0, dur: 0.11, gain: 0.035, type: "triangle" },
    ];
    notes.forEach((n) => {
      const osc = ctx.createOscillator();
      const g = ctx.createGain();
      osc.type = n.type;
      osc.frequency.setValueAtTime(n.freq, now + n.start);
      g.gain.setValueAtTime(0.0001, now + n.start);
      g.gain.linearRampToValueAtTime(n.gain, now + n.start + 0.01);
      g.gain.exponentialRampToValueAtTime(0.0001, now + n.start + n.dur);
      osc.connect(g);
      g.connect(ctx.destination);
      osc.start(now + n.start);
      osc.stop(now + n.start + n.dur + 0.02);
    });
  } else if (kind === "success") {
    const notes = [
      { freq: 880, start: 0.0, dur: 0.14, gain: 0.13, type: "sine" },
      { freq: 1318.5, start: 0.065, dur: 0.22, gain: 0.15, type: "sine" },
      { freq: 1760, start: 0.065, dur: 0.16, gain: 0.04, type: "triangle" },
    ];
    notes.forEach((n) => {
      const osc = ctx.createOscillator();
      const g = ctx.createGain();
      osc.type = n.type;
      osc.frequency.setValueAtTime(n.freq, now + n.start);
      g.gain.setValueAtTime(0.0001, now + n.start);
      g.gain.linearRampToValueAtTime(n.gain, now + n.start + 0.012);
      g.gain.exponentialRampToValueAtTime(0.0001, now + n.start + n.dur);
      osc.connect(g);
      g.connect(ctx.destination);
      osc.start(now + n.start);
      osc.stop(now + n.start + n.dur + 0.02);
    });
  } else {
    const notes = [
      { freq: 330, start: 0.0, dur: 0.11, gain: 0.14, type: "triangle" },
      { freq: 246.94, start: 0.085, dur: 0.18, gain: 0.15, type: "triangle" },
    ];
    notes.forEach((n) => {
      const osc = ctx.createOscillator();
      const g = ctx.createGain();
      osc.type = n.type;
      osc.frequency.setValueAtTime(n.freq, now + n.start);
      g.gain.setValueAtTime(0.0001, now + n.start);
      g.gain.linearRampToValueAtTime(n.gain, now + n.start + 0.01);
      g.gain.exponentialRampToValueAtTime(0.0001, now + n.start + n.dur);
      osc.connect(g);
      g.connect(ctx.destination);
      osc.start(now + n.start);
      osc.stop(now + n.start + n.dur + 0.02);
    });
  }
}

function cancelCueSpotlight() {
  clearTimeout(cueSpotlightTimeout);
  cueSpotlightTimeout = null;
  isCueSpotlightActive = false;
  triggerMicReadyPop = false;
}

function startCueSpotlightIfNeeded() {
  cancelCueSpotlight();
  if (!currentSession || cardUiState !== "idle") return;
  const prompt = appConfig.prompts[currentIdx];
  if (!prompt || (prompt.cue_kind !== "tone" && prompt.cue_kind !== "contrast")) return;

  isCueSpotlightActive = true;
  const expectedIdx = currentIdx;
  const expectedSession = currentSession;
  cueSpotlightTimeout = setTimeout(() => {
    cueSpotlightTimeout = null;
    if (currentSession !== expectedSession || currentIdx !== expectedIdx || cardUiState !== "idle") return;
    isCueSpotlightActive = false;
    triggerMicReadyPop = true;
    playFeedbackSound("ready");
    renderRecorderCard();
  }, 2000);
}

function syncNextHaloAnimation(state) {
  const svg = $("next-halo-svg");
  const circle = $("next-halo-circle");
  const btn = $("btn-next-card");
  if (!svg || !circle || !btn) return;

  clearTimeout(nextHaloFailTimeout);
  circle.classList.remove("next-halo-uploading", "next-halo-fail");
  btn.classList.remove("next-btn-pop");

  if (state === "uploading") {
    svg.classList.remove("hidden");
    void circle.getBoundingClientRect();
    circle.classList.add("next-halo-uploading");
  } else if (state === "fail") {
    svg.classList.remove("hidden");
    void circle.getBoundingClientRect();
    circle.classList.add("next-halo-fail");
    nextHaloFailTimeout = setTimeout(() => {
      svg.classList.add("hidden");
      circle.classList.remove("next-halo-fail");
    }, 660);
  } else if (state === "success_pop") {
    svg.classList.add("hidden");
    void btn.offsetWidth;
    btn.classList.add("next-btn-pop");
  } else {
    svg.classList.add("hidden");
  }
}

function stopRecordingWithPostRoll() {
  if (cardUiState !== "recording") return;
  unlockSfxAudio();
  clearInterval(recTimerInterval);
  clearTimeout(autoStopTimeout);

  cardUiState = "postroll";
  transientStatusMsg = I18N[lang].savingMsg;
  transientStatusSaving = true;
  renderRecorderCard();

  postRollTimeout = setTimeout(() => {
    finalizeClipAndUpload();
  }, Math.round(POST_ROLL_SEC * 1000));
}

async function finalizeClipAndUpload() {
  if (!currentSession) return;
  const { samples, sampleRate } = audioEngine.finalizeRecording();
  const prompt = appConfig.prompts[currentIdx];
  const wavBytes = encodeWavPCM16(samples, sampleRate);
  const peaks = computeWaveformPeaks(samples, WAVE_BARS);
  const qc = computeClientQC(samples, sampleRate);

  const clipObj = {
    clip_id: prompt.id,
    clip_key: prompt.key,
    category: prompt.category,
    text: prompt.text,
    wavBytes,
    peaks,
    qc,
  };

  if (qc.passed) {
    snrRetryCounts[prompt.id] = 0;
    await commitClipUpload(clipObj);
  } else {
    if (!qc.hardFailure) {
      snrRetryCounts[prompt.id] = (snrRetryCounts[prompt.id] || 0) + 1;
    }
    lastAttemptClip = clipObj;
    cardUiState = "failed";
    transientStatusMsg = I18N[lang][qc.failKey] || I18N[lang].errNoisy;
    transientStatusSaving = false;
    renderRecorderCard();
    syncNextHaloAnimation("fail");
    playFeedbackSound("fail");
  }
}

async function commitClipUpload(clipObj) {
  if (!currentSession) return;
  const sessionRef = currentSession;
  pendingUploadClip = clipObj;
  cardUiState = "uploading";
  transientStatusMsg = I18N[lang].uploadingMsg;
  transientStatusSaving = true;
  renderRecorderCard();
  syncNextHaloAnimation("uploading");

  if (uploadAbortController) {
    uploadAbortController.abort();
  }
  const controller = new AbortController();
  uploadAbortController = controller;
  const uploadStartedAt = performance.now();

  try {
    const serverResult = await uploadClipToServer(sessionRef, clipObj, controller.signal);
    if (currentSession !== sessionRef) return;

    // Ensure the Klein Blue progress halo completes a smooth visible sweep
    const elapsed = performance.now() - uploadStartedAt;
    if (elapsed < 380) {
      await new Promise((r) => setTimeout(r, 380 - elapsed));
    }
    if (currentSession !== sessionRef) return;

    clipObj.qc = { ...clipObj.qc, ...serverResult.qc };
    sessionRef.clips[clipObj.clip_id] = clipObj;
    pendingUploadClip = null;
    lastAttemptClip = null;
    transientStatusMsg = "";
    transientStatusSaving = false;
    cardUiState = "review";
    saveSessionToLocalStorage();
    renderRecorderCard();
    syncNextHaloAnimation("success_pop");
    playFeedbackSound("success");
  } catch (err) {
    if (currentSession !== sessionRef || (err && err.name === "AbortError")) return;
    cardUiState = "upload_error";
    transientStatusMsg = I18N[lang].errNetwork;
    transientStatusSaving = false;
    renderRecorderCard();
    syncNextHaloAnimation("fail");
    playFeedbackSound("fail");
  } finally {
    if (uploadAbortController === controller) {
      uploadAbortController = null;
    }
  }
}

async function forceKeepBorderlineClip() {
  if (!lastAttemptClip) return;
  stopAnyPlayback();
  const clip = lastAttemptClip;
  clip.qc.passed = true;
  clip.qc.failKey = null;
  await commitClipUpload(clip);
}

async function retryPendingUpload() {
  if (!pendingUploadClip) return;
  await commitClipUpload(pendingUploadClip);
}

// ==================== PLAYBACK & WAVEFORM ====================
function stopAnyPlayback() {
  if (playbackRafId) {
    cancelAnimationFrame(playbackRafId);
    playbackRafId = null;
  }
  if (activePlaybackAudio) {
    activePlaybackAudio.onended = null;
    activePlaybackAudio.onerror = null;
    activePlaybackAudio.pause();
    activePlaybackAudio.currentTime = 0;
    activePlaybackAudio = null;
  }
  if (activePlaybackUrl) {
    URL.revokeObjectURL(activePlaybackUrl);
    activePlaybackUrl = null;
  }
  playbackProgress = -1;
  syncCenterActionIcons();
  drawWaveformCanvas();
}

function getReviewableClipForCurrentCard() {
  if (!currentSession || !appConfig.prompts[currentIdx]) return null;
  const prompt = appConfig.prompts[currentIdx];
  if (cardUiState === "failed" && lastAttemptClip) return lastAttemptClip;
  if (cardUiState === "upload_error" && pendingUploadClip) return pendingUploadClip;
  return currentSession.clips[prompt.id] || null;
}

async function togglePlayCurrentClip() {
  if (activePlaybackAudio) {
    stopAnyPlayback();
    return;
  }
  const clip = getReviewableClipForCurrentCard();
  if (!clip) return;
  if (!clip.wavBytes) {
    await ensureClipAudioLoaded(clip);
    drawWaveformCanvas();
  }
  if (!clip.wavBytes) return;

  const blob = new Blob([clip.wavBytes], { type: "audio/wav" });
  const url = URL.createObjectURL(blob);
  activePlaybackUrl = url;
  const audio = new Audio(url);
  activePlaybackAudio = audio;
  playbackProgress = 0;
  syncCenterActionIcons();

  const totalDur = Math.max(0.1, clip.qc.duration_sec || 1.0);
  const tick = () => {
    if (!activePlaybackAudio) return;
    const dur = audio.duration && isFinite(audio.duration) ? audio.duration : totalDur;
    playbackProgress = Math.min(1, audio.currentTime / Math.max(0.05, dur));
    $("timer-readout").textContent = fmtSec(audio.currentTime);
    drawWaveformCanvas();
    playbackRafId = requestAnimationFrame(tick);
  };

  audio.onended = () => {
    stopAnyPlayback();
    $("timer-readout").textContent = fmtSec(clip.qc.duration_sec);
  };
  audio.onerror = () => {
    stopAnyPlayback();
    $("timer-readout").textContent = fmtSec(clip.qc.duration_sec);
  };

  try {
    await audio.play();
    playbackRafId = requestAnimationFrame(tick);
  } catch (_) {
    stopAnyPlayback();
  }
}

async function discardOrRetryCurrent() {
  if (!currentSession) return;
  stopAnyPlayback();
  const prompt = appConfig.prompts[currentIdx];
  if (cardUiState === "review" && currentSession.clips[prompt.id]) {
    try {
      await deleteClipFromServer(currentSession, prompt.id);
    } catch (_) {
      transientStatusMsg = I18N[lang].errNetwork;
      transientStatusSaving = false;
      renderRecorderCard();
      return;
    }
    delete currentSession.clips[prompt.id];
    saveSessionToLocalStorage();
  }
  transientStatusMsg = "";
  transientStatusSaving = false;
  lastAttemptClip = null;
  pendingUploadClip = null;
  cardUiState = "idle";
  renderRecorderCard();
}

function drawWaveformCanvas() {
  const canvas = $("wave-canvas");
  if (!canvas) return;
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;

  const dpr = window.devicePixelRatio || 1;
  const cw = Math.round(rect.width * dpr);
  const ch = Math.round(rect.height * dpr);
  if (canvas.width !== cw || canvas.height !== ch) {
    canvas.width = cw;
    canvas.height = ch;
  }

  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const w = rect.width;
  const h = rect.height;
  const midY = h / 2;
  ctx.clearRect(0, 0, w, h);

  ctx.strokeStyle = "#E4ECFA";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(0, midY);
  ctx.lineTo(w, midY);
  ctx.stroke();

  const gap = w / WAVE_BARS;
  const barW = Math.max(2, gap * 0.56);

  const drawBar = (i, amp, color) => {
    const barH = Math.max(4, amp * (h * 0.8));
    const x = i * gap + (gap - barW) / 2;
    const y = midY - barH / 2;
    ctx.fillStyle = color;
    ctx.beginPath();
    if (ctx.roundRect) ctx.roundRect(x, y, barW, barH, barW / 2);
    else ctx.rect(x, y, barW, barH);
    ctx.fill();
  };

  if (cardUiState === "recording" || cardUiState === "postroll") {
    for (let i = 0; i < WAVE_BARS; i++) {
      if (i < recLivePeaks.length) {
        drawBar(i, recLivePeaks[i], REC_RED);
      } else {
        drawBar(i, 0.05, "#F1D4DA");
      }
    }
    return;
  }

  const clip = getReviewableClipForCurrentCard();
  if (
    clip &&
    (cardUiState === "review" ||
      cardUiState === "failed" ||
      cardUiState === "uploading" ||
      cardUiState === "upload_error")
  ) {
    const peaks = clip.peaks || new Array(WAVE_BARS).fill(0.18);
    const isPlaying = playbackProgress >= 0;
    const playheadX = isPlaying ? playbackProgress * w : -1;

    for (let i = 0; i < WAVE_BARS; i++) {
      const barCenterX = i * gap + gap / 2;
      let color = cardUiState === "failed" ? REC_RED : IKB;
      if (isPlaying) {
        color = barCenterX <= playheadX ? (cardUiState === "failed" ? REC_RED : IKB) : IKB_LIGHT;
      }
      drawBar(i, peaks[i] || 0.06, color);
    }

    if (isPlaying) {
      ctx.strokeStyle = IKB;
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(playheadX, 4);
      ctx.lineTo(playheadX, h - 4);
      ctx.stroke();
    }
    return;
  }

  for (let i = 0; i < WAVE_BARS; i++) {
    drawBar(i, liveMonitorBars[i] || 0.05, IKB_IDLE);
  }
}

// ==================== NAVIGATION & SESSION LIFECYCLE ====================
async function jumpToCard(targetIdx) {
  if (cardUiState === "recording" || cardUiState === "postroll" || cardUiState === "uploading" || isCompletingSession) return;
  if (targetIdx < 0 || targetIdx >= appConfig.prompts.length) return;
  stopAnyPlayback();
  syncNextHaloAnimation("none");
  transientStatusMsg = "";
  transientStatusSaving = false;
  lastAttemptClip = null;
  pendingUploadClip = null;
  currentIdx = targetIdx;

  const prompt = appConfig.prompts[currentIdx];
  const existing = currentSession.clips[prompt.id];
  cardUiState = existing ? "review" : "idle";
  startCueSpotlightIfNeeded();
  renderRecorderCard();

  if (existing && !existing.wavBytes) {
    await ensureClipAudioLoaded(existing);
    if (currentSession && appConfig.prompts[currentIdx] && appConfig.prompts[currentIdx].id === prompt.id) {
      drawWaveformCanvas();
    }
  }
}

function onRightNavTap() {
  if (cardUiState === "recording" || cardUiState === "postroll" || cardUiState === "uploading" || isCompletingSession) return;
  const total = appConfig.prompts.length;
  const doneCount = Object.keys(currentSession.clips).length;

  if (doneCount >= total) {
    completeSession();
    return;
  }
  if (currentIdx < total - 1) {
    jumpToCard(currentIdx + 1);
  } else {
    const missingIdx = appConfig.prompts.findIndex((p) => !currentSession.clips[p.id]);
    if (missingIdx !== -1) {
      jumpToCard(missingIdx);
      transientStatusMsg = I18N[lang].missingHint(appConfig.prompts[missingIdx].id);
      transientStatusSaving = false;
      $("qc-error-text").textContent = transientStatusMsg;
      $("qc-error-text").classList.remove("saving");
    }
  }
}

function syncHeaderMode(isRecorder) {
  $("hdr-brand").classList.toggle("hidden", isRecorder);
  $("btn-quit-session").classList.toggle("hidden", !isRecorder);
}

function renderQuitModalCopy() {
  const t = I18N[lang];
  const recordedCount = currentSession ? Object.keys(currentSession.clips).length : 0;
  const total = appConfig.prompts.length || 20;
  $("quit-modal-title").textContent = t.quitTitle;
  $("quit-modal-desc").textContent = t.quitDesc(recordedCount, total);
  $("btn-quit-cancel").textContent = t.quitCancel;
  $("btn-quit-confirm").textContent = t.quitConfirm;
}

function onTapQuitSession() {
  if (!currentSession || isCompletingSession) return;
  if (cardUiState === "recording" || cardUiState === "postroll") {
    clearInterval(recTimerInterval);
    clearTimeout(autoStopTimeout);
    clearTimeout(postRollTimeout);
    audioEngine.cancelRecording();
    cardUiState = currentSession.clips[appConfig.prompts[currentIdx].id] ? "review" : "idle";
    renderRecorderCard();
  }
  stopAnyPlayback();
  renderQuitModalCopy();
  $("quit-confirm-modal").classList.remove("hidden");
}

function closeQuitModal() {
  $("quit-confirm-modal").classList.add("hidden");
}

async function confirmAbortSession() {
  closeQuitModal();
  stopAnyPlayback();
  cancelCueSpotlight();
  syncNextHaloAnimation("none");
  clearInterval(recTimerInterval);
  clearTimeout(autoStopTimeout);
  clearTimeout(postRollTimeout);

  if (uploadAbortController) {
    uploadAbortController.abort();
    uploadAbortController = null;
  }
  audioEngine.teardown();

  const sid = currentSession ? currentSession.session_id : null;
  const tok = currentSession ? currentSession.upload_token : null;

  currentSession = null;
  currentIdx = 0;
  lastRenderedIdx = -1;
  cardUiState = "idle";
  lastAttemptClip = null;
  pendingUploadClip = null;
  transientStatusMsg = "";
  snrRetryCounts = {};
  clearSessionLocalStorage();

  syncHeaderMode(false);
  $("bt-pill").classList.add("hidden");
  $("screen-complete").classList.add("hidden");
  $("screen-recorder").classList.add("hidden");
  $("screen-welcome").classList.remove("hidden");

  try {
    await deleteSessionFromServer(sid, tok);
  } catch (_) {}
  await refreshResumeBanner();
}

async function startNewSession() {
  const t = I18N[lang];
  const errEl = $("s1-error");
  if (!$("chk-consent").checked) {
    errEl.textContent = t.errConsent;
    errEl.classList.remove("hidden");
    return;
  }
  if (!appConfig.prompts.length) {
    try {
      await fetchConfig();
    } catch (_) {
      errEl.textContent = t.errNetwork;
      errEl.classList.remove("hidden");
      return;
    }
  }
  errEl.classList.add("hidden");
  unlockSfxAudio();

  const startBtn = $("btn-start-session");
  startBtn.disabled = true;
  startBtn.textContent = t.btnStarting;

  try {
    const micInfo = await audioEngine.init();
    const typedName = ($("inp-name").value || "").trim();
    const resolvedName = isUsingDefaultName || !typedName ? defaultRandomName : typedName;

    const body = {
      accent: selectedAccent,
      accent_other: selectedAccent === "Other" ? $("inp-accent-other").value.trim() : null,
      gender: selectedGender,
      speaker_name: resolvedName,
      consent: true,
      mode: appConfig.mode || "default",
      access_code: appConfig.access_code_required ? $("inp-access-code").value : null,
      user_agent: navigator.userAgent || "",
      mic_label: micInfo.micLabel,
      browser_sample_rate: micInfo.sampleRate,
      bluetooth_suspected: micInfo.bluetoothSuspected,
    };

    const resp = await fetch("/api/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      audioEngine.teardown();
      if (resp.status === 403) errEl.textContent = t.errAccessCode;
      else if (resp.status === 429) errEl.textContent = t.errRateLimit;
      else errEl.textContent = t.errNetwork;
      errEl.classList.remove("hidden");
      return;
    }

    const created = await resp.json();
    currentSession = {
      session_id: created.session_id,
      upload_token: created.upload_token,
      folder_name: created.folder_name,
      speaker: { accent: body.accent, gender: body.gender, name: body.speaker_name || "anon" },
      client: {
        mic_label: micInfo.micLabel,
        browser_sample_rate: micInfo.sampleRate,
        bluetooth_suspected: micInfo.bluetoothSuspected,
      },
      clips: {},
    };

    currentIdx = 0;
    lastRenderedIdx = -1;
    cardUiState = "idle";
    snrRetryCounts = {};
    transientStatusMsg = "";
    saveSessionToLocalStorage();

    syncHeaderMode(true);
    refreshBtIndicator();
    $("screen-welcome").classList.add("hidden");
    $("screen-complete").classList.add("hidden");
    $("screen-recorder").classList.remove("hidden");
    renderRecorderCard();
  } catch (_) {
    audioEngine.teardown();
    errEl.textContent = t.errMicDenied;
    errEl.classList.remove("hidden");
  } finally {
    startBtn.disabled = false;
    startBtn.textContent = I18N[lang].btnStart;
  }
}

async function resumeExistingSession() {
  const saved = readSavedSession();
  if (!saved) return;
  const t = I18N[lang];
  const errEl = $("s1-error");
  errEl.classList.add("hidden");

  const resumeBtn = $("btn-resume-go");
  resumeBtn.disabled = true;

  try {
    const micInfo = await audioEngine.init();
    const resp = await fetch(`/api/sessions/${encodeURIComponent(saved.session_id)}`, {
      headers: { Authorization: `Bearer ${saved.upload_token}` },
    });
    if (!resp.ok) {
      audioEngine.teardown();
      if (resp.status === 404 || resp.status === 401 || resp.status === 403) {
        clearSessionLocalStorage();
      }
      await refreshResumeBanner();
      return;
    }
    const serverState = await resp.json();
    const validIds = new Set(appConfig.prompts.map((p) => p.id));
    const clips = {};
    for (const [clipId, clipMeta] of Object.entries(serverState.clips || {})) {
      if (!validIds.has(clipId)) continue;
      clips[clipId] = {
        clip_id: clipId,
        clip_key: clipMeta.clip_key,
        category: clipMeta.category,
        text: clipMeta.text,
        wavBytes: null,
        peaks: new Array(WAVE_BARS).fill(0.24),
        qc: clipMeta.qc || { duration_sec: 1.5, passed: true },
      };
    }

    currentSession = {
      session_id: saved.session_id,
      upload_token: saved.upload_token,
      folder_name: serverState.folder_name,
      speaker: serverState.speaker,
      client: {
        mic_label: micInfo.micLabel,
        browser_sample_rate: micInfo.sampleRate,
        bluetooth_suspected: micInfo.bluetoothSuspected,
      },
      clips,
    };

    fetch(`/api/sessions/${encodeURIComponent(saved.session_id)}/client`, {
      method: "PATCH",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${saved.upload_token}`,
      },
      body: JSON.stringify({
        mic_label: micInfo.micLabel,
        browser_sample_rate: micInfo.sampleRate,
        bluetooth_suspected: micInfo.bluetoothSuspected,
      }),
    }).catch(() => {});

    const firstMissing = appConfig.prompts.findIndex((p) => !currentSession.clips[p.id]);
    currentIdx = firstMissing >= 0 ? firstMissing : 0;
    lastRenderedIdx = -1;
    cardUiState = currentSession.clips[appConfig.prompts[currentIdx].id] ? "review" : "idle";

    syncHeaderMode(true);
    refreshBtIndicator();
    $("screen-welcome").classList.add("hidden");
    $("screen-complete").classList.add("hidden");
    $("screen-recorder").classList.remove("hidden");
    startCueSpotlightIfNeeded();
    renderRecorderCard();
  } catch (_) {
    audioEngine.teardown();
    errEl.textContent = t.errMicDenied;
    errEl.classList.remove("hidden");
  } finally {
    resumeBtn.disabled = false;
  }
}

async function discardSavedSession() {
  const resetBtn = $("btn-resume-new");
  resetBtn.disabled = true;
  try {
    const saved = readSavedSession();
    clearSessionLocalStorage();
    if (saved) {
      try {
        await deleteSessionFromServer(saved.session_id, saved.upload_token);
      } catch (_) {}
    }
    await refreshResumeBanner();
  } finally {
    resetBtn.disabled = false;
  }
}

async function completeSession() {
  if (!currentSession || isCompletingSession) return;
  stopAnyPlayback();
  cancelCueSpotlight();
  isCompletingSession = true;
  transientStatusMsg = I18N[lang].savingMsg;
  transientStatusSaving = true;
  renderRecorderCard();

  try {
    const resp = await fetch(`/api/sessions/${encodeURIComponent(currentSession.session_id)}/complete`, {
      method: "POST",
      headers: { Authorization: `Bearer ${currentSession.upload_token}` },
    });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
  } catch (_) {
    isCompletingSession = false;
    transientStatusMsg = I18N[lang].errNetwork;
    transientStatusSaving = false;
    renderRecorderCard();
    return;
  }

  isCompletingSession = false;
  audioEngine.teardown();
  clearSessionLocalStorage();
  syncHeaderMode(false);
  $("bt-pill").classList.add("hidden");
  $("screen-welcome").classList.add("hidden");
  $("screen-recorder").classList.add("hidden");
  $("screen-complete").classList.remove("hidden");

  renderCompletionScreen();
  launchConfetti($("confetti-canvas"));
}

function applyDefaultNameToInput(regenerate = false) {
  if (regenerate) defaultRandomName = generateRandomNickname();
  const inp = $("inp-name");
  if (!inp) return;
  isUsingDefaultName = true;
  inp.value = defaultRandomName;
  inp.classList.add("default-name");
}

function resetForNextPerson() {
  stopAnyPlayback();
  stopConfetti($("confetti-canvas"));
  cancelCueSpotlight();
  syncNextHaloAnimation("none");
  audioEngine.teardown();
  currentSession = null;
  currentIdx = 0;
  lastRenderedIdx = -1;
  cardUiState = "idle";
  isCompletingSession = false;
  applyDefaultNameToInput(true);
  syncHeaderMode(false);
  $("screen-complete").classList.add("hidden");
  $("screen-recorder").classList.add("hidden");
  $("screen-welcome").classList.remove("hidden");
  refreshResumeBanner();
}

// ==================== UI RENDERING ====================
function syncCenterActionIcons() {
  const isPlaying = Boolean(activePlaybackAudio);
  const playBtn = $("btn-icon-play");
  const playSvg = $("icon-play-svg");
  if (playBtn && playSvg) {
    playSvg.innerHTML = isPlaying ? SVG_STOP : SVG_PLAY;
    playBtn.className = isPlaying ? "btn-primary action-circle-btn" : "btn-tint action-circle-btn";
  }

  const discBtn = $("btn-icon-discard");
  const discSvg = $("icon-discard-svg");
  if (discBtn && discSvg) {
    discSvg.innerHTML = cardUiState === "failed" ? SVG_REDO : SVG_TRASH;
    discBtn.className = cardUiState === "failed" ? "btn-primary action-circle-btn" : "action-circle-btn danger-outline";
  }
}

function renderRecorderCard() {
  if (!currentSession || !appConfig.prompts.length) return;
  const t = I18N[lang];
  const total = appConfig.prompts.length;
  const prompt = appConfig.prompts[currentIdx];
  const recordedClip = currentSession.clips[prompt.id];
  const doneCount = Object.keys(currentSession.clips).length;
  const navLocked =
    cardUiState === "recording" || cardUiState === "postroll" || cardUiState === "uploading" || isCompletingSession;

  $("prog-step").textContent = `${prompt.id} / ${total}`;

  const isNewCard = lastRenderedIdx !== currentIdx;
  if (isNewCard) {
    lastRenderedIdx = currentIdx;
    const stage = $("prompt-stage");
    stage.classList.remove("card-step-anim");
    void stage.offsetWidth;
    stage.classList.add("card-step-anim");
  }

  const rail = $("pill-rail");
  rail.innerHTML = "";
  appConfig.prompts.forEach((p, idx) => {
    const isCurrent = idx === currentIdx;
    const isDone = Boolean(currentSession.clips[p.id]);
    const pill = document.createElement("button");
    pill.type = "button";
    pill.disabled = navLocked;
    pill.onclick = () => jumpToCard(idx);
    pill.className = `step-pill${isCurrent ? " current" : isDone ? " done" : ""}`;
    pill.textContent = isDone && !isCurrent ? "✓" : String(Number(p.id));
    rail.appendChild(pill);
    if (isCurrent) {
      requestAnimationFrame(() => pill.scrollIntoView({ behavior: "smooth", inline: "center", block: "nearest" }));
    }
  });

  const cueText = lang === "zh" ? prompt.cue_zh : prompt.cue_en;
  const cuePill = $("card-cue-pill");
  if (cueText) {
    cuePill.textContent = cueText;
    if (prompt.cue_kind === "repeat") {
      cuePill.className = "cue-repeat";
    } else if (prompt.cue_kind === "contrast") {
      if (isNewCard && isCueSpotlightActive) {
        cuePill.className = "cue-contrast";
        void cuePill.offsetWidth;
      }
      cuePill.className = `cue-contrast${isCueSpotlightActive ? " cue-blink-contrast" : ""}`;
    } else {
      if (isNewCard && isCueSpotlightActive) {
        cuePill.className = "cue-tone";
        void cuePill.offsetWidth;
      }
      cuePill.className = `cue-tone${isCueSpotlightActive ? " cue-blink-tone" : ""}`;
    }
    cuePill.classList.remove("hidden");
  } else {
    cuePill.classList.add("hidden");
  }

  $("card-prompt-text").textContent = prompt.text;

  const msgEl = $("qc-error-text");
  msgEl.textContent = transientStatusMsg;
  msgEl.classList.toggle("saving", transientStatusSaving);

  const bypassBtn = $("btn-soft-bypass");
  const canBypass =
    cardUiState === "failed" &&
    lastAttemptClip &&
    !lastAttemptClip.qc.hardFailure &&
    (snrRetryCounts[prompt.id] || 0) >= 2;
  bypassBtn.textContent = t.softBypass;
  bypassBtn.classList.toggle("hidden", !canBypass);

  const retryBtn = $("btn-retry-upload");
  retryBtn.textContent = t.retryUpload;
  retryBtn.classList.toggle("hidden", cardUiState !== "upload_error");

  const nextBtn = $("btn-next-card");
  const nextContent = $("right-nav-content");
  const currentPassed = Boolean(recordedClip) && cardUiState === "review";

  if (doneCount >= total && currentPassed) {
    nextBtn.disabled = navLocked;
    nextBtn.className = "btn-primary nav-next-pill";
    nextContent.innerHTML = `${SVG_CHECK}<span>${t.submitShort}</span>`;
  } else if (currentPassed) {
    nextBtn.disabled = navLocked;
    nextBtn.className = "btn-primary nav-next-circle nav-next-active-shadow";
    nextContent.innerHTML = SVG_NEXT;
  } else {
    nextBtn.disabled = true;
    nextBtn.className = "nav-next-muted nav-next-circle";
    nextContent.innerHTML = SVG_NEXT;
  }

  const recordWrap = $("center-record-wrap");
  const reviewWrap = $("center-review-wrap");
  const micBtn = $("btn-main-mic");
  const outerRing = $("mic-outer-ring");
  const innerShape = $("mic-inner-shape");

  if (cardUiState === "idle" || cardUiState === "recording" || cardUiState === "postroll" || cardUiState === "uploading") {
    recordWrap.classList.remove("hidden");
    reviewWrap.classList.add("hidden");
    micBtn.classList.remove("mic-ready-pop");

    const isRec = cardUiState === "recording" || cardUiState === "postroll";
    const isWaitingCue = cardUiState === "idle" && isCueSpotlightActive;
    const isBusy = cardUiState === "postroll" || cardUiState === "uploading";

    if (isWaitingCue || isBusy) {
      outerRing.className = "mic-ring waiting";
      innerShape.className = "mic-inner waiting";
      micBtn.disabled = true;
    } else if (isRec) {
      outerRing.className = "mic-ring recording rec-pulse";
      innerShape.className = "mic-inner recording";
      micBtn.disabled = false;
    } else {
      outerRing.className = "mic-ring";
      innerShape.className = "mic-inner";
      micBtn.disabled = false;
      if (triggerMicReadyPop) {
        triggerMicReadyPop = false;
        void micBtn.offsetWidth;
        micBtn.classList.add("mic-ready-pop");
      }
    }
    if (cardUiState === "idle") $("timer-readout").textContent = "0:00.0";
  } else {
    recordWrap.classList.add("hidden");
    reviewWrap.classList.remove("hidden");
    const c = getReviewableClipForCurrentCard();
    if (c && !activePlaybackAudio) $("timer-readout").textContent = fmtSec(c.qc.duration_sec);
    syncCenterActionIcons();
  }

  requestAnimationFrame(drawWaveformCanvas);
}

function renderWelcomeControls() {
  const t = I18N[lang];
  const accGroup = $("accent-group");
  accGroup.innerHTML = "";
  t.accents.forEach((item) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `${item.val === selectedAccent ? "btn-primary" : "btn-outline"} chip-btn`;
    btn.textContent = item.label;
    btn.onclick = () => {
      selectedAccent = item.val;
      renderWelcomeControls();
    };
    accGroup.appendChild(btn);
  });

  const otherInp = $("inp-accent-other");
  otherInp.placeholder = t.accentOtherPh;
  otherInp.classList.toggle("hidden", selectedAccent !== "Other");

  const genGroup = $("gender-group");
  genGroup.innerHTML = "";
  t.genders.forEach((item) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `${item.val === selectedGender ? "btn-primary" : "btn-outline"} chip-btn`;
    btn.textContent = item.label;
    btn.onclick = () => {
      selectedGender = item.val;
      renderWelcomeControls();
    };
    genGroup.appendChild(btn);
  });
}

function renderCompletionScreen() {
  const t = I18N[lang];
  const total = appConfig.prompts.length || 20;
  $("s3-title").textContent = t.s3Title;
  $("s3-desc").textContent = t.s3Desc(total);
  $("btn-another-person").textContent = t.btnAnother;
}

function refreshBtIndicator() {
  const pill = $("bt-pill");
  const show = Boolean(currentSession && currentSession.client.bluetooth_suspected);
  pill.textContent = I18N[lang].btPill;
  pill.classList.toggle("hidden", !show);
}

function applyI18n() {
  const t = I18N[lang];
  document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";

  $("lang-btn-en").classList.toggle("active", lang === "en");
  $("lang-btn-zh").classList.toggle("active", lang === "zh");

  $("webview-title").textContent = t.webviewTitle;
  $("webview-desc").textContent = t.webviewDesc;
  $("env-tags").textContent = t.envTags;
  $("lbl-accent").textContent = t.lblAccent;
  $("lbl-gender").textContent = t.lblGender;
  $("lbl-name").textContent = t.lblName;
  $("inp-name").placeholder = t.namePh;
  $("lbl-access-code").textContent = t.lblAccessCode;
  $("inp-access-code").placeholder = t.accessCodePh;
  $("lbl-consent").textContent = t.lblConsent;
  $("btn-start-session").textContent = t.btnStart;

  renderQuitModalCopy();
  renderWelcomeControls();
  refreshBtIndicator();

  if (currentSession) {
    if (!$("screen-recorder").classList.contains("hidden")) renderRecorderCard();
    if (!$("screen-complete").classList.contains("hidden")) renderCompletionScreen();
  }
}

// ==================== BOOTSTRAP ====================
function bindEvents() {
  $("lang-btn-en").onclick = () => {
    lang = "en";
    applyI18n();
    refreshResumeBanner();
  };
  $("lang-btn-zh").onclick = () => {
    lang = "zh";
    applyI18n();
    refreshResumeBanner();
  };

  $("btn-start-session").onclick = startNewSession;
  $("btn-resume-go").onclick = resumeExistingSession;
  $("btn-resume-new").onclick = discardSavedSession;

  $("btn-quit-session").onclick = onTapQuitSession;
  $("btn-quit-cancel").onclick = closeQuitModal;
  $("btn-quit-confirm").onclick = confirmAbortSession;
  $("quit-confirm-modal").onclick = (evt) => {
    if (evt.target === $("quit-confirm-modal")) closeQuitModal();
  };

  const nameInp = $("inp-name");
  nameInp.addEventListener("focus", () => {
    if (isUsingDefaultName) {
      nameInp.value = "";
      isUsingDefaultName = false;
    }
    nameInp.classList.remove("default-name");
  });
  nameInp.addEventListener("input", () => {
    isUsingDefaultName = false;
    nameInp.classList.remove("default-name");
  });
  nameInp.addEventListener("blur", () => {
    if (!nameInp.value.trim()) {
      applyDefaultNameToInput(false);
    } else {
      isUsingDefaultName = false;
      nameInp.classList.remove("default-name");
    }
  });

  $("btn-next-card").onclick = onRightNavTap;
  $("btn-main-mic").onclick = onMainMicTap;
  $("btn-icon-play").onclick = togglePlayCurrentClip;
  $("btn-icon-discard").onclick = discardOrRetryCurrent;
  $("btn-soft-bypass").onclick = forceKeepBorderlineClip;
  $("btn-retry-upload").onclick = retryPendingUpload;
  $("wave-canvas").onclick = () => {
    if (cardUiState === "review" || cardUiState === "failed" || cardUiState === "upload_error") {
      togglePlayCurrentClip();
    }
  };

  $("btn-celebrate-badge").onclick = () => launchConfetti($("confetti-canvas"));
  $("btn-another-person").onclick = resetForNextPerson;

  window.addEventListener("resize", () => {
    if (currentSession && !$("screen-recorder").classList.contains("hidden")) {
      drawWaveformCanvas();
    }
  });
}

async function init() {
  checkWebViewGuard();
  bindEvents();
  applyDefaultNameToInput(false);
  applyI18n();
  try {
    await fetchConfig();
  } catch (_) {}
  applyI18n();
  await refreshResumeBanner();
}

init();
