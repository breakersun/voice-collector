from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def live_server(tmp_path_factory: pytest.TempPathFactory):
    data_dir = tmp_path_factory.mktemp("e2e_recordings")
    port = _free_port()
    env = os.environ.copy()
    env["DATA_DIR"] = str(data_dir)
    env["ADMIN_TOKEN"] = "e2e-admin-pass"
    env["STORAGE_BACKEND"] = "local"
    env["SESSION_RATE_LIMIT_PER_HOUR"] = "200"

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15
    import urllib.request

    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=1) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.15)
    else:
        proc.terminate()
        raise RuntimeError("Live server failed to start for E2E tests.")

    yield base_url, data_dir

    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def _write_fake_mic_wav(target: Path) -> Path:
    import struct
    import numpy as np

    sr = 48000
    # 1.2s loop: 0.40s quiet room floor + 0.50s clear speech-like harmonics + 0.30s quiet tail
    # so any ~0.4s-1.2s recording window contains both quiet noise floor (p10) and strong speech (p95)
    n = int(sr * 1.2)
    t = np.arange(n, dtype=np.float32) / float(sr)
    rng = np.random.default_rng(7)
    sig = rng.normal(0.0, 0.0012, size=n).astype(np.float32)
    s0, s1 = int(0.40 * sr), int(0.90 * sr)
    ta = t[s0:s1]
    sig[s0:s1] += (
        0.28 * np.sin(2 * np.pi * 240 * ta)
        + 0.16 * np.sin(2 * np.pi * 780 * ta)
        + 0.08 * np.sin(2 * np.pi * 5400 * ta)
    ).astype(np.float32)
    pcm = (np.clip(sig, -0.95, 0.95) * 32767.0).astype("<i2").tobytes()
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sr,
        sr * 2,
        2,
        16,
        b"data",
        len(pcm),
    )
    target.write_bytes(header + pcm)
    return target


