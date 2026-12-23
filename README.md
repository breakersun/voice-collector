# OK, BDX Wake-Word Remote Audio Collector

Mobile-first remote audio collector for **"OK, BDX"** wake-word and command speech corpus collection.

## Key Capabilities

- **ML-grade raw PCM capture**: Uncompressed 16-bit signed linear PCM mono RIFF WAVE at hardware native sample rate (`>= 16 kHz`, typically `48 kHz`) via `AudioWorkletNode` (with `ScriptProcessorNode` fallback), all browser DSP disabled (`echoCancellation`, `noiseSuppression`, `autoGainControl` = `false`), plus `0.35s` pre-roll + `0.50s` post-roll padding.
- **Minimalist portrait UI**: International Klein Blue (`#002FA7`) × Pure White (`#FFFFFF`), `EN / 中文` switcher, `3×2` accent picker (`US / UK / IN / MX / CN / Other`), 20-clip corpus (`10` wake + `5` continuous commands + `5` confusable hard negatives), live waveform playback with sweeping playhead, pure icon controls, free card jump rail, mid-session drop/abort confirmation, and confetti completion celebration.
- **Authoritative acoustic QC**: Client (`<50 ms`) and server (`numpy` FFT) metrics including `rms_p10` noise-floor SNR, clipping ratio, duration bounds, and `4–8 kHz` narrowband Bluetooth HFP rolloff detection.
- **Password-protected Admin Dashboard (`/admin`)**: KPI summary, inline WAV playback, exclude/restore clip, delete session, and one-click `manifest.csv` + streaming `export.zip`.
- **Dual storage backend**: Local atomic filesystem (`STORAGE_BACKEND=local`) or Google Cloud Storage (`STORAGE_BACKEND=gcs`).

## Quick Local Run

```bash
pip install -r requirements.txt
ADMIN_TOKEN=your-password uvicorn app.main:app --host 127.0.0.1 --port 8080
```

- Participant app: `http://localhost:8080/`
- Admin dashboard: `http://localhost:8080/admin`

## Running Tests

```bash
pytest -v
```
