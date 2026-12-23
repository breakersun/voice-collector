from __future__ import annotations

import struct
from dataclasses import dataclass

import numpy as np


class WavValidationError(ValueError):
    """Raised when uploaded audio is not a valid 16-bit mono PCM RIFF WAVE file."""


@dataclass(frozen=True)
class ParsedWav:
    sample_rate: int
    num_channels: int
    bits_per_sample: int
    num_samples: int
    duration_sec: float
    samples: np.ndarray  # float32 in [-1.0, 1.0]


def parse_and_validate_wav(
    data: bytes,
    *,
    min_sample_rate: int = 16000,
    max_sample_rate: int = 192000,
    min_duration_sec: float = 0.40,
    max_duration_sec: float = 12.0,
) -> ParsedWav:
    if not data or len(data) < 44:
        raise WavValidationError("WAV payload is too short or corrupted.")

    if data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise WavValidationError("Invalid WAV header: expected RIFF/WAVE.")

    audio_format: int | None = None
    num_channels: int | None = None
    sample_rate: int | None = None
    byte_rate: int | None = None
    bits_per_sample: int | None = None
    block_align: int | None = None
    pcm_data: bytes | None = None

    offset = 12
    total_len = len(data)
    while offset + 8 <= total_len:
        chunk_id = data[offset : offset + 4]
        chunk_size = struct.unpack_from("<I", data, offset + 4)[0]
        chunk_start = offset + 8
        chunk_end = chunk_start + chunk_size

        if chunk_end > total_len:
            raise WavValidationError(f"Truncated WAV chunk {chunk_id!r}.")

        if chunk_id == b"fmt ":
            if audio_format is not None:
                raise WavValidationError("Duplicate WAV fmt chunk.")
            if chunk_size < 16:
                raise WavValidationError("Invalid WAV fmt chunk size.")
            (
                audio_format,
                num_channels,
                sample_rate,
                byte_rate,
                block_align,
                bits_per_sample,
            ) = struct.unpack_from("<HHIIHH", data, chunk_start)
        elif chunk_id == b"data":
            if pcm_data is not None:
                raise WavValidationError("Duplicate WAV data chunk.")
            pcm_data = data[chunk_start:chunk_end]

        offset = chunk_end + (chunk_size % 2)

    if audio_format is None or num_channels is None or sample_rate is None or bits_per_sample is None:
        raise WavValidationError("Missing WAV fmt chunk.")
    if pcm_data is None or len(pcm_data) == 0:
        raise WavValidationError("Missing or empty WAV data chunk.")

    if audio_format != 1:
        raise WavValidationError(f"Unsupported WAV format {audio_format}; expected uncompressed PCM (1).")
    if num_channels != 1:
        raise WavValidationError(f"Unsupported channel count {num_channels}; expected mono (1).")
    if bits_per_sample != 16:
        raise WavValidationError(f"Unsupported bit depth {bits_per_sample}; expected 16-bit PCM.")
    if block_align != 2:
        raise WavValidationError(f"Unexpected block align {block_align} for 16-bit mono PCM.")
    if byte_rate is not None and byte_rate != sample_rate * block_align:
        raise WavValidationError("Inconsistent WAV byte_rate header.")
    if len(pcm_data) % 2 != 0:
        raise WavValidationError("WAV PCM payload has odd byte length.")

    if sample_rate < min_sample_rate:
        raise WavValidationError(f"Sample rate {sample_rate} Hz is below minimum {min_sample_rate} Hz.")
    if sample_rate > max_sample_rate:
        raise WavValidationError(f"Sample rate {sample_rate} Hz exceeds maximum {max_sample_rate} Hz.")

    num_samples = len(pcm_data) // 2
    duration_sec = num_samples / float(sample_rate)

    if duration_sec < min_duration_sec:
        raise WavValidationError(f"Recording duration {duration_sec:.2f}s is below minimum {min_duration_sec:.2f}s.")
    if duration_sec > max_duration_sec:
        raise WavValidationError(f"Recording duration {duration_sec:.2f}s exceeds maximum {max_duration_sec:.2f}s.")

    int16_samples = np.frombuffer(pcm_data, dtype="<i2")
    float_samples = (int16_samples.astype(np.float32) / 32768.0).clip(-1.0, 1.0)

    return ParsedWav(
        sample_rate=sample_rate,
        num_channels=num_channels,
        bits_per_sample=bits_per_sample,
        num_samples=num_samples,
        duration_sec=duration_sec,
        samples=float_samples,
    )
