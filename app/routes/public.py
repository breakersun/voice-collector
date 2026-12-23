from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from app.config import get_prompts_for_mode
from app.qc import compute_acoustic_qc
from app.security import (
    ALLOWED_ACCENTS,
    ALLOWED_GENDERS,
    extract_bearer_token,
    extract_client_ip,
    generate_upload_token,
    hash_token,
    is_valid_session_id,
    sanitize_short_text,
    sanitize_speaker_name,
    verify_secret,
    verify_token_hash,
)
from app.storage.base import sanitize_metadata_for_export
from app.wav_utils import WavValidationError, parse_and_validate_wav

router = APIRouter(prefix="/api", tags=["public"])


class CreateSessionRequest(BaseModel):
    accent: str = Field(..., min_length=1, max_length=16)
    accent_other: str | None = Field(default=None, max_length=48)
    gender: str = Field(..., min_length=1, max_length=8)
    speaker_name: str | None = Field(default=None, max_length=64)
    consent: bool = Field(...)
    mode: str = Field(default="default", max_length=24)
    access_code: str | None = Field(default=None, max_length=64)
    user_agent: str | None = Field(default=None, max_length=512)
    mic_label: str | None = Field(default=None, max_length=160)
    browser_sample_rate: int | None = Field(default=None, ge=0, le=384000)
    bluetooth_suspected: bool = False


class UpdateClientInfoRequest(BaseModel):
    mic_label: str | None = Field(default=None, max_length=160)
    browser_sample_rate: int | None = Field(default=None, ge=0, le=384000)
    bluetooth_suspected: bool | None = None


