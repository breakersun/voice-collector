from __future__ import annotations

import csv
import io
import json
import struct
import zipfile
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.config import APP_DIR, Settings
from app.main import create_app
from app.storage.local import LocalStorageBackend


def make_wav_bytes(
    samples: np.ndarray,
    sample_rate: int = 48000,
    num_channels: int = 1,
    audio_format: int = 1,
    bits_per_sample: int = 16,
) -> bytes:
    pcm = np.clip(samples, -1.0, 1.0)
    int16_data = (pcm * 32767.0).astype("<i2").tobytes()
    block_align = num_channels * (bits_per_sample // 8)
    byte_rate = sample_rate * block_align
    data_size = len(int16_data)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        audio_format,
        num_channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )
    return header + int16_data


def synthesize_speech_like(
    sample_rate: int = 48000,
    duration_sec: float = 2.0,
    *,
    include_hf_fricative: bool = True,
    lowpass_3400hz: bool = False,
) -> np.ndarray:
    rng = np.random.default_rng(42)
    n = int(sample_rate * duration_sec)
    t = np.arange(n, dtype=np.float32) / float(sample_rate)

    # 0.35s quiet pre-roll + active utterance + 0.50s quiet post-roll
    sig = rng.normal(0.0, 0.0015, size=n).astype(np.float32)
    start = int(0.35 * sample_rate)
    end = int((duration_sec - 0.50) * sample_rate)
    t_act = t[start:end]

    voice = (
        0.25 * np.sin(2 * np.pi * 220 * t_act)
        + 0.18 * np.sin(2 * np.pi * 650 * t_act)
        + 0.12 * np.sin(2 * np.pi * 1800 * t_act)
    )
    if include_hf_fricative and not lowpass_3400hz:
        # Simulate broadband /s/ fricative energy in 4.5-7.5 kHz
        voice = (
            voice
            + 0.09 * np.sin(2 * np.pi * 5200 * t_act)
            + 0.07 * np.sin(2 * np.pi * 6800 * t_act)
        )

    sig[start:end] += voice.astype(np.float32)

    if lowpass_3400hz:
        # Exact brick-wall FFT low-pass at 3.4 kHz (simulating 8 kHz Bluetooth HFP upsampled to 48 kHz)
        spec = np.fft.rfft(sig)
        freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)
        spec[freqs > 3400.0] = 0.0
        sig = np.fft.irfft(spec, n=n).astype(np.float32)

    return np.clip(sig, -0.95, 0.95)


@pytest.fixture
def test_client(tmp_path: Path):
    data_dir = tmp_path / "recordings"
    settings = Settings(
        env="test",
        storage_backend="local",
        data_dir=data_dir,
        gcs_bucket="",
        gcs_prefix="recordings",
        admin_token="test-admin-secret",
        access_code="",
        max_clip_sec=6.0,
        max_upload_bytes=10 * 1024 * 1024,
        session_rate_limit_per_hour=100,
        trusted_proxy_hops=1,
        prompts_path=APP_DIR / "prompts.json",
    )
    app = create_app(settings=settings, storage=LocalStorageBackend(data_dir))
    with TestClient(app) as client:
        yield client, data_dir


