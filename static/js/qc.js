const CLIP_THRESHOLD = 26000 / 32768; // 0.79345703125

function linearPercentile(sortedArr, p) {
  if (!sortedArr.length) return 0;
  if (sortedArr.length === 1) return sortedArr[0];
  const pos = (p / 100) * (sortedArr.length - 1);
  const lower = Math.floor(pos);
  const upper = Math.ceil(pos);
  if (lower === upper) return sortedArr[lower];
  const weight = pos - lower;
  return sortedArr[lower] * (1 - weight) + sortedArr[upper] * weight;
}

/**
 * Fast client-side acoustic QC (< 50 ms) matching server NumPy thresholds.
 * Uses rms_p10 with linear percentile interpolation; only borderline SNR (errNoisy) allows soft bypass.
 */
export function computeClientQC(samples, sampleRate) {
  const durationSec = samples.length / Math.max(1, sampleRate);
  let peak = 0;
  let clippedCount = 0;

  for (let i = 0; i < samples.length; i++) {
    const a = Math.abs(samples[i]);
    if (a > peak) peak = a;
    if (a >= CLIP_THRESHOLD) clippedCount++;
  }
  const clipPercent = (clippedCount / Math.max(1, samples.length)) * 100;

  // 20 ms non-overlapping frames
  const frameLen = Math.max(1, Math.round(sampleRate * 0.02));
  const frameRms = [];
  for (let start = 0; start + frameLen <= samples.length; start += frameLen) {
    let sumSq = 0;
    for (let j = 0; j < frameLen; j++) {
      const v = samples[start + j];
      sumSq += v * v;
    }
    frameRms.push(Math.sqrt(sumSq / frameLen));
  }
  if (frameRms.length === 0) {
    if (samples.length > 0) {
      let sumSq = 0;
      for (let i = 0; i < samples.length; i++) sumSq += samples[i] * samples[i];
      frameRms.push(Math.sqrt(sumSq / samples.length));
    } else {
      frameRms.push(0);
    }
  }

  frameRms.sort((a, b) => a - b);

  const activeRmsP95 = linearPercentile(frameRms, 95);
  const noiseRmsP10 = linearPercentile(frameRms, 10);
  const snrDb = 20 * Math.log10(Math.max(activeRmsP95, 1e-9) / Math.max(noiseRmsP10, 1e-6));

  let failKey = null;
  let hardFailure = false;

  if (sampleRate < 16000) {
    failKey = "errLowSr";
    hardFailure = true;
  } else if (durationSec < 0.6) {
    failKey = "errShort";
    hardFailure = true;
  } else if (peak < 0.015 || activeRmsP95 < 0.005) {
    failKey = "errQuiet";
    hardFailure = true;
  } else if (clipPercent > 0.05) {
    failKey = "errClip";
    hardFailure = true;
  } else if (snrDb < 10.0) {
    failKey = "errNoisy";
    hardFailure = false;
  }

  return {
    sample_rate: sampleRate,
    duration_sec: Number(durationSec.toFixed(3)),
    peak: Number(peak.toFixed(4)),
    active_rms_p95: Number(activeRmsP95.toFixed(5)),
    noise_rms_p10: Number(noiseRmsP10.toFixed(5)),
    snr_db: Number(snrDb.toFixed(2)),
    clip_percent: Number(clipPercent.toFixed(4)),
    passed: failKey === null,
    failKey,
    hardFailure,
  };
}