def _client_ip(request: Request) -> str:
    hops = request.app.state.settings.trusted_proxy_hops
    return extract_client_ip(
        request.headers.get("x-forwarded-for"),
        request.client.host if request.client else None,
        trusted_proxy_hops=hops,
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _require_session_auth(
    request: Request,
    session_id: str,
    *,
    allow_completed: bool = False,
) -> dict[str, Any]:
    if not is_valid_session_id(session_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")

    token = extract_bearer_token(request.headers.get("authorization"))
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing upload token.")

    storage = request.app.state.storage
    session = await storage.get_session_by_id(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")

    expected_hash = session.get("_upload_token_hash", "")
    if not verify_token_hash(token, expected_hash):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid upload token.")

    if not allow_completed and session.get("completed_at"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Session has already been finalized and cannot be modified.",
        )

    return session


async def _read_bounded_raw_body(request: Request, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Uploaded audio exceeds 10 MB limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _validate_and_score_wav_sync(wav_bytes: bytes) -> dict[str, Any]:
    parsed = parse_and_validate_wav(wav_bytes)
    return compute_acoustic_qc(parsed)


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/config")
async def get_config(
    request: Request,
    no_neg: int = Query(default=0),
    include_neg: int = Query(default=1),
) -> dict[str, Any]:
    settings = request.app.state.settings
    all_prompts = request.app.state.prompts
    exclude_neg = bool(no_neg == 1 or include_neg == 0)
    prompts = get_prompts_for_mode(all_prompts, no_neg=exclude_neg)
    return {
        "prompts": prompts,
        "demo_audio_available": False,
        "access_code_required": bool(settings.access_code),
        "max_clip_sec": settings.max_clip_sec,
        "mode": "no_neg" if exclude_neg else "default",
    }


@router.post("/sessions", status_code=status.HTTP_201_CREATED)
async def create_session(payload: CreateSessionRequest, request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    rate_limiter = request.app.state.rate_limiter
    storage = request.app.state.storage

    if not rate_limiter.allow(_client_ip(request)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many sessions created from this IP. Please try again later.",
        )

    if settings.access_code:
        if not verify_secret(payload.access_code or "", settings.access_code):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid access code.")

    if not payload.consent:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Consent is required.")

    if payload.accent not in ALLOWED_ACCENTS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid accent option.")

    if payload.gender not in ALLOWED_GENDERS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid gender option.")

    clean_name = sanitize_speaker_name(payload.speaker_name)
    accent_other = sanitize_short_text(payload.accent_other, 24) if payload.accent == "Other" else None

    session_id = str(uuid.uuid4())
    short_id = session_id.split("-")[0]
    date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    folder_name = f"{date_tag}_{payload.accent}_{payload.gender}_{clean_name}_{short_id}"

    upload_token = generate_upload_token()
    created_at = _utc_now_iso()

    metadata: dict[str, Any] = {
        "session_id": session_id,
        "folder_name": folder_name,
        "created_at": created_at,
        "completed_at": None,
        "mode": "no_neg" if payload.mode == "no_neg" else "default",
        "speaker": {
            "accent": payload.accent,
            "accent_other": accent_other,
            "gender": payload.gender,
            "name": clean_name,
            "consent": True,
        },
        "client": {
            "user_agent": sanitize_short_text(payload.user_agent or request.headers.get("user-agent"), 300) or "",
            "mic_label": sanitize_short_text(payload.mic_label, 120) or "",
            "browser_sample_rate": payload.browser_sample_rate,
            "bluetooth_suspected": bool(payload.bluetooth_suspected),
        },
        "clips": {},
        "_upload_token_hash": hash_token(upload_token),
    }

    await storage.create_session(folder_name, metadata)

    return {
        "session_id": session_id,
        "upload_token": upload_token,
        "folder_name": folder_name,
        "created_at": created_at,
    }


@router.get("/sessions/{session_id}")
async def get_session_status(session_id: str, request: Request) -> dict[str, Any]:
    session = await _require_session_auth(request, session_id, allow_completed=True)
    clean = sanitize_metadata_for_export(session)
    return {
        "session_id": clean["session_id"],
        "folder_name": clean["folder_name"],
        "created_at": clean["created_at"],
        "completed_at": clean["completed_at"],
        "mode": clean.get("mode", "default"),
        "speaker": clean["speaker"],
        "client": clean["client"],
        "completed_clip_ids": sorted(clean.get("clips", {}).keys()),
        "clips": clean.get("clips", {}),
    }


@router.patch("/sessions/{session_id}/client")
async def update_session_client_info(
    session_id: str,
    payload: UpdateClientInfoRequest,
    request: Request,
) -> dict[str, Any]:
    await _require_session_auth(request, session_id)
    storage = request.app.state.storage

    def _updater(meta: dict[str, Any]) -> dict[str, Any]:
        client = meta.setdefault("client", {})
        if payload.mic_label is not None:
            client["mic_label"] = sanitize_short_text(payload.mic_label, 120) or ""
        if payload.browser_sample_rate is not None:
            client["browser_sample_rate"] = payload.browser_sample_rate
        if payload.bluetooth_suspected is not None:
            client["bluetooth_suspected"] = bool(payload.bluetooth_suspected)
        return meta

    updated = await storage.update_session_metadata(session_id, _updater)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return {"status": "ok", "client": updated["client"]}


@router.put("/sessions/{session_id}/clips/{clip_id}")
async def upload_clip(session_id: str, clip_id: str, request: Request) -> dict[str, Any]:
    session = await _require_session_auth(request, session_id)

    if not request.app.state.upload_limiter.allow(session_id):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many clip uploads for this session. Please slow down.",
        )

    prompts_by_id: dict[str, dict[str, Any]] = request.app.state.prompts_by_id
    prompt = prompts_by_id.get(clip_id)
    if prompt is None or (session.get("mode") == "no_neg" and prompt.get("category") == "confusable_neg"):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Invalid clip_id: {clip_id!r}")

    settings = request.app.state.settings
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            cl_val = int(content_length)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid Content-Length header.") from exc
        if cl_val < 0:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid Content-Length header.")
        if cl_val > settings.max_upload_bytes + 65536:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Uploaded audio exceeds 10 MB limit.",
            )

    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type:
        form = await request.form()
        try:
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Missing multipart file field.",
                )
            wav_bytes = await upload.read(settings.max_upload_bytes + 1)
        finally:
            await form.close()
        if len(wav_bytes) > settings.max_upload_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Uploaded audio exceeds 10 MB limit.",
            )
    else:
        wav_bytes = await _read_bounded_raw_body(request, settings.max_upload_bytes)

    try:
        qc_metrics = await asyncio.to_thread(_validate_and_score_wav_sync, wav_bytes)
    except WavValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    filename = f"{prompt['key']}.wav"
    uploaded_at = _utc_now_iso()
    storage = request.app.state.storage

    re_record_holder: dict[str, int] = {"count": 0}

    def _updater(meta: dict[str, Any]) -> dict[str, Any]:
        clips = meta.setdefault("clips", {})
        prev = clips.get(clip_id)
        re_count = int(prev.get("re_record_count", 0)) + 1 if prev is not None else 0
        re_record_holder["count"] = re_count
        clips[clip_id] = {
            "clip_id": clip_id,
            "clip_key": prompt["key"],
            "category": prompt["category"],
            "text": prompt["text"],
            "filename": filename,
            "uploaded_at": uploaded_at,
            "re_record_count": re_count,
            "excluded": False,
            "qc": qc_metrics,
        }
        return meta

    updated = await storage.save_clip(session_id, filename, wav_bytes, _updater)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")

    return {
        "clip_id": clip_id,
        "clip_key": prompt["key"],
        "filename": filename,
        "re_record_count": re_record_holder["count"],
        "qc": qc_metrics,
        "status": "ok",
    }


@router.get("/sessions/{session_id}/clips/{clip_id}.wav")
async def get_session_clip_wav(session_id: str, clip_id: str, request: Request) -> Response:
    session = await _require_session_auth(request, session_id, allow_completed=True)
    clip = session.get("clips", {}).get(clip_id)
    if not clip:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clip not found.")

    storage = request.app.state.storage
    wav_bytes = await storage.read_clip_bytes(session["folder_name"], clip["filename"])
    if wav_bytes is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clip audio file missing.")

    return Response(
        content=wav_bytes,
        media_type="audio/wav",
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/sessions/{session_id}/clips/{clip_id}")
async def delete_clip(session_id: str, clip_id: str, request: Request) -> dict[str, Any]:
    await _require_session_auth(request, session_id)

    prompts_by_id: dict[str, dict[str, Any]] = request.app.state.prompts_by_id
    prompt = prompts_by_id.get(clip_id)
    if prompt is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Invalid clip_id: {clip_id!r}")

    filename = f"{prompt['key']}.wav"
    storage = request.app.state.storage

    def _updater(meta: dict[str, Any]) -> dict[str, Any]:
        meta.setdefault("clips", {}).pop(clip_id, None)
        return meta

    updated = await storage.delete_clip(session_id, filename, _updater)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")

    return {"status": "deleted", "clip_id": clip_id}


@router.delete("/sessions/{session_id}")
async def abort_and_delete_session(session_id: str, request: Request) -> dict[str, Any]:
    """Participant mid-session abort: permanently drop all cached/uploaded clips and session metadata."""
    await _require_session_auth(request, session_id)
    storage = request.app.state.storage
    deleted = await storage.delete_session(session_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return {"status": "aborted", "session_id": session_id}


@router.post("/sessions/{session_id}/complete")
async def complete_session(session_id: str, request: Request) -> dict[str, Any]:
    session = await _require_session_auth(request, session_id, allow_completed=True)
    if session.get("completed_at"):
        return {
            "status": "completed",
            "session_id": session_id,
            "folder_name": session["folder_name"],
            "completed_at": session["completed_at"],
            "summary": session.get("summary", {}),
        }

    storage = request.app.state.storage
    completed_at = _utc_now_iso()

    def _updater(meta: dict[str, Any]) -> dict[str, Any]:
        clips = meta.get("clips", {})
        active_clips = [c for c in clips.values() if not c.get("excluded", False)]
        passed_count = sum(1 for c in active_clips if c.get("qc", {}).get("passed"))
        narrowband_count = sum(1 for c in active_clips if c.get("qc", {}).get("narrowband_suspected"))
        meta["completed_at"] = completed_at
        meta["summary"] = {
            "recorded_clips": len(active_clips),
            "passed_clips": passed_count,
            "narrowband_clips": narrowband_count,
        }
        return meta

    updated = await storage.update_session_metadata(session_id, _updater)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")

    return {
        "status": "completed",
        "session_id": session_id,
        "folder_name": updated["folder_name"],
        "completed_at": updated["completed_at"],
        "summary": updated["summary"],
    }