def test_production_and_cloud_run_guards(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ENV", "production")
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    with pytest.raises(RuntimeError, match="ADMIN_TOKEN"):
        Settings.from_env()

    # Cloud Run (K_SERVICE) must refuse ephemeral local storage by default
    monkeypatch.setenv("K_SERVICE", "ok-bdx-voice")
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setenv("ADMIN_TOKEN", "prod-secret-token")
    monkeypatch.delenv("ALLOW_EPHEMERAL_STORAGE", raising=False)
    with pytest.raises(RuntimeError, match="STORAGE_BACKEND=gcs"):
        Settings.from_env()


def test_security_xff_and_non_ascii_secret_handling(test_client):
    from app.security import extract_client_ip, is_valid_session_id, verify_secret

    # Rightmost XFF extraction blocks spoofed leftmost IPs
    assert extract_client_ip("1.2.3.4, 5.6.7.8, 203.0.113.9", "10.0.0.1", trusted_proxy_hops=1) == "203.0.113.9"
    assert extract_client_ip("1.2.3.4", "10.0.0.1", trusted_proxy_hops=0) == "10.0.0.1"

    # Trailing newline in UUID rejected
    assert is_valid_session_id("12345678-1234-4123-8123-1234567890ab\n") is False

    # Non-ASCII password never raises TypeError
    assert verify_secret("密码测试🎉", "test-admin-secret") is False
    client, _ = test_client
    res = client.get("/api/admin/sessions", headers={"Authorization": "Bearer wrong-non-ascii"})
    assert res.status_code == 401
    assert res.headers.get("X-Frame-Options") == "DENY"
    assert "default-src 'self'" in (res.headers.get("Content-Security-Policy") or "")
    assert client.get("/openapi.json").status_code == 404


def test_health_and_config_modes(test_client):
    client, _ = test_client
    assert client.get("/api/health").json() == {"status": "ok"}

    cfg_default = client.get("/api/config").json()
    assert len(cfg_default["prompts"]) == 20
    assert cfg_default["prompts"][18]["text"] == "OK, CBS"
    assert cfg_default["demo_audio_available"] is False
    assert cfg_default["access_code_required"] is False

    cfg_no_neg = client.get("/api/config?no_neg=1").json()
    assert len(cfg_no_neg["prompts"]) == 15


def test_session_upload_idempotency_delete_and_complete(test_client):
    client, data_dir = test_client

    # Create session with dirty speaker name (must sanitize)
    res = client.post(
        "/api/sessions",
        json={
            "accent": "IN",
            "gender": "F",
            "speaker_name": "../Aarav!@# 2026",
            "consent": True,
            "mic_label": "iPhone Microphone",
            "browser_sample_rate": 48000,
            "bluetooth_suspected": False,
        },
    )
    assert res.status_code == 201
    sess = res.json()
    sid = sess["session_id"]
    token = sess["upload_token"]
    folder = sess["folder_name"]
    assert "_IN_F_Aarav2026_" in folder
    assert (data_dir / folder / "metadata.json").is_file()

    # Raw token must NOT be stored in metadata.json
    meta_raw = json.loads((data_dir / folder / "metadata.json").read_text(encoding="utf-8"))
    assert "_upload_token_hash" in meta_raw
    assert meta_raw["_upload_token_hash"] != token

    # Upload 48 kHz broadband WAV
    wav48 = make_wav_bytes(synthesize_speech_like(48000, 2.0, include_hf_fricative=True), 48000)
    up1 = client.put(
        f"/api/sessions/{sid}/clips/01",
        content=wav48,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "audio/wav"},
    )
    assert up1.status_code == 200
    body1 = up1.json()
    assert body1["clip_key"] == "01_ok_bdx"
    assert body1["re_record_count"] == 0
    assert body1["qc"]["sample_rate"] == 48000
    assert body1["qc"]["passed"] is True
    assert body1["qc"]["narrowband_suspected"] is False
    assert (data_dir / folder / "01_ok_bdx.wav").is_file()

    # Re-upload 16 kHz WAV via multipart (idempotent overwrite + re_record_count increments)
    wav16 = make_wav_bytes(synthesize_speech_like(16000, 1.8, include_hf_fricative=True), 16000)
    up2 = client.put(
        f"/api/sessions/{sid}/clips/01",
        files={"file": ("01_ok_bdx.wav", wav16, "audio/wav")},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert up2.status_code == 200
    assert up2.json()["re_record_count"] == 1
    assert up2.json()["qc"]["sample_rate"] == 16000

    # Delete clip 01 (discard/re-record)
    d_res = client.delete(
        f"/api/sessions/{sid}/clips/01",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert d_res.status_code == 200
    assert not (data_dir / folder / "01_ok_bdx.wav").exists()

    # Upload clips 01 & 02 and complete session
    for cid in ("01", "02"):
        r = client.put(
            f"/api/sessions/{sid}/clips/{cid}",
            content=wav48,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "audio/wav"},
        )
        assert r.status_code == 200

    comp = client.post(
        f"/api/sessions/{sid}/complete",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert comp.status_code == 200
    assert comp.json()["summary"]["recorded_clips"] == 2
    assert comp.json()["summary"]["passed_clips"] == 2

    # Repeated complete is idempotent 200, while mutating/deleting a finalized session is locked (409)
    assert client.post(f"/api/sessions/{sid}/complete", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert (
        client.put(
            f"/api/sessions/{sid}/clips/01",
            content=wav48,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "audio/wav"},
        ).status_code
        == 409
    )
    assert client.delete(f"/api/sessions/{sid}", headers={"Authorization": f"Bearer {token}"}).status_code == 409


def test_mid_session_abort_drops_entire_session(test_client):
    client, data_dir = test_client

    res = client.post(
        "/api/sessions",
        json={"accent": "MX", "gender": "M", "speaker_name": "Carlos", "consent": True},
    )
    sess = res.json()
    sid, token, folder = sess["session_id"], sess["upload_token"], sess["folder_name"]

    wav48 = make_wav_bytes(synthesize_speech_like(48000, 1.8), 48000)
    assert (
        client.put(
            f"/api/sessions/{sid}/clips/01",
            content=wav48,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "audio/wav"},
        ).status_code
        == 200
    )
    assert (data_dir / folder / "01_ok_bdx.wav").is_file()

    # Abort session
    abort_res = client.delete(
        f"/api/sessions/{sid}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert abort_res.status_code == 200
    assert not (data_dir / folder).exists()

    # Session must no longer exist in status or admin listing
    assert (
        client.get(f"/api/sessions/{sid}", headers={"Authorization": f"Bearer {token}"}).status_code == 404
    )
    adm = client.get("/api/admin/sessions", headers={"Authorization": "Bearer test-admin-secret"}).json()
    assert len(adm["sessions"]) == 0


def test_invalid_wav_and_auth_rejections(test_client):
    client, _ = test_client
    res = client.post(
        "/api/sessions",
        json={"accent": "US", "gender": "X", "speaker_name": "Alex", "consent": True},
    )
    sid, token = res.json()["session_id"], res.json()["upload_token"]
    valid_wav = make_wav_bytes(synthesize_speech_like(48000, 1.5), 48000)

    # Missing token -> 401
    assert client.put(f"/api/sessions/{sid}/clips/01", content=valid_wav).status_code == 401

    # Wrong token -> 403
    assert (
        client.put(
            f"/api/sessions/{sid}/clips/01",
            content=valid_wav,
            headers={"Authorization": "Bearer wrong-token"},
        ).status_code
        == 403
    )

    # Invalid clip_id -> 422
    assert (
        client.put(
            f"/api/sessions/{sid}/clips/99",
            content=valid_wav,
            headers={"Authorization": f"Bearer {token}"},
        ).status_code
        == 422
    )

    # Corrupted header -> 422
    assert (
        client.put(
            f"/api/sessions/{sid}/clips/01",
            content=b"NOT_A_WAV_FILE" * 100,
            headers={"Authorization": f"Bearer {token}"},
        ).status_code
        == 422
    )

    # Non-PCM (format=3 IEEE float) -> 422
    non_pcm = make_wav_bytes(synthesize_speech_like(48000, 1.5), 48000, audio_format=3)
    assert (
        client.put(
            f"/api/sessions/{sid}/clips/01",
            content=non_pcm,
            headers={"Authorization": f"Bearer {token}"},
        ).status_code
        == 422
    )

    # Stereo (channels=2) -> 422
    stereo = make_wav_bytes(synthesize_speech_like(48000, 1.5), 48000, num_channels=2)
    assert (
        client.put(
            f"/api/sessions/{sid}/clips/01",
            content=stereo,
            headers={"Authorization": f"Bearer {token}"},
        ).status_code
        == 422
    )

    # Sample rate < 16 kHz (8 kHz) -> 422
    low_sr = make_wav_bytes(synthesize_speech_like(8000, 1.5), 8000)
    assert (
        client.put(
            f"/api/sessions/{sid}/clips/01",
            content=low_sr,
            headers={"Authorization": f"Bearer {token}"},
        ).status_code
        == 422
    )

    # > 10 MB payload -> 413
    oversized = b"RIFF" + b"\x00" * (10 * 1024 * 1024 + 100)
    assert (
        client.put(
            f"/api/sessions/{sid}/clips/01",
            content=oversized,
            headers={"Authorization": f"Bearer {token}"},
        ).status_code
        == 413
    )


def test_narrowband_fft_detector(test_client):
    client, _ = test_client
    res = client.post(
        "/api/sessions",
        json={"accent": "UK", "gender": "M", "speaker_name": "Liam", "consent": True},
    )
    sid, token = res.json()["session_id"], res.json()["upload_token"]

    # Broadband 48 kHz speech -> narrowband_suspected == False
    bb_wav = make_wav_bytes(synthesize_speech_like(48000, 2.0, include_hf_fricative=True, lowpass_3400hz=False), 48000)
    r_bb = client.put(
        f"/api/sessions/{sid}/clips/01",
        content=bb_wav,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r_bb.status_code == 200
    assert r_bb.json()["qc"]["narrowband_suspected"] is False
    assert r_bb.json()["qc"]["hf_4_8khz_ratio"] > 0.01

    # Low-passed 3.4 kHz (upsampled to 48 kHz) -> narrowband_suspected == True
    nb_wav = make_wav_bytes(synthesize_speech_like(48000, 2.0, lowpass_3400hz=True), 48000)
    r_nb = client.put(
        f"/api/sessions/{sid}/clips/02",
        content=nb_wav,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r_nb.status_code == 200
    assert r_nb.json()["qc"]["narrowband_suspected"] is True
    assert r_nb.json()["qc"]["hf_4_8khz_ratio"] < 0.001


def test_admin_auth_exclude_delete_and_zip_export(test_client):
    client, _ = test_client

    # Unauthorized without ADMIN_TOKEN
    assert client.get("/api/admin/sessions").status_code == 401
    assert client.get("/api/admin/export.zip").status_code == 401
    assert client.get("/api/admin/sessions", headers={"Authorization": "Bearer wrong"}).status_code == 401

    # Create & complete a session with 2 clips
    res = client.post(
        "/api/sessions",
        json={"accent": "CN", "gender": "F", "speaker_name": "Mei", "consent": True},
    )
    sid, token, folder = res.json()["session_id"], res.json()["upload_token"], res.json()["folder_name"]
    wav48 = make_wav_bytes(synthesize_speech_like(48000, 1.8), 48000)
    for cid in ("01", "02"):
        assert (
            client.put(
                f"/api/sessions/{sid}/clips/{cid}",
                content=wav48,
                headers={"Authorization": f"Bearer {token}"},
            ).status_code
            == 200
        )
    assert client.post(f"/api/sessions/{sid}/complete", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    adm_headers = {"Authorization": "Bearer test-admin-secret"}

    # Admin list never exposes _upload_token_hash
    listing = client.get("/api/admin/sessions", headers=adm_headers)
    assert listing.status_code == 200
    payload = listing.json()
    assert payload["stats"]["total_sessions"] == 1
    assert payload["stats"]["accents"]["CN"] == 1
    assert "_upload_token_hash" not in payload["sessions"][0]

    # Inline audio streaming works
    wav_stream = client.get(f"/api/admin/sessions/{sid}/clips/01.wav", headers=adm_headers)
    assert wav_stream.status_code == 200
    assert wav_stream.content[:4] == b"RIFF"

    # Exclude clip 02 -> default export.zip omits 02, include_excluded=1 includes 02
    patch_res = client.patch(
        f"/api/admin/sessions/{sid}/clips/02",
        json={"excluded": True},
        headers=adm_headers,
    )
    assert patch_res.status_code == 200

    zip_res = client.get("/api/admin/export.zip", headers=adm_headers)
    assert zip_res.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zip_res.content), "r") as zf:
        names = set(zf.namelist())
        assert "manifest.csv" in names
        assert f"{folder}/metadata.json" in names
        assert f"{folder}/01_ok_bdx.wav" in names
        assert f"{folder}/02_ok_bdx.wav" not in names

        rows = list(csv.DictReader(io.StringIO(zf.read("manifest.csv").decode("utf-8"))))
        assert len(rows) == 1
        assert rows[0]["clip_id"] == "01"
        assert rows[0]["accent"] == "CN"

    zip_all_res = client.get("/api/admin/export.zip?include_excluded=1", headers=adm_headers)
    with zipfile.ZipFile(io.BytesIO(zip_all_res.content), "r") as zf:
        assert f"{folder}/02_ok_bdx.wav" in set(zf.namelist())

    # Admin delete session
    del_res = client.delete(f"/api/admin/sessions/{sid}", headers=adm_headers)
    assert del_res.status_code == 200
    assert client.get("/api/admin/sessions", headers=adm_headers).json()["stats"]["total_sessions"] == 0


def test_admin_bulk_delete_sessions(test_client):
    client, data_dir = test_client
    adm_headers = {"Authorization": "Bearer test-admin-secret"}

    created = []
    for name in ("Empty1", "Partial2", "Keep3"):
        r = client.post(
            "/api/sessions",
            json={"accent": "US", "gender": "M", "speaker_name": name, "consent": True},
        )
        assert r.status_code == 201
        created.append(r.json())

    # Upload 1 clip to Partial2 and Keep3
    wav48 = make_wav_bytes(synthesize_speech_like(48000, 1.5), 48000)
    for item in created[1:]:
        assert (
            client.put(
                f"/api/sessions/{item['session_id']}/clips/01",
                content=wav48,
                headers={"Authorization": f"Bearer {item['upload_token']}"},
            ).status_code
            == 200
        )

    # Empty list -> 400
    assert client.post("/api/admin/sessions/bulk-delete", json={"session_ids": []}, headers=adm_headers).status_code == 400

    # Bulk delete first two + one non-existent ID
    res = client.post(
        "/api/admin/sessions/bulk-delete",
        json={"session_ids": [created[0]["session_id"], created[1]["session_id"], "not-a-valid-id"]},
        headers=adm_headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["deleted_count"] == 2
    assert set(body["deleted"]) == {created[0]["session_id"], created[1]["session_id"]}
    assert "not-a-valid-id" in body["not_found"]
    assert not (data_dir / created[0]["folder_name"]).exists()
    assert not (data_dir / created[1]["folder_name"]).exists()
    assert (data_dir / created[2]["folder_name"]).exists()

    remaining = client.get("/api/admin/sessions", headers=adm_headers).json()["sessions"]
    assert len(remaining) == 1
    assert remaining[0]["session_id"] == created[2]["session_id"]


def test_admin_bulk_export_selected_sessions(test_client):
    client, _ = test_client
    adm_headers = {"Authorization": "Bearer test-admin-secret"}
    wav48 = make_wav_bytes(synthesize_speech_like(48000, 1.5), 48000)

    sessions = []
    for accent, name in (("IN", "Aarav"), ("MX", "Sofia"), ("US", "Liam")):
        r = client.post(
            "/api/sessions",
            json={"accent": accent, "gender": "M", "speaker_name": name, "consent": True},
        )
        assert r.status_code == 201
        s = r.json()
        for cid in ("01", "02"):
            assert (
                client.put(
                    f"/api/sessions/{s['session_id']}/clips/{cid}",
                    content=wav48,
                    headers={"Authorization": f"Bearer {s['upload_token']}"},
                ).status_code
                == 200
            )
        sessions.append(s)

    # Exclude clip 02 on first session
    assert (
        client.patch(
            f"/api/admin/sessions/{sessions[0]['session_id']}/clips/02",
            json={"excluded": True},
            headers=adm_headers,
        ).status_code
        == 200
    )

    # Empty list -> 400
    assert client.post("/api/admin/export.zip", json={"session_ids": []}, headers=adm_headers).status_code == 400
    assert client.post("/api/admin/manifest.csv", json={"session_ids": []}, headers=adm_headers).status_code == 400

    # Export only IN and MX (omit US)
    selected = [sessions[0]["session_id"], sessions[1]["session_id"]]
    csv_res = client.post(
        "/api/admin/manifest.csv",
        json={"session_ids": selected, "include_excluded": False},
        headers=adm_headers,
    )
    assert csv_res.status_code == 200
    rows = list(csv.DictReader(io.StringIO(csv_res.text)))
    assert len(rows) == 3  # 1 active from IN + 2 active from MX
    assert {r["accent"] for r in rows} == {"IN", "MX"}

    zip_res = client.post(
        "/api/admin/export.zip",
        json={"session_ids": selected, "include_excluded": False},
        headers=adm_headers,
    )
    assert zip_res.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zip_res.content), "r") as zf:
        names = set(zf.namelist())
        assert f"{sessions[0]['folder_name']}/01_ok_bdx.wav" in names
        assert f"{sessions[0]['folder_name']}/02_ok_bdx.wav" not in names
        assert f"{sessions[1]['folder_name']}/02_ok_bdx.wav" in names
        assert f"{sessions[2]['folder_name']}/01_ok_bdx.wav" not in names

    # With include_excluded=True, excluded clip 02 is included
    zip_inc = client.post(
        "/api/admin/export.zip",
        json={"session_ids": selected, "include_excluded": True},
        headers=adm_headers,
    )
    with zipfile.ZipFile(io.BytesIO(zip_inc.content), "r") as zf:
        assert f"{sessions[0]['folder_name']}/02_ok_bdx.wav" in set(zf.namelist())


