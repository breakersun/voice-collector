from __future__ import annotations

import asyncio
import json
import os
import shutil
import uuid
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.storage.base import StorageBackend


class LocalStorageBackend(StorageBackend):
    """Atomic filesystem storage backend with bounded per-session asyncio locks."""

    def __init__(self, data_dir: Path, max_cache_size: int = 2048) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._max_cache_size = max_cache_size
        self._locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._folder_cache: OrderedDict[str, str] = OrderedDict()

    def _get_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is not None:
            self._locks.move_to_end(session_id)
            return lock
        while len(self._locks) >= self._max_cache_size:
            oldest_k, oldest_lock = next(iter(self._locks.items()))
            if not oldest_lock.locked():
                self._locks.pop(oldest_k, None)
            else:
                break
        lock = asyncio.Lock()
        self._locks[session_id] = lock
        return lock

    def _cache_folder(self, session_id: str, folder_name: str) -> None:
        self._folder_cache[session_id] = folder_name
        self._folder_cache.move_to_end(session_id)
        while len(self._folder_cache) > self._max_cache_size:
            self._folder_cache.popitem(last=False)

    def _atomic_write(self, target: Path, payload: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp_path, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, target)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _safe_folder_path(self, folder_name: str) -> Path:
        folder = (self.data_dir / folder_name).resolve()
        if folder.parent != self.data_dir:
            raise ValueError("Invalid folder path.")
        return folder

    def _find_folder_for_session_sync(self, session_id: str) -> Path | None:
        cached = self._folder_cache.get(session_id)
        if cached:
            candidate = self._safe_folder_path(cached)
            if (candidate / "metadata.json").is_file():
                return candidate
            self._folder_cache.pop(session_id, None)

        short_id = session_id.split("-")[0]
        for entry in self.data_dir.glob(f"*_{short_id}"):
            meta_file = entry / "metadata.json"
            if meta_file.is_file():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    if meta.get("session_id") == session_id:
                        self._cache_folder(session_id, entry.name)
                        return entry
                except (OSError, ValueError):
                    continue

        for entry in self.data_dir.iterdir():
            if not entry.is_dir():
                continue
            meta_file = entry / "metadata.json"
            if meta_file.is_file():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    if meta.get("session_id") == session_id:
                        self._cache_folder(session_id, entry.name)
                        return entry
                except (OSError, ValueError):
                    continue
        return None

    async def create_session(self, folder_name: str, metadata: dict[str, Any]) -> None:
        session_id = metadata["session_id"]
        async with self._get_lock(session_id):
            folder = self._safe_folder_path(folder_name)
            folder.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8")
            await asyncio.to_thread(self._atomic_write, folder / "metadata.json", payload)
            self._cache_folder(session_id, folder_name)

    async def get_session_by_id(self, session_id: str) -> dict[str, Any] | None:
        def _read() -> dict[str, Any] | None:
            folder = self._find_folder_for_session_sync(session_id)
            if folder is None:
                return None
            try:
                return json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None

        return await asyncio.to_thread(_read)

    async def save_clip(
        self,
        session_id: str,
        filename: str,
        wav_bytes: bytes,
        metadata_updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        async with self._get_lock(session_id):
            def _op() -> dict[str, Any] | None:
                folder = self._find_folder_for_session_sync(session_id)
                if folder is None:
                    return None
                wav_target = (folder / filename).resolve()
                if wav_target.parent != folder:
                    raise ValueError("Invalid clip filename.")
                self._atomic_write(wav_target, wav_bytes)
                meta_path = folder / "metadata.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                updated = metadata_updater(meta)
                self._atomic_write(meta_path, json.dumps(updated, ensure_ascii=False, indent=2).encode("utf-8"))
                return updated

            return await asyncio.to_thread(_op)

    async def delete_clip(
        self,
        session_id: str,
        filename: str,
        metadata_updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        async with self._get_lock(session_id):
            def _op() -> dict[str, Any] | None:
                folder = self._find_folder_for_session_sync(session_id)
                if folder is None:
                    return None
                wav_target = (folder / filename).resolve()
                if wav_target.parent != folder:
                    raise ValueError("Invalid clip filename.")
                if wav_target.exists():
                    wav_target.unlink()
                meta_path = folder / "metadata.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                updated = metadata_updater(meta)
                self._atomic_write(meta_path, json.dumps(updated, ensure_ascii=False, indent=2).encode("utf-8"))
                return updated

            return await asyncio.to_thread(_op)

    async def update_session_metadata(
        self,
        session_id: str,
        metadata_updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        async with self._get_lock(session_id):
            def _op() -> dict[str, Any] | None:
                folder = self._find_folder_for_session_sync(session_id)
                if folder is None:
                    return None
                meta_path = folder / "metadata.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                updated = metadata_updater(meta)
                self._atomic_write(meta_path, json.dumps(updated, ensure_ascii=False, indent=2).encode("utf-8"))
                return updated

            return await asyncio.to_thread(_op)

    async def delete_session(self, session_id: str) -> bool:
        async with self._get_lock(session_id):
            def _op() -> bool:
                folder = self._find_folder_for_session_sync(session_id)
                if folder is None:
                    return False
                meta_path = folder / "metadata.json"
                if meta_path.exists():
                    meta_path.unlink()
                shutil.rmtree(folder, ignore_errors=False)
                self._folder_cache.pop(session_id, None)
                return True

            return await asyncio.to_thread(_op)

    async def list_sessions(self) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            results: list[dict[str, Any]] = []
            if not self.data_dir.exists():
                return results
            for entry in self.data_dir.iterdir():
                if not entry.is_dir():
                    continue
                meta_path = entry / "metadata.json"
                if not meta_path.is_file():
                    continue
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if "session_id" in meta:
                        self._cache_folder(meta["session_id"], entry.name)
                        results.append(meta)
                except (OSError, ValueError):
                    continue
            results.sort(key=lambda m: m.get("created_at", ""), reverse=True)
            return results

        return await asyncio.to_thread(_op)

    async def read_clip_bytes(self, folder_name: str, filename: str) -> bytes | None:
        def _op() -> bytes | None:
            folder = self._safe_folder_path(folder_name)
            target = (folder / filename).resolve()
            if target.parent != folder or not target.is_file():
                return None
            return target.read_bytes()

        return await asyncio.to_thread(_op)
