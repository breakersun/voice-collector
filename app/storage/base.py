from __future__ import annotations

import asyncio
import csv
import io
import json
import struct
import tempfile
import zipfile
import zlib
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from typing import Any


MANIFEST_COLUMNS = [
    "session_id",
    "folder_name",
    "accent",
    "gender",
    "speaker_name",
    "clip_id",
    "clip_key",
    "category",
    "text",
    "rel_path",
    "sample_rate",
    "duration_sec",
    "snr_db",
    "clip_percent",
    "narrowband_suspected",
    "bluetooth_suspected",
    "qc_passed",
]


def sanitize_metadata_for_export(meta: dict[str, Any]) -> dict[str, Any]:
    """Return a clean copy of session metadata without internal auth fields."""
    return {k: v for k, v in meta.items() if not k.startswith("_")}


def build_manifest_csv(
    sessions: list[dict[str, Any]],
    *,
    include_excluded: bool = False,
) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(MANIFEST_COLUMNS)

    for sess in sessions:
        folder_name = sess.get("folder_name", "")
        speaker = sess.get("speaker", {})
        client = sess.get("client", {})
        clips = sess.get("clips", {})

        for clip_id in sorted(clips.keys()):
            clip = clips[clip_id]
            if not include_excluded and clip.get("excluded", False):
                continue
            qc = clip.get("qc", {})
            filename = clip.get("filename", f"{clip.get('clip_key', clip_id)}.wav")
            writer.writerow(
                [
                    sess.get("session_id", ""),
                    folder_name,
                    speaker.get("accent", ""),
                    speaker.get("gender", ""),
                    speaker.get("name", "anon"),
                    clip_id,
                    clip.get("clip_key", ""),
                    clip.get("category", ""),
                    clip.get("text", ""),
                    f"{folder_name}/{filename}",
                    qc.get("sample_rate", ""),
                    qc.get("duration_sec", ""),
                    qc.get("snr_db", ""),
                    qc.get("clip_percent", ""),
                    str(bool(qc.get("narrowband_suspected", False))).lower(),
                    str(bool(client.get("bluetooth_suspected", False))).lower(),
                    str(bool(qc.get("passed", False))).lower(),
                ]
            )
    return buf.getvalue()


def _make_zip_local_and_central_headers(
    arcname: str,
    payload: bytes,
    offset: int,
) -> tuple[bytes, bytes]:
    """Build standard PKZIP 2.0 STORED local header and central directory entry."""
    name_bytes = arcname.encode("utf-8")
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    size = len(payload)
    # UTF-8 filename flag (bit 11 = 0x0800), DOS timestamp 2026-01-01 00:00:00
    flags = 0x0800
    dos_time = 0
    dos_date = ((2026 - 1980) << 9) | (1 << 5) | 1

    local_hdr = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50,
        20,
        flags,
        0,  # ZIP_STORED
        dos_time,
        dos_date,
        crc,
        size,
        size,
        len(name_bytes),
        0,
    ) + name_bytes

    central_hdr = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        20,
        20,
        flags,
        0,  # ZIP_STORED
        dos_time,
        dos_date,
        crc,
        size,
        size,
        len(name_bytes),
        0,
        0,
        0,
        0,
        0,
        offset,
    ) + name_bytes

    return local_hdr, central_hdr


class StorageBackend(ABC):
    @abstractmethod
    async def create_session(self, folder_name: str, metadata: dict[str, Any]) -> None:
        ...

    @abstractmethod
    async def get_session_by_id(self, session_id: str) -> dict[str, Any] | None:
        ...

    @abstractmethod
    async def save_clip(
        self,
        session_id: str,
        filename: str,
        wav_bytes: bytes,
        metadata_updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        ...

    @abstractmethod
    async def delete_clip(
        self,
        session_id: str,
        filename: str,
        metadata_updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        ...

    @abstractmethod
    async def update_session_metadata(
        self,
        session_id: str,
        metadata_updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        ...

    @abstractmethod
    async def delete_session(self, session_id: str) -> bool:
        ...

    @abstractmethod
    async def list_sessions(self) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    async def read_clip_bytes(self, folder_name: str, filename: str) -> bytes | None:
        ...

    async def stream_export_zip_chunks(
        self,
        *,
        all_sessions: bool = False,
        include_excluded: bool = False,
        session_id: str | None = None,
        session_ids: set[str] | None = None,
    ) -> AsyncIterator[bytes]:
        """Stream a PKZIP archive in O(1) RAM (one clip in memory at a time, zero /tmp usage)."""
        sessions = await self.list_sessions()
        if session_ids is not None:
            sessions = [s for s in sessions if s.get("session_id") in session_ids]
        elif session_id:
            sessions = [s for s in sessions if s.get("session_id") == session_id]
        elif not all_sessions:
            sessions = [s for s in sessions if s.get("completed_at")]

        central_entries: list[bytes] = []
        offset = 0

        def _emit_entry(arcname: str, data: bytes) -> tuple[bytes, bytes, int]:
            local_hdr, central_hdr = _make_zip_local_and_central_headers(arcname, data, offset)
            return local_hdr, central_hdr, len(local_hdr) + len(data)

        manifest_bytes = await asyncio.to_thread(
            lambda: build_manifest_csv(sessions, include_excluded=include_excluded).encode("utf-8")
        )
        lh, ch, delta = _emit_entry("manifest.csv", manifest_bytes)
        central_entries.append(ch)
        offset += delta
        yield lh
        yield manifest_bytes

        for sess in sessions:
            folder_name = sess["folder_name"]
            clean_meta = sanitize_metadata_for_export(sess)
            meta_bytes = json.dumps(clean_meta, ensure_ascii=False, indent=2).encode("utf-8")
            lh, ch, delta = _emit_entry(f"{folder_name}/metadata.json", meta_bytes)
            central_entries.append(ch)
            offset += delta
            yield lh
            yield meta_bytes

            clips = sess.get("clips", {})
            for clip_id in sorted(clips.keys()):
                clip = clips[clip_id]
                if not include_excluded and clip.get("excluded", False):
                    continue
                filename = clip.get("filename")
                if not filename:
                    continue
                wav_bytes = await self.read_clip_bytes(folder_name, filename)
                if wav_bytes is None:
                    continue
                lh, ch, delta = _emit_entry(f"{folder_name}/{filename}", wav_bytes)
                central_entries.append(ch)
                offset += delta
                yield lh
                yield wav_bytes

        central_blob = b"".join(central_entries)
        count = len(central_entries)
        eocd = struct.pack(
            "<IHHHHIIH",
            0x06054B50,
            0,
            0,
            count,
            count,
            len(central_blob),
            offset,
            0,
        )
        if central_blob:
            yield central_blob
        yield eocd

    async def build_export_zip(
        self,
        *,
        all_sessions: bool = False,
        include_excluded: bool = False,
        session_id: str | None = None,
        session_ids: set[str] | None = None,
    ) -> tempfile.SpooledTemporaryFile[bytes]:
        tmp: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
        try:
            async for chunk in self.stream_export_zip_chunks(
                all_sessions=all_sessions,
                include_excluded=include_excluded,
                session_id=session_id,
                session_ids=session_ids,
            ):
                tmp.write(chunk)
            tmp.seek(0)
            # Quick sanity check that zipfile header is valid
            with zipfile.ZipFile(tmp, mode="r"):
                pass
            tmp.seek(0)
            return tmp
        except Exception:
            tmp.close()
            raise
