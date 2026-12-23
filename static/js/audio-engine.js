export const PRE_ROLL_SEC = 0.35;
export const POST_ROLL_SEC = 0.50;

const BLUETOOTH_LABEL_RE = /airpods|bluetooth|hands-free|hfp|sco|buds|headset|\b(?:wh|wf)-/i;

export class AudioCaptureEngine {
  constructor({ onMonitorLevel, onRecordingChunk, onMicInterrupted } = {}) {
    this.onMonitorLevel = onMonitorLevel || (() => {});
    this.onRecordingChunk = onRecordingChunk || (() => {});
    this.onMicInterrupted = onMicInterrupted || (() => {});

    this.stream = null;
    this.audioCtx = null;
    this.sourceNode = null;
    this.captureNode = null;
    this.muteGain = null;

    this.sampleRate = 48000;
    this.micLabel = "";
    this.bluetoothSuspected = false;

    this.preRollRing = null;
    this.preRollWritePos = 0;
    this.preRollFilled = 0;

    this.isCapturing = false;
    this.activeChunks = [];
  }

  /**
   * Must be invoked directly inside a user click gesture (mandatory for iOS Safari).
   * Instantiates and unlocks AudioContext synchronously BEFORE awaiting getUserMedia.
   */
  async init() {
    this.teardown();

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error("getUserMedia unavailable");
    }

    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) {
      throw new Error("Web Audio API unavailable");
    }

    // Unlock AudioContext synchronously within transient user gesture
    const audioCtx = new AudioCtx();
    const initialResumePromise =
      audioCtx.state === "suspended" ? audioCtx.resume().catch(() => {}) : Promise.resolve();
    this.audioCtx = audioCtx;

    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: false,
          noiseSuppression: false,
          autoGainControl: false,
          channelCount: 1,
          sampleRate: { ideal: 48000 },
        },
        video: false,
      });
    } catch (err) {
      this.teardown();
      throw err;
    }

    await initialResumePromise;
    if (audioCtx.state === "suspended") {
      await audioCtx.resume();
    }

    this.stream = stream;
    this.sampleRate = Math.round(audioCtx.sampleRate || 48000);

    const track = stream.getAudioTracks()[0];
    if (track) {
      track.onended = () => {
        if (this.stream === stream) {
          this.onMicInterrupted();
        }
      };
    }

    const settings = track && track.getSettings ? track.getSettings() : {};
    this.micLabel = (track && track.label) || "";
    const reportedSr = settings.sampleRate || this.sampleRate;
    this.bluetoothSuspected = Boolean(
      BLUETOOTH_LABEL_RE.test(this.micLabel) || reportedSr < 16000
    );

    this._initPreRollBuffer(this.sampleRate);

    const source = audioCtx.createMediaStreamSource(stream);
    this.sourceNode = source;

    const mute = audioCtx.createGain();
    mute.gain.value = 0;
    this.muteGain = mute;

    let workletReady = false;
    if (audioCtx.audioWorklet && typeof AudioWorkletNode !== "undefined") {
      try {
        await audioCtx.audioWorklet.addModule("/static/js/pcm-worklet.js");
        const workletNode = new AudioWorkletNode(audioCtx, "pcm-capture-processor", {
          numberOfInputs: 1,
          numberOfOutputs: 1,
          channelCount: 1,
        });
        workletNode.port.onmessage = (evt) => {
          if (evt.data instanceof Float32Array) {
            this._ingestChunk(evt.data);
          }
        };
        source.connect(workletNode);
        workletNode.connect(mute);
        mute.connect(audioCtx.destination);
        this.captureNode = workletNode;
        workletReady = true;
      } catch (_) {
        workletReady = false;
      }
    }

    if (!workletReady) {
      const processor = audioCtx.createScriptProcessor(2048, 1, 1);
      processor.onaudioprocess = (evt) => {
        const input = evt.inputBuffer.getChannelData(0);
        this._ingestChunk(new Float32Array(input));
      };
      source.connect(processor);
      processor.connect(mute);
      mute.connect(audioCtx.destination);
      this.captureNode = processor;
    }

    // Re-sync sampleRate if AVAudioSession adjusted hardware rate upon stream attach
    const finalSr = Math.round(audioCtx.sampleRate || this.sampleRate);
    if (finalSr !== this.sampleRate) {
      this.sampleRate = finalSr;
      this._initPreRollBuffer(this.sampleRate);
    }

    return {
      micLabel: this.micLabel,
      sampleRate: this.sampleRate,
      bluetoothSuspected: this.bluetoothSuspected,
    };
  }

  _initPreRollBuffer(sr) {
    const cap = Math.max(1, Math.round(sr * PRE_ROLL_SEC));
    this.preRollRing = new Float32Array(cap);
    this.preRollWritePos = 0;
    this.preRollFilled = 0;
  }

  _resetPreRollBuffer() {
    this.preRollWritePos = 0;
    this.preRollFilled = 0;
  }

  _ingestChunk(chunk) {
    let sumSq = 0;
    let peak = 0;
    for (let i = 0; i < chunk.length; i++) {
      const a = Math.abs(chunk[i]);
      sumSq += a * a;
      if (a > peak) peak = a;
    }
    const rms = Math.sqrt(sumSq / Math.max(1, chunk.length));
    const visLevel = Math.max(0.04, Math.min(0.98, rms * 2.6 + peak * 0.35));

    if (this.isCapturing) {
      this.activeChunks.push(chunk);
      this.onRecordingChunk(visLevel);
    } else if (this.preRollRing) {
      const cap = this.preRollRing.length;
      for (let i = 0; i < chunk.length; i++) {
        this.preRollRing[this.preRollWritePos] = chunk[i];
        this.preRollWritePos = (this.preRollWritePos + 1) % cap;
        if (this.preRollFilled < cap) this.preRollFilled++;
      }
    }

    this.onMonitorLevel(visLevel);
  }

  _extractPreRollSnapshot() {
    if (!this.preRollRing || this.preRollFilled === 0) {
      return new Float32Array(0);
    }
    const cap = this.preRollRing.length;
    const out = new Float32Array(this.preRollFilled);
    if (this.preRollFilled < cap) {
      out.set(this.preRollRing.subarray(0, this.preRollFilled), 0);
    } else {
      const tailLen = cap - this.preRollWritePos;
      out.set(this.preRollRing.subarray(this.preRollWritePos), 0);
      out.set(this.preRollRing.subarray(0, this.preRollWritePos), tailLen);
    }
    return out;
  }

  startRecording() {
    if (this.audioCtx && this.audioCtx.state === "suspended") {
      this.audioCtx.resume().catch(() => {});
    }
    const preRoll = this._extractPreRollSnapshot();
    this._resetPreRollBuffer();
    this.activeChunks = preRoll.length > 0 ? [preRoll] : [];
    this.isCapturing = true;
  }

  cancelRecording() {
    this.isCapturing = false;
    this.activeChunks = [];
    this._resetPreRollBuffer();
  }

  finalizeRecording() {
    this.isCapturing = false;
    const chunks = this.activeChunks;
    this.activeChunks = [];
    this._resetPreRollBuffer();

    let totalLen = 0;
    for (const c of chunks) totalLen += c.length;
    const merged = new Float32Array(totalLen);
    let offset = 0;
    for (const c of chunks) {
      merged.set(c, offset);
      offset += c.length;
    }
    return {
      samples: merged,
      sampleRate: this.sampleRate,
    };
  }

  teardown() {
    this.isCapturing = false;
    this.activeChunks = [];
    this.preRollRing = null;
    this.preRollWritePos = 0;
    this.preRollFilled = 0;

    if (this.captureNode) {
      try {
        this.captureNode.disconnect();
      } catch (_) {}
      this.captureNode = null;
    }
    if (this.sourceNode) {
      try {
        this.sourceNode.disconnect();
      } catch (_) {}
      this.sourceNode = null;
    }
    if (this.muteGain) {
      try {
        this.muteGain.disconnect();
      } catch (_) {}
      this.muteGain = null;
    }
    if (this.stream) {
      const s = this.stream;
      this.stream = null;
      s.getTracks().forEach((tr) => {
        tr.onended = null;
        tr.stop();
      });
    }
    if (this.audioCtx) {
      this.audioCtx.close().catch(() => {});
      this.audioCtx = null;
    }
  }
}
