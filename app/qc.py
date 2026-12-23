from __future__ import annotations

import math
from typing import Any

import numpy as np

from app.wav_utils import ParsedWav


CLIP_THRESHOLD = 26000.0 / 32768.0  # 0.79345703125
FRAME_DURATION_SEC = 0.020


def compute_acoustic_qc(wav: ParsedWav) -> dict[str, Any]:
    """Compute authoritative server-side acoustic quality metrics."""
    samples = wav.samples
    sr = wav.sample_rate
    duration_sec = wav.duration_sec

    abs_samples = np.abs(samples)
    peak = float(np.max(abs_samples)) if samples.size else 0.0
    clip_percent = float(np.mean(abs_samples >= CLIP_THRESHOLD) * 100.0) if samples.size else 0.0

    frame_len = max(1, int(round(sr * FRAME_DURATION_SEC)))
    num_frames = samples.size // frame_len
    if num_frames > 0:
        frames = samples[: num_frames * frame_len].reshape(num_frames, frame_len)
        frame_rms = np.sqrt(np.mean(frames * frames, axis=1, dtype=np.float64))
    else:
        frame_rms = np.array(
            [float(np.sqrt(np.mean(samples * samples, dtype=np.float64))) if samples.size else 0.0],
            dtype=np.float64,
        )

    active_rms_p95 = float(np.percentile(frame_rms, 95))
    noise_rms_p10 = float(np.percentile(frame_rms, 10))
    noise_rms_p20 = float(np.percentile(frame_rms, 20))
    snr_db = float(20.0 * math.log10(max(active_rms_p95, 1e-9) / max(noise_rms_p10, 1e-6)))

    hf_ratio, spectral_cutoff_hz = _compute_high_freq_band_metrics(
        samples, sr, frame_len, frame_rms, active_rms_p95, noise_rms_p10
    )
    narrowband_suspected = bool(
        sr >= 16000
        and active_rms_p95 >= 0.005
        and (hf_ratio < 0.001 or spectral_cutoff_hz < 4200.0)
    )

    warnings: list[str] = []
    if duration_sec < 0.60:
        warnings.append("too_short")
    if peak < 0.015 or active_rms_p95 < 0.005:
        warnings.append("too_quiet")
    if clip_percent > 0.05:
        warnings.append("clipped")
    if snr_db < 10.0:
        warnings.append("noisy")

    passed = len(warnings) == 0
    if narrowband_suspected:
        warnings.append("narrowband_suspected")

    return {
        "sample_rate": int(sr),
        "duration_sec": round(duration_sec, 3),
        "peak": round(peak, 4),
        "active_rms_p95": round(active_rms_p95, 5),
        "noise_rms_p10": round(noise_rms_p10, 5),
        "noise_rms_p20": round(noise_rms_p20, 5),
        "snr_db": round(snr_db, 2),
        "clip_percent": round(clip_percent, 4),
        "hf_4_8khz_ratio": round(hf_ratio, 6),
        "spectral_cutoff_hz": round(spectral_cutoff_hz, 1),
        "narrowband_suspected": narrowband_suspected,
        "passed": passed,
        "warnings": warnings,
    }


def _compute_high_freq_band_metrics(
    samples: np.ndarray,
    sr: int,
    frame_len: int,
    frame_rms: np.ndarray,
    active_rms_p95: float,
    noise_rms_p10: float,
) -> tuple[float, float]:
    if samples.size < 256 or sr < 16000:
        return 0.0, 0.0

    threshold = max(noise_rms_p10 * 2.0, active_rms_p95 * 0.25, 0.003)
    active_indices = np.where(frame_rms >= threshold)[0]
    if active_indices.size == 0:
        top_k = max(1, int(math.ceil(frame_rms.size * 0.3)))
        active_indices = np.argsort(frame_rms)[-top_k:]

    n_fft = 2048 if sr >= 32000 else 1024
    window = np.hanning(n_fft).astype(np.float64)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    power_acc = np.zeros_like(freqs, dtype=np.float64)

    for idx in active_indices:
        center = int(idx * frame_len + frame_len // 2)
        start = max(0, min(max(0, samples.size - n_fft), center - n_fft // 2))
        seg = samples[start : start + n_fft].astype(np.float64)
        if seg.size < n_fft:
            seg = np.pad(seg, (0, n_fft - seg.size))
        spec = np.fft.rfft(seg * window)
        power_acc += spec.real * spec.real + spec.imag * spec.imag

    mid_mask = (freqs >= 300.0) & (freqs < 4000.0)
    hf_mask = (freqs >= 4000.0) & (freqs <= 8000.0)
    e_mid = float(np.sum(power_acc[mid_mask]))
    e_hf = float(np.sum(power_acc[hf_mask]))
    hf_ratio = e_hf / max(e_mid, 1e-9)

    band_mask = (freqs >= 300.0) & (freqs <= 8000.0)
    band_freqs = freqs[band_mask]
    band_power = power_acc[band_mask]
    total_band = float(np.sum(band_power))
    if total_band <= 1e-12:
        cutoff_hz = 0.0
    else:
        cum = np.cumsum(band_power)
        idx_99 = int(np.searchsorted(cum, 0.99 * total_band))
        idx_99 = min(idx_99, band_freqs.size - 1)
        cutoff_hz = float(band_freqs[idx_99])

    return hf_ratio, cutoff_hz
