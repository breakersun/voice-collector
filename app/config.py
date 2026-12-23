from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


APP_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = APP_DIR.parent
STATIC_DIR = PROJECT_ROOT / "static"
SAFE_PROMPT_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
SAFE_PROMPT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}\Z")


@dataclass(frozen=True)
class Settings:
    env: str
    storage_backend: str
    data_dir: Path
    gcs_bucket: str
    gcs_prefix: str
    admin_token: str
    access_code: str
    max_clip_sec: float
    max_upload_bytes: int
    session_rate_limit_per_hour: int
    trusted_proxy_hops: int
    prompts_path: Path

    @classmethod
    def from_env(cls) -> "Settings":
        is_cloud_run = bool(os.getenv("K_SERVICE"))
        env = os.getenv("ENV", "production" if is_cloud_run else "development").strip().lower()
        storage_backend = os.getenv("STORAGE_BACKEND", "gcs" if is_cloud_run else "local").strip().lower()
        if storage_backend not in {"local", "gcs"}:
            raise RuntimeError(f"Unsupported STORAGE_BACKEND: {storage_backend!r}")

        if is_cloud_run and storage_backend != "gcs" and os.getenv("ALLOW_EPHEMERAL_STORAGE") != "1":
            raise RuntimeError(
                "Cloud Run requires STORAGE_BACKEND=gcs (or explicit ALLOW_EPHEMERAL_STORAGE=1) "
                "to prevent ephemeral audio loss."
            )

        data_dir = Path(os.getenv("DATA_DIR", str(PROJECT_ROOT / "data" / "recordings")))
        gcs_bucket = os.getenv("GCS_BUCKET", "").strip()
        gcs_prefix = os.getenv("GCS_PREFIX", "recordings").strip().strip("/")
        admin_token = os.getenv("ADMIN_TOKEN", "").strip()
        access_code = os.getenv("ACCESS_CODE", "").strip()

        if (env == "production" or is_cloud_run) and not admin_token:
            raise RuntimeError("ADMIN_TOKEN environment variable is required in production.")
        if storage_backend == "gcs" and not gcs_bucket:
            raise RuntimeError("GCS_BUCKET environment variable is required when STORAGE_BACKEND=gcs.")

        max_clip_sec = float(os.getenv("MAX_CLIP_SEC", "6.0"))
        max_upload_bytes = int(os.getenv("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))
        rate_limit = int(os.getenv("SESSION_RATE_LIMIT_PER_HOUR", "20"))
        default_hops = "1" if is_cloud_run else "0"
        trusted_proxy_hops = max(0, int(os.getenv("TRUSTED_PROXY_HOPS", default_hops)))
        prompts_path = Path(os.getenv("PROMPTS_PATH", str(APP_DIR / "prompts.json")))

        return cls(
            env=env,
            storage_backend=storage_backend,
            data_dir=data_dir,
            gcs_bucket=gcs_bucket,
            gcs_prefix=gcs_prefix,
            admin_token=admin_token,
            access_code=access_code,
            max_clip_sec=max_clip_sec,
            max_upload_bytes=max_upload_bytes,
            session_rate_limit_per_hour=rate_limit,
            trusted_proxy_hops=trusted_proxy_hops,
            prompts_path=prompts_path,
        )


def load_prompts(prompts_path: Path) -> list[dict[str, Any]]:
    raw = json.loads(prompts_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise RuntimeError(f"Invalid prompts configuration at {prompts_path}")
    seen_ids: set[str] = set()
    for item in raw:
        pid = str(item.get("id", ""))
        pkey = str(item.get("key", ""))
        if not SAFE_PROMPT_ID_RE.fullmatch(pid) or pid in seen_ids:
            raise RuntimeError(f"Invalid or duplicate prompt id {pid!r} in {prompts_path}")
        if not SAFE_PROMPT_KEY_RE.fullmatch(pkey):
            raise RuntimeError(f"Invalid prompt key {pkey!r} in {prompts_path}")
        seen_ids.add(pid)
    return raw


def get_prompts_for_mode(prompts: list[dict[str, Any]], *, no_neg: bool = False) -> list[dict[str, Any]]:
    if no_neg:
        return [p for p in prompts if p.get("category") != "confusable_neg"]
    return list(prompts)
