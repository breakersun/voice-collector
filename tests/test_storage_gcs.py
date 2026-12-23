from __future__ import annotations

import asyncio
import io
import zipfile

from google.api_core.exceptions import NotFound, PreconditionFailed

from app.storage.gcs import GCSStorageBackend


class FakeBlob:
    def __init__(
        self,
        store: dict[str, bytes],
        generations: dict[str, int],
        name: str,
        inject_one_412: list[bool] | None = None,
    ) -> None:
        self._store = store
        self._gens = generations
        self.name = name
        self._inject_one_412 = inject_one_412

    @property
    def generation(self) -> int | None:
        return self._gens.get(self.name)

    def exists(self) -> bool:
        return self.name in self._store

    def upload_from_string(
        self,
        data: bytes | str,
        content_type: str | None = None,
        if_generation_match: int | None = None,
    ) -> None:
        if self._inject_one_412 and self._inject_one_412[0] and self.name.endswith("/metadata.json"):
            self._inject_one_412[0] = False
            raise PreconditionFailed("Simulated concurrent GCS generation mismatch")

        current_gen = self._gens.get(self.name, 0)
        if if_generation_match is not None and if_generation_match != current_gen:
            raise PreconditionFailed(f"Expected gen {if_generation_match}, actual {current_gen}")

        self._store[self.name] = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self._gens[self.name] = current_gen + 1

    def download_as_bytes(self) -> bytes:
        if self.name not in self._store:
            raise NotFound(self.name)
        return self._store[self.name]

    def delete(self) -> None:
        if self.name not in self._store:
            raise NotFound(self.name)
        self._store.pop(self.name, None)
        self._gens.pop(self.name, None)


class FakeBucket:
    def __init__(
        self,
        store: dict[str, bytes],
        generations: dict[str, int],
        inject_one_412: list[bool],
    ) -> None:
        self._store = store
        self._gens = generations
        self._inject_one_412 = inject_one_412

    def blob(self, name: str) -> FakeBlob:
        return FakeBlob(self._store, self._gens, name, self._inject_one_412)


class FakeGCSClient:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.generations: dict[str, int] = {}
        self.inject_one_412 = [False]
        self._bucket = FakeBucket(self.store, self.generations, self.inject_one_412)

    def bucket(self, _name: str) -> FakeBucket:
        return self._bucket

    def list_blobs(self, _bucket: FakeBucket, prefix: str = "", match_glob: str | None = None) -> list[FakeBlob]:
        keys = [k for k in sorted(self.store.keys()) if k.startswith(prefix)]
        if match_glob and match_glob.endswith("*/metadata.json"):
            keys = [k for k in keys if k.endswith("/metadata.json") and "/_index/" not in f"/{k}"]
        return [FakeBlob(self.store, self.generations, k, self.inject_one_412) for k in keys]


def test_gcs_storage_backend_o1_index_cas_retry_and_streaming_zip():
    async def _run():
        fake_client = FakeGCSClient()
        backend = GCSStorageBackend("test-bucket", prefix="recordings", client=fake_client)

        sid = "12345678-1234-4123-8123-1234567890ab"
        folder = "20261223_US_M_John_12345678"
        meta = {
            "session_id": sid,
            "folder_name": folder,
            "created_at": "2026-12-23T08:00:00Z",
            "completed_at": None,
            "speaker": {"accent": "US", "gender": "M", "name": "John", "consent": True},
            "client": {"bluetooth_suspected": False},
            "clips": {},
            "_upload_token_hash": "hashed-secret",
        }

        await backend.create_session(folder, meta)
        assert f"recordings/{folder}/metadata.json" in fake_client.store
        assert f"recordings/_index/{sid}.txt" in fake_client.store

        # Clear local LRU cache to verify O(1) cold-start lookup via _index/{sid}.txt
        backend._folder_cache.clear()
        loaded = await backend.get_session_by_id(sid)
        assert loaded is not None
        assert loaded["folder_name"] == folder

        # Inject a simulated HTTP 412 PreconditionFailed on metadata write to verify CAS retry recovery
        fake_client.inject_one_412[0] = True

        def _add_clip(m):
            m["clips"]["01"] = {
                "clip_key": "01_ok_bdx",
                "category": "wake_only",
                "text": "OK, BDX",
                "filename": "01_ok_bdx.wav",
                "excluded": False,
                "qc": {"sample_rate": 48000, "duration_sec": 1.8, "snr_db": 24.0, "clip_percent": 0.0, "passed": True},
            }
            m["completed_at"] = "2026-12-23T08:01:00Z"
            return m

        updated = await backend.save_clip(sid, "01_ok_bdx.wav", b"RIFFfakewav", _add_clip)
        assert updated is not None
        assert "01" in updated["clips"]
        assert await backend.read_clip_bytes(folder, "01_ok_bdx.wav") == b"RIFFfakewav"

        # Verify O(1)-RAM streaming ZIP chunks assemble a valid standard PKZIP
        chunks = [c async for c in backend.stream_export_zip_chunks(all_sessions=False, include_excluded=False)]
        zip_bytes = b"".join(chunks)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            assert zf.testzip() is None
            names = set(zf.namelist())
            assert "manifest.csv" in names
            assert f"{folder}/metadata.json" in names
            assert f"{folder}/01_ok_bdx.wav" in names
            assert "_upload_token_hash" not in zf.read(f"{folder}/metadata.json").decode("utf-8")

        # Delete clip
        await backend.delete_clip(sid, "01_ok_bdx.wav", lambda m: (m["clips"].pop("01", None), m)[1])
        assert await backend.read_clip_bytes(folder, "01_ok_bdx.wav") is None

        # Delete entire session removes index + metadata + remaining files
        assert await backend.delete_session(sid) is True
        assert fake_client.store == {}

    asyncio.run(_run())
