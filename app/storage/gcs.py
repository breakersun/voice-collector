from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from google.api_core.exceptions import NotFound, PreconditionFailed

from app.storage.base import StorageBackend

logger = logging.getLogger(__name__)


class GCSStorageBackend(StorageBackend):
    """Google Cloud Storage persistence backend with O(1) session index and optimistic CAS locking."""

    def __init__(
        self,
        bucket_name: str,
        prefix: str = "recordings",
        client: Any | None = None,
        max_cache_size: int = 2048,
    ) -> None:
        if client is None:
            from google.cloud import storage

            client = storage.Client()
        self.client = client
        self.bucket = client.bucket(bucket_name)
        self.prefix = prefix.strip("/")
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

    def _object_name(self, folder_name: str, filename: str) -> str:
        clean_folder = folder_name.strip("/")
        clean_file = filename.lstrip("/")
        if (
            not clean_folder
            or clean_folder == "_index"
            or "/" in clean_folder
            or ".." in clean_folder
            or "/" in clean_file
            or ".." in clean_file
        ):
            raise ValueError("Invalid GCS object path.")
        if self.prefix:
            return f"{self.prefix}/{clean_folder}/{clean_file}"
        return f"{clean_folder}/{clean_file}"

    def _index_object_name(self, session_id: str) -> str:
        if "/" in session_id or ".." in session_id:
            raise ValueError("Invalid session_id.")
        if self.prefix:
            return f"{self.prefix}/_index/{session_id}.txt"
        return f"_index/{session_id}.txt"

    def _list_prefix(self) -> str:
        return f"{self.prefix}/" if self.prefix else ""

    def _list_metadata_blobs_sync(self) -> list[Any]:
        base_prefix = self._list_prefix()
        glob_pattern = f"{base_prefix}*/metadata.json"
        try:
            blobs = list(self.client.list_blobs(self.bucket, prefix=base_prefix, match_glob=glob_pattern))
        except TypeError:
            # Fallback for lightweight mock clients in unit tests without match_glob kwarg
            blobs = [
                b
                for b in self.client.list_blobs(self.bucket, prefix=base_prefix)
                if b.name.endswith("/metadata.json") and "/_index/" not in f"/{b.name}"
            ]
        return [b for b in blobs if b.name.endswith("/metadata.json")]

    def _download_metadata_with_generation_sync(self, folder_name: str) -> tuple[dict[str, Any], int | None] | None:
        blob = self.bucket.blob(self._object_name(folder_name, "metadata.json"))
        try:
            raw = blob.download_as_bytes()
        except (NotFound, KeyError):
            return None
        meta = json.loads(raw.decode("utf-8"))
        gen = getattr(blob, "generation", None)
        return meta, gen

    def _upload_metadata_cas_sync(
        self,
        folder_name: str,
        metadata: dict[str, Any],
        if_generation_match: int | None,
    ) -> None:
        blob = self.bucket.blob(self._object_name(folder_name, "metadata.json"))
        payload = json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8")
        if if_generation_match is not None:
            try:
                blob.upload_from_string(
                    payload,
                    content_type="application/json",
                    if_generation_match=if_generation_match,
                )
                return
            except TypeError:
                # Fallback if test double does not accept if_generation_match kwarg
                pass
        blob.upload_from_string(payload, content_type="application/json")

    def _resolve_folder_and_meta_sync(
        self, session_id: str
    ) -> tuple[str, dict[str, Any], int | None] | None:
        # 1. In-process LRU cache (0 index lookups, 1 GET)
        cached = self._folder_cache.get(session_id)
        if cached:
            loaded = self._download_metadata_with_generation_sync(cached)
            if loaded and loaded[0].get("session_id") == session_id:
                return cached, loaded[0], loaded[1]
            self._folder_cache.pop(session_id, None)

        # 2. O(1) GCS index object lookup (works across stateless Cloud Run instances & cold starts)
        idx_blob = self.bucket.blob(self._index_object_name(session_id))
        try:
            indexed_folder = idx_blob.download_as_bytes().decode("utf-8").strip()
            if indexed_folder:
                loaded = self._download_metadata_with_generation_sync(indexed_folder)
                if loaded and loaded[0].get("session_id") == session_id:
                    self._cache_folder(session_id, indexed_folder)
                    return indexed_folder, loaded[0], loaded[1]
        except (NotFound, KeyError, ValueError, UnicodeDecodeError):
            pass

        # 3. Legacy fallback scan over */metadata.json only
        short_id = session_id.split("-")[0]
        meta_blobs = self._list_metadata_blobs_sync()
        prioritized = sorted(
            meta_blobs,
            key=lambda b: 0 if b.name.endswith(f"_{short_id}/metadata.json") else 1,
        )
        for blob in prioritized:
            try:
                raw = blob.download_as_bytes()
                meta = json.loads(raw.decode("utf-8"))
            except (NotFound, KeyError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                logger.warning("Skipping unreadable GCS metadata blob %s: %s", blob.name, exc)
                continue
            if meta.get("session_id") == session_id:
                parts = blob.name.split("/")
                folder_name = parts[-2] if len(parts) >= 2 else meta.get("folder_name", "")
                self._cache_folder(session_id, folder_name)
                return folder_name, meta, getattr(blob, "generation", None)
        return None

    def _cas_mutate_metadata_sync(
        self,
        session_id: str,
        metadata_updater: Callable[[dict[str, Any]], dict[str, Any]],
        max_retries: int = 5,
    ) -> dict[str, Any] | None:
        for attempt in range(max_retries):
            found = self._resolve_folder_and_meta_sync(session_id)
            if found is None:
                return None
            folder_name, meta, generation = found
            updated = metadata_updater(meta)
            try:
                self._upload_metadata_cas_sync(folder_name, updated, generation)
                return updated
            except PreconditionFailed:
                if attempt == max_retries - 1:
                    raise
                continue
        return None

    async def create_session(self, folder_name: str, metadata: dict[str, Any]) -> None:
        session_id = metadata["session_id"]
        async with self._get_lock(session_id):
            def _op() -> None:
                self._upload_metadata_cas_sync(folder_name, metadata, if_generation_match=0)
                idx_blob = self.bucket.blob(self._index_object_name(session_id))
                idx_blob.upload_from_string(folder_name.encode("utf-8"), content_type="text/plain")
                self._cache_folder(session_id, folder_name)

            await asyncio.to_thread(_op)

    async def get_session_by_id(self, session_id: str) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            found = self._resolve_folder_and_meta_sync(session_id)
            return found[1] if found else None

        return await asyncio.to_thread(_op)

    async def save_clip(
        self,
        session_id: str,
        filename: str,
        wav_bytes: bytes,
        metadata_updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        async with self._get_lock(session_id):
            def _op() -> dict[str, Any] | None:
                found = self._resolve_folder_and_meta_sync(session_id)
                if found is None:
                    return None
                folder_name, meta, generation = found
                wav_blob = self.bucket.blob(self._object_name(folder_name, filename))
                wav_blob.upload_from_string(wav_bytes, content_type="audio/wav")

                # First try direct CAS with already-fetched generation; retry reload on 412
                try:
                    updated = metadata_updater(meta)
                    self._upload_metadata_cas_sync(folder_name, updated, generation)
                    return updated
                except PreconditionFailed:
                    return self._cas_mutate_metadata_sync(session_id, metadata_updater)

            return await asyncio.to_thread(_op)

    async def delete_clip(
        self,
        session_id: str,
        filename: str,
        metadata_updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        async with self._get_lock(session_id):
            def _op() -> dict[str, Any] | None:
                found = self._resolve_folder_and_meta_sync(session_id)
                if found is None:
                    return None
                folder_name, meta, generation = found
                wav_blob = self.bucket.blob(self._object_name(folder_name, filename))
                try:
                    wav_blob.delete()
                except NotFound:
                    pass

                try:
                    updated = metadata_updater(meta)
                    self._upload_metadata_cas_sync(folder_name, updated, generation)
                    return updated
                except PreconditionFailed:
                    return self._cas_mutate_metadata_sync(session_id, metadata_updater)

            return await asyncio.to_thread(_op)

    async def update_session_metadata(
        self,
        session_id: str,
        metadata_updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        async with self._get_lock(session_id):
            return await asyncio.to_thread(self._cas_mutate_metadata_sync, session_id, metadata_updater)

    async def delete_session(self, session_id: str) -> bool:
        async with self._get_lock(session_id):
            def _op() -> bool:
                found = self._resolve_folder_and_meta_sync(session_id)
                if found is None:
                    return False
                folder_name, _meta, _gen = found

                # 1. Delete index and metadata.json FIRST so concurrent uploads fail closed
                for first_blob in (
                    self.bucket.blob(self._index_object_name(session_id)),
                    self.bucket.blob(self._object_name(folder_name, "metadata.json")),
                ):
                    try:
                        first_blob.delete()
                    except NotFound:
                        pass

                # 2. Delete all remaining clip blobs under the session folder
                folder_prefix = f"{self._list_prefix()}{folder_name}/"
                blobs = list(self.client.list_blobs(self.bucket, prefix=folder_prefix))
                for blob in blobs:
                    try:
                        blob.delete()
                    except NotFound:
                        pass

                self._folder_cache.pop(session_id, None)
                return True

            return await asyncio.to_thread(_op)

    async def list_sessions(self) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            meta_blobs = self._list_metadata_blobs_sync()
            if not meta_blobs:
                return []

            def _fetch_one(blob: Any) -> dict[str, Any] | None:
                try:
                    meta = json.loads(blob.download_as_bytes().decode("utf-8"))
                    if "session_id" in meta:
                        parts = blob.name.split("/")
                        folder_name = parts[-2] if len(parts) >= 2 else meta.get("folder_name", "")
                        meta["folder_name"] = folder_name
                        return meta
                except (NotFound, KeyError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                    logger.warning("Skipping unreadable metadata blob %s: %s", blob.name, exc)
                return None

            results: list[dict[str, Any]] = []
            workers = min(8, len(meta_blobs))
            if workers <= 1:
                items = [_fetch_one(b) for b in meta_blobs]
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    items = list(pool.map(_fetch_one, meta_blobs))

            for item in items:
                if item is not None:
                    self._cache_folder(item["session_id"], item["folder_name"])
                    results.append(item)

            results.sort(key=lambda m: m.get("created_at", ""), reverse=True)
            return results

        return await asyncio.to_thread(_op)

    async def read_clip_bytes(self, folder_name: str, filename: str) -> bytes | None:
        def _op() -> bytes | None:
            blob = self.bucket.blob(self._object_name(folder_name, filename))
            try:
                return blob.download_as_bytes()
            except (NotFound, KeyError):
                return None

        return await asyncio.to_thread(_op)
