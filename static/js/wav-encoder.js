/**
 * Encode mono Float32Array PCM samples ([-1.0, 1.0]) into uncompressed
 * 16-bit signed linear PCM RIFF WAVE bytes.
 */
export function encodeWavPCM16(samples, sampleRate) {
  const sr = Math.max(8000, Math.round(Number(sampleRate) || 48000));
  const numSamples = samples.length;
  const buffer = new ArrayBuffer(44 + numSamples * 2);
  const view = new DataView(buffer);

  const writeAscii = (offset, str) => {
    for (let i = 0; i < str.length; i++) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  };

  writeAscii(0, "RIFF");
  view.setUint32(4, 36 + numSamples * 2, true);
  writeAscii(8, "WAVE");
  writeAscii(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // Mono
  view.setUint32(24, sr, true);
  view.setUint32(28, sr * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeAscii(36, "data");
  view.setUint32(40, numSamples * 2, true);

  let offset = 44;
  for (let i = 0; i < numSamples; i++) {
    const raw = Number.isFinite(samples[i]) ? samples[i] : 0;
    const clamped = Math.max(-1, Math.min(1, raw));
    view.setInt16(offset, clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767), true);
    offset += 2;
  }
  return new Uint8Array(buffer);
}

/**
 * Extract normalized peak bars for 64-bar Hi-DPI waveform visualization.
 */
export function computeWaveformPeaks(samples, numBars = 64) {
  const peaks = new Array(numBars).fill(0.05);
  if (!samples || !samples.length) return peaks;
  let globalMax = 0.01;

  for (let b = 0; b < numBars; b++) {
    const start = Math.floor((b * samples.length) / numBars);
    const end = Math.max(start + 1, Math.floor(((b + 1) * samples.length) / numBars));
    let localPeak = 0;
    for (let i = start; i < end && i < samples.length; i++) {
      const a = Math.abs(samples[i]);
      if (a > localPeak) localPeak = a;
    }
    peaks[b] = localPeak;
    if (localPeak > globalMax) globalMax = localPeak;
  }

  const scale = Math.max(globalMax, 0.08);
  return peaks.map((p) => Math.max(0.06, Math.min(1.0, p / scale)));
}

/**
 * Decode 16-bit mono RIFF WAVE bytes back to Float32Array samples (used on resume).
 */
export function decodeWavPCM16(wavBytes) {
  const bytes = wavBytes instanceof Uint8Array ? wavBytes : new Uint8Array(wavBytes);
  if (bytes.byteLength < 44) return { sampleRate: 48000, samples: new Float32Array(0) };

  const magicRiff = String.fromCharCode(bytes[0], bytes[1], bytes[2], bytes[3]);
  const magicWave = String.fromCharCode(bytes[8], bytes[9], bytes[10], bytes[11]);
  if (magicRiff !== "RIFF" || magicWave !== "WAVE") {
    return { sampleRate: 48000, samples: new Float32Array(0) };
  }

  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let sampleRate = 48000;
  let dataStart = 44;
  let dataLen = 0;
  let offset = 12;

  while (offset + 8 <= bytes.byteLength) {
    const id = String.fromCharCode(bytes[offset], bytes[offset + 1], bytes[offset + 2], bytes[offset + 3]);
    const size = view.getUint32(offset + 4, true);
    if (id === "fmt " && size >= 16 && offset + 24 <= bytes.byteLength) {
      const fmt = view.getUint16(offset + 8, true);
      const ch = view.getUint16(offset + 10, true);
      const bits = view.getUint16(offset + 22, true);
      if (fmt !== 1 || ch !== 1 || bits !== 16) {
        return { sampleRate: 48000, samples: new Float32Array(0) };
      }
      sampleRate = view.getUint32(offset + 12, true);
    } else if (id === "data") {
      dataStart = offset + 8;
      dataLen = Math.max(0, Math.min(size, bytes.byteLength - dataStart));
      break;
    }
    offset += 8 + size + (size % 2);
  }

  const count = Math.floor(dataLen / 2);
  const samples = new Float32Array(count);
  for (let i = 0; i < count; i++) {
    samples[i] = view.getInt16(dataStart + i * 2, true) / 32768.0;
  }
  return { sampleRate, samples };
}
