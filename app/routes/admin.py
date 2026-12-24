from __future__ import annotations

import asyncio
import base64
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.security import extract_bearer_token, extract_client_ip, is_valid_session_id, verify_secret
from app.storage.base import build_manifest_csv, sanitize_metadata_for_export

router = APIRouter(prefix="/api/admin", tags=["admin"])


class PatchClipRequest(BaseModel):
    excluded: bool


class BulkDeleteSessionsRequest(BaseModel):
    session_ids: list[str]


def _admin_client_ip(request: Request) -> str:
    hops = request.app.state.settings.trusted_proxy_hops
    return extract_client_ip(
        request.headers.get("x-forwarded-for"),
        request.client.host if request.client else None,
        trusted_proxy_hops=hops,
    )


def require_admin_auth(request: Request) -> None:
    expected = request.app.state.settings.admin_token
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin access is disabled (ADMIN_TOKEN not configured).",
        )

    auth_header = request.headers.get("authorization", "")
    provided = extract_bearer_token(auth_header)

    if not provided and auth_header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_header.split(" ", 1)[1].strip()).decode("utf-8")
            _user, sep, pwd = decoded.partition(":")
            provided = pwd if sep else decoded
        except Exception:
            provided = ""

    if not verify_secret(provided, expected):
        if not request.app.state.admin_auth_limiter.allow(_admin_client_ip(request)):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed login attempts. Try again later.",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin password.",
            headers={"WWW-Authenticate": "Bearer"},
        )


@router.get("/sessions", dependencies=[Depends(require_admin_auth)])
async def list_admin_sessions(request: Request) -> dict[str, Any]:
    storage = request.app.state.storage
    raw_sessions = await storage.list_sessions()
    sessions = [sanitize_metadata_for_export(s) for s in raw_sessions]

    accent_counts = {"US": 0, "UK": 0, "IN": 0, "MX": 0, "CN": 0, "Other": 0}
    total_clips = 0
    active_clips = 0
    excluded_clips = 0
    narrowband_clips = 0
    bluetooth_sessions = 0
    completed_sessions = 0

    for s in sessions:
        if s.get("completed_at"):
            completed_sessions += 1
        if s.get("client", {}).get("bluetooth_suspected"):
            bluetooth_sessions += 1
        acc = s.get("speaker", {}).get("accent", "Other")
        accent_counts[acc if acc in accent_counts else "Other"] += 1

        for clip in s.get("clips", {}).values():
            total_clips += 1
            if clip.get("excluded", False):
                excluded_clips += 1
            else:
                active_clips += 1
                if clip.get("qc", {}).get("narrowband_suspected", False):
                    narrowband_clips += 1

    return {
        "sessions": sessions,
        "stats": {
            "total_sessions": len(sessions),
            "completed_sessions": completed_sessions,
            "incomplete_sessions": len(sessions) - completed_sessions,
            "bluetooth_sessions": bluetooth_sessions,
            "total_clips": total_clips,
            "active_clips": active_clips,
            "excluded_clips": excluded_clips,
            "narrowband_clips": narrowband_clips,
            "accents": accent_counts,
        },
    }


@router.get("/sessions/{session_id}/clips/{clip_id}.wav", dependencies=[Depends(require_admin_auth)])
async def stream_admin_clip_wav(session_id: str, clip_id: str, request: Request) -> Response:
    if not is_valid_session_id(session_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")

    storage = request.app.state.storage
    session = await storage.get_session_by_id(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")

    clip = session.get("clips", {}).get(clip_id)
    if clip is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clip not found.")

    wav_bytes = await storage.read_clip_bytes(session["folder_name"], clip["filename"])
    if wav_bytes is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="WAV file not found.")

    return Response(
        content=wav_bytes,
        media_type="audio/wav",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'inline; filename="{clip["filename"]}"',
        },
    )