def test_mobile_ui_i18n_webview_wav_encoder_and_full_flow(live_server, tmp_path: Path):
    base_url, _data_dir = live_server
    fake_mic_wav = _write_fake_mic_wav(tmp_path / "fake_mic_speech.wav")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
                f"--use-file-for-fake-audio-capture={fake_mic_wav}",
                "--autoplay-policy=no-user-gesture-required",
            ],
        )

        # 1. WeChat & Feishu WebView Guard verification
        for ua in (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) MicroMessenger/8.0.40",
            "Mozilla/5.0 (Linux; Android 14) Lark/7.10.0",
        ):
            ctx_wv = browser.new_context(viewport={"width": 390, "height": 844}, user_agent=ua, locale="en-US")
            page_wv = ctx_wv.new_page()
            page_wv.goto(base_url, wait_until="networkidle")
            assert page_wv.locator("#webview-guard").is_visible()
            ctx_wv.close()

        # 2. Main mobile portrait context (390x844, EN default)
        context = browser.new_context(
            viewport={"width": 390, "height": 844},
            locale="en-US",
            permissions=["microphone"],
        )
        page = context.new_page()
        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.goto(base_url, wait_until="networkidle")
        assert not page.locator("#webview-guard").is_visible()

        # Zero horizontal overflow on 390x844
        overflow = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")
        assert overflow is False

        # Zero CJK characters anywhere in visible EN mode (except the "中文" language switch button)
        visible_text_en = page.evaluate("document.body.innerText").replace("中文", "")
        assert not re.findall(r"[\u4e00-\u9fff]", visible_text_en), f"Unexpected CJK in EN mode: {visible_text_en}"

        # Accent order: US, UK, India, Mexico, CN, Other (CN last among named accents)
        accent_labels = page.locator("#accent-group button").all_inner_texts()
        assert accent_labels == ["US", "UK", "India", "Mexico", "CN", "Other"]

        # Friendly name label & grayed random default nickname interaction
        assert page.locator("#lbl-name").inner_text() == "What should we call you?"
        default_nick = page.locator("#inp-name").input_value()
        assert len(default_nick) >= 6
        assert "default-name" in (page.locator("#inp-name").get_attribute("class") or "")

        # Clicking input clears default name; blurring empty restores it
        page.locator("#inp-name").focus()
        assert page.locator("#inp-name").input_value() == ""
        page.locator("#inp-name").blur()
        assert page.locator("#inp-name").input_value() == default_nick

        # Toggle to Chinese and back to English
        page.click("#lang-btn-zh")
        assert page.locator("#lbl-name").inner_text() == "我怎么称呼你？"
        assert "开始录音" in page.locator("#btn-start-session").inner_text()
        assert page.locator("#accent-group button").all_inner_texts() == [
            "美式 US",
            "英式 UK",
            "印度 IN",
            "墨西哥 MX",
            "中式 CN",
            "其他",
        ]
        page.click("#lang-btn-en")
        assert page.locator("#btn-start-session").inner_text() == "Start"

        # 3. Browser-side ES module unit test: wav-encoder.js + qc.js (0.35s pre + 1.0s + 0.50s post)
        wav_qc_result = page.evaluate(
            """async () => {
              const { encodeWavPCM16 } = await import('/static/js/wav-encoder.js');
              const { computeClientQC } = await import('/static/js/qc.js');
              const sr = 48000;
              const totalSec = 0.35 + 1.0 + 0.50;
              const n = Math.round(sr * totalSec);
              const samples = new Float32Array(n);
              for (let i = 0; i < n; i++) {
                const t = i / sr;
                if (t >= 0.35 && t <= 1.35) {
                  samples[i] = 0.35 * Math.sin(2 * Math.PI * 440 * t);
                } else {
                  samples[i] = 0.001 * Math.sin(2 * Math.PI * 60 * t);
                }
              }
              const wav = encodeWavPCM16(samples, sr);
              const view = new DataView(wav.buffer);
              const riff = String.fromCharCode(wav[0], wav[1], wav[2], wav[3]);
              const wave = String.fromCharCode(wav[8], wav[9], wav[10], wav[11]);
              const fmt = view.getUint16(20, true);
              const ch = view.getUint16(22, true);
              const hdrSr = view.getUint32(24, true);
              const bits = view.getUint16(34, true);
              const dataBytes = view.getUint32(40, true);
              const qcOk = computeClientQC(samples, sr);
              const qcQuiet = computeClientQC(new Float32Array(n), sr);
              const qcShort = computeClientQC(new Float32Array(Math.round(sr * 0.3)), sr);
              return { riff, wave, fmt, ch, hdrSr, bits, dataBytes, expectedBytes: n * 2, qcOk, qcQuiet, qcShort };
            }"""
        )
        assert wav_qc_result["riff"] == "RIFF"
        assert wav_qc_result["wave"] == "WAVE"
        assert wav_qc_result["fmt"] == 1
        assert wav_qc_result["ch"] == 1
        assert wav_qc_result["hdrSr"] == 48000
        assert wav_qc_result["bits"] == 16
        assert wav_qc_result["dataBytes"] == wav_qc_result["expectedBytes"]
        assert wav_qc_result["qcOk"]["passed"] is True
        assert wav_qc_result["qcQuiet"]["failKey"] == "errQuiet"
        assert wav_qc_result["qcShort"]["failKey"] == "errShort"

        # 4. Mid-session Quit/Abort confirmation & cache purge test (using untouched random default name)
        page.locator("#accent-group button", has_text="India").click()
        page.click("#btn-start-session")
        page.wait_for_selector("#screen-recorder:not(.hidden)")
        assert page.locator("#btn-quit-session").is_visible()
        assert page.locator("#btn-prev-card").count() == 0

        # Verify random default name was used in created session folder
        saved_meta_1 = page.evaluate("JSON.parse(localStorage.getItem('ok_bdx_session_v1'))")
        assert f"_IN_M_{default_nick}_" in saved_meta_1["folder_name"]

        # Next button must be disabled & grayed out before recording passes QC
        assert page.locator("#btn-next-card").is_disabled()
        assert "nav-next-muted" in (page.locator("#btn-next-card").get_attribute("class") or "")

        # Tapping X even at 0/20 ALWAYS asks for confirmation
        page.click("#btn-quit-session")
        page.wait_for_selector("#quit-confirm-modal:not(.hidden)")
        assert "Drop current progress?" in page.locator("#quit-modal-title").inner_text()
        page.click("#btn-quit-cancel")
        assert page.locator("#quit-confirm-modal").is_hidden()

        # Record 1 clip with real fake-device AudioWorklet
        page.click("#btn-main-mic")
        time.sleep(0.45)
        page.click("#btn-main-mic")
        page.wait_for_selector("#center-review-wrap:not(.hidden)", timeout=8000)

        # Next button is now highlighted in Klein Blue & enabled
        assert not page.locator("#btn-next-card").is_disabled()
        assert "btn-primary" in (page.locator("#btn-next-card").get_attribute("class") or "")

        # Pure graphical icon buttons (no visible text labels)
        assert page.locator("#btn-icon-play").inner_text().strip() == ""
        assert page.locator("#btn-icon-discard").inner_text().strip() == ""

        # Now tap X -> confirm Drop & Exit -> returns to Welcome with NO resume banner
        page.click("#btn-quit-session")
        page.wait_for_selector("#quit-confirm-modal:not(.hidden)")
        assert "1/20" in page.locator("#quit-modal-desc").inner_text()
        page.click("#btn-quit-confirm")
        page.wait_for_selector("#screen-welcome:not(.hidden)")
        time.sleep(0.3)
        assert page.locator("#resume-banner").is_hidden()

        # 5. Full E2E session (no_neg=1 -> 15 clips for fast full-cycle + resume + admin check)
        page.goto(f"{base_url}/?no_neg=1", wait_until="networkidle")
        page.locator("#accent-group button", has_text="Mexico").click()
        page.locator("#inp-name").focus()
        page.fill("#inp-name", "Mateo")
        page.click("#btn-start-session")
        page.wait_for_selector("#screen-recorder:not(.hidden)")

        # Record clip 01, play it, discard it, re-record it
        page.click("#btn-main-mic")
        time.sleep(0.4)
        page.click("#btn-main-mic")
        page.wait_for_selector("#center-review-wrap:not(.hidden)", timeout=8000)
        page.click("#btn-icon-play")
        time.sleep(0.15)
        page.click("#btn-icon-discard")
        page.wait_for_selector("#center-record-wrap:not(.hidden)")

        # Re-record clip 01 and advance to clip 02 (verify gentle repeat cue)
        page.click("#btn-main-mic")
        time.sleep(0.4)
        page.click("#btn-main-mic")
        page.wait_for_selector("#center-review-wrap:not(.hidden)", timeout=8000)
        page.click("#btn-next-card")
        assert page.locator("#prog-step").inner_text() == "02 / 15"
        assert "Repeat · Take 2" in page.locator("#card-cue-pill").inner_text()

        # Record clip 02 then reload page to verify mid-session Resume
        page.click("#btn-main-mic")
        time.sleep(0.4)
        page.click("#btn-main-mic")
        page.wait_for_selector("#center-review-wrap:not(.hidden)", timeout=8000)

        page.reload(wait_until="networkidle")
        page.wait_for_selector("#resume-banner:not(.hidden)", timeout=5000)
        assert "2/15" in page.locator("#resume-desc").inner_text()
        page.click("#btn-resume-go")
        page.wait_for_selector("#screen-recorder:not(.hidden)")
        assert page.locator("#prog-step").inner_text() == "03 / 15"

        # Fast-upload remaining clips 03..15 through authenticated API from browser context, then finish via UI
        page.evaluate(
            """async () => {
              const { encodeWavPCM16 } = await import('/static/js/wav-encoder.js');
              const saved = JSON.parse(localStorage.getItem('ok_bdx_session_v1'));
              const sr = 48000;
              const n = sr * 1.6;
              const samples = new Float32Array(n);
              for (let i = Math.round(sr * 0.35); i < Math.round(sr * 1.1); i++) {
                const t = i / sr;
                samples[i] = 0.32 * Math.sin(2 * Math.PI * 300 * t) + 0.08 * Math.sin(2 * Math.PI * 5500 * t);
              }
              const wav = encodeWavPCM16(samples, sr);
              for (let idx = 3; idx <= 14; idx++) {
                const cid = String(idx).padStart(2, '0');
                const resp = await fetch(`/api/sessions/${saved.session_id}/clips/${cid}`, {
                  method: 'PUT',
                  headers: { Authorization: `Bearer ${saved.upload_token}`, 'Content-Type': 'audio/wav' },
                  body: wav,
                });
                if (!resp.ok) throw new Error(`Clip ${cid} failed: ${resp.status}`);
              }
            }"""
        )
        # Reload & resume -> lands directly on clip 15 / 15 (has tone cue -> 2s blink spotlight first)
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#resume-banner:not(.hidden)")
        assert "14/15" in page.locator("#resume-desc").inner_text()
        page.click("#btn-resume-go")
        page.wait_for_selector("#screen-recorder:not(.hidden)")
        assert page.locator("#prog-step").inner_text() == "15 / 15"
        assert "cue-blink-tone" in (page.locator("#card-cue-pill").get_attribute("class") or "")
        assert page.locator("#btn-main-mic").is_disabled()

        # After 2.0s blink spotlight + ready chime, mic button enables & highlights
        page.wait_for_selector("#btn-main-mic:not([disabled])", timeout=4000)

        # Record final clip 15 via real mic UI and click Submit
        page.click("#btn-main-mic")
        time.sleep(0.4)
        page.click("#btn-main-mic")
        page.wait_for_selector("#center-review-wrap:not(.hidden)", timeout=8000)
        assert "Submit" in page.locator("#btn-next-card").inner_text()
        page.click("#btn-next-card")

        # Celebration screen + Confetti active
        page.wait_for_selector("#screen-complete:not(.hidden)", timeout=5000)
        assert "Thank You!" in page.locator("#s3-title").inner_text()
        assert page.locator("#confetti-canvas").is_visible()

        # Assert zero console/page errors throughout entire participant flow
        assert console_errors == [], f"Console errors detected in participant flow: {console_errors}"
        assert page_errors == [], f"Uncaught page errors detected: {page_errors}"

        # 6. Admin Dashboard (/admin) password gate & session verification
        page.goto(f"{base_url}/admin", wait_until="networkidle")
        page.wait_for_selector("#admin-login-gate:not(.hidden)")
        page.fill("#inp-admin-pwd", "wrong-pass")
        page.click("#btn-adm-unlock")
        page.wait_for_selector("#adm-login-err:not(.hidden)")

        # Clear expected 401 browser network log from intentional wrong-password test
        console_errors.clear()

        page.fill("#inp-admin-pwd", "e2e-admin-pass")
        page.click("#btn-adm-unlock")
        page.wait_for_selector("#admin-content:not(.hidden)", timeout=5000)
        assert "Mateo" in page.locator("#admin-sessions").inner_text()
        assert "AbortTest" not in page.locator("#admin-sessions").inner_text()

        assert console_errors == [], f"Console errors detected in admin flow: {console_errors}"
        assert page_errors == [], f"Uncaught page errors detected: {page_errors}"
        browser.close()