@router.patch("/sessions/{session_id}/clips/{clip_id}", dependencies=[Depends(require_admin_auth)])
async def patch_admin_clip(
    session_id: str,
    clip_id: str,
    payload: PatchClipRequest,
    request: Request,
) -> dict[str, Any]:
    if not is_valid_session_id(session_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")

    storage = request.app.state.storage
    clip_found = {"ok": False}

    def _updater(meta: dict[str, Any]) -> dict[str, Any]:
        clip = meta.get("clips", {}).get(clip_id)
        if clip is not None:
            clip["excluded"] = bool(payload.excluded)
            clip_found["ok"] = True
        return meta

    updated = await storage.update_session_metadata(session_id, _updater)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    if not clip_found["ok"]:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clip not found.")

    return {"status": "ok", "session_id": session_id, "clip_id": clip_id, "excluded": bool(payload.excluded)}


@router.delete("/sessions/{session_id}", dependencies=[Depends(require_admin_auth)])
async def delete_admin_session(session_id: str, request: Request) -> dict[str, Any]:
    if not is_valid_session_id(session_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")

    storage = request.app.state.storage
    deleted = await storage.delete_session(session_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return {"status": "deleted", "session_id": session_id}


@router.post("/sessions/bulk-delete", dependencies=[Depends(require_admin_auth)])
async def bulk_delete_admin_sessions(
    payload: BulkDeleteSessionsRequest,
    request: Request,
) -> dict[str, Any]:
    unique_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in payload.session_ids:
        sid = str(raw_id).strip()
        if sid and sid not in seen:
            seen.add(sid)
            unique_ids.append(sid)

    if not unique_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No session IDs provided.")
    if len(unique_ids) > 200:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Maximum 200 sessions per bulk delete.")

    storage = request.app.state.storage
    sem = asyncio.Semaphore(8)

    async def _delete_one(sid: str) -> tuple[str, bool]:
        if not is_valid_session_id(sid):
            return sid, False
        async with sem:
            ok = await storage.delete_session(sid)
            return sid, ok

    results = await asyncio.gather(*(_delete_one(sid) for sid in unique_ids))
    deleted = [sid for sid, ok in results if ok]
    not_found = [sid for sid, ok in results if not ok]
    return {
        "status": "ok",
        "deleted": deleted,
        "not_found": not_found,
        "deleted_count": len(deleted),
    }


@router.get("/manifest.csv", dependencies=[Depends(require_admin_auth)])
async def export_manifest_csv(
    request: Request,
    all: int = Query(default=0),
    include_excluded: int = Query(default=0),
    session_id: str | None = Query(default=None),
) -> Response:
    if session_id and not is_valid_session_id(session_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid session_id.")

    storage = request.app.state.storage
    sessions = await storage.list_sessions()
    if session_id:
        sessions = [s for s in sessions if s.get("session_id") == session_id]
    elif all != 1:
        sessions = [s for s in sessions if s.get("completed_at")]

    csv_text = await asyncio.to_thread(
        lambda: build_manifest_csv(sessions, include_excluded=(include_excluded == 1))
    )
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="manifest.csv"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/export.zip", dependencies=[Depends(require_admin_auth)])
async def export_dataset_zip(
    request: Request,
    all: int = Query(default=0),
    include_excluded: int = Query(default=0),
    session_id: str | None = Query(default=None),
) -> StreamingResponse:
    if session_id and not is_valid_session_id(session_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid session_id.")

    storage = request.app.state.storage
    filename = f"ok_bdx_{session_id[:8]}.zip" if session_id else "ok_bdx_dataset_export.zip"

    return StreamingResponse(
        storage.stream_export_zip_chunks(
            all_sessions=(all == 1),
            include_excluded=(include_excluded == 1),
            session_id=session_id,
        ),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


class BulkExportSessionsRequest(BaseModel):
    session_ids: list[str]
    include_excluded: bool = False


def _validate_selected_session_ids(raw_ids: list[str], *, limit: int = 500) -> set[str]:
    valid: set[str] = set()
    for raw in raw_ids:
        sid = str(raw).strip()
        if sid and is_valid_session_id(sid):
            valid.add(sid)
    if not valid:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No valid session IDs provided.")
    if len(valid) > limit:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Maximum {limit} sessions per export.")
    return valid


@router.post("/manifest.csv", dependencies=[Depends(require_admin_auth)])
async def export_selected_manifest_csv(
    payload: BulkExportSessionsRequest,
    request: Request,
) -> Response:
    selected_ids = _validate_selected_session_ids(payload.session_ids)
    storage = request.app.state.storage
    sessions = await storage.list_sessions()
    filtered = [s for s in sessions if s.get("session_id") in selected_ids]

    csv_text = await asyncio.to_thread(
        lambda: build_manifest_csv(filtered, include_excluded=payload.include_excluded)
    )
    filename = f"manifest_selected_{len(filtered)}.csv"
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/export.zip", dependencies=[Depends(require_admin_auth)])
async def export_selected_dataset_zip(
    payload: BulkExportSessionsRequest,
    request: Request,
) -> StreamingResponse:
    selected_ids = _validate_selected_session_ids(payload.session_ids)
    storage = request.app.state.storage
    filename = f"ok_bdx_selected_{len(selected_ids)}.zip"

    return StreamingResponse(
        storage.stream_export_zip_chunks(
            all_sessions=True,
            include_excluded=payload.include_excluded,
            session_ids=selected_ids,
        ),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
