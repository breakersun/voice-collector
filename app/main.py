from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app.config import STATIC_DIR, Settings, load_prompts
from app.routes.admin import router as admin_router
from app.routes.public import router as public_router
from app.security import SlidingWindowRateLimiter
from app.storage.base import StorageBackend
from app.storage.gcs import GCSStorageBackend
from app.storage.local import LocalStorageBackend


class _PayloadTooLargeError(Exception):
    pass


class MaxBodySizeASGIMiddleware:
    """ASGI-level streaming body byte cap preventing raw or multipart RAM/tmpfs exhaustion."""

    def __init__(self, app: Any, max_body_bytes: int) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        received = 0
        max_allowed = self.max_body_bytes

        async def _bounded_receive() -> dict[str, Any]:
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body", b"")
                received += len(body)
                if received > max_allowed:
                    raise _PayloadTooLargeError()
            return message

        try:
            await self.app(scope, _bounded_receive, send)
        except _PayloadTooLargeError:
            resp = JSONResponse(
                status_code=413,
                content={"detail": "Uploaded audio exceeds 10 MB limit."},
            )
            await resp(scope, receive, send)


CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "worker-src 'self' blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


def create_app(
    settings: Settings | None = None,
    storage: StorageBackend | None = None,
    static_dir: Path | None = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    prompts = load_prompts(cfg.prompts_path)

    if storage is None:
        if cfg.storage_backend == "gcs":
            storage = GCSStorageBackend(bucket_name=cfg.gcs_bucket, prefix=cfg.gcs_prefix)
        else:
            storage = LocalStorageBackend(data_dir=cfg.data_dir)

    app = FastAPI(title="OK, BDX Voice Collector", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = cfg
    app.state.prompts = prompts
    app.state.prompts_by_id = {p["id"]: p for p in prompts}
    app.state.storage = storage
    app.state.rate_limiter = SlidingWindowRateLimiter(cfg.session_rate_limit_per_hour, window_seconds=3600)
    app.state.upload_limiter = SlidingWindowRateLimiter(120, window_seconds=600)
    app.state.admin_auth_limiter = SlidingWindowRateLimiter(15, window_seconds=900)

    # Enforce hard streaming byte ceiling at ASGI layer (10 MB + 64 KB multipart overhead)
    app.add_middleware(MaxBodySizeASGIMiddleware, max_body_bytes=cfg.max_upload_bytes + 65536)

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "microphone=(self)")
        response.headers.setdefault("Content-Security-Policy", CSP_POLICY)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        if request.headers.get("x-forwarded-proto") == "https" or os.getenv("K_SERVICE"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    app.include_router(public_router)
    app.include_router(admin_router)

    resolved_static = static_dir or STATIC_DIR
    if resolved_static.is_dir():
        app.mount("/static", StaticFiles(directory=str(resolved_static)), name="static")

    @app.get("/", include_in_schema=False)
    async def serve_index() -> FileResponse:
        return FileResponse(resolved_static / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/admin", include_in_schema=False)
    async def serve_admin() -> FileResponse:
        return FileResponse(resolved_static / "admin.html", headers={"Cache-Control": "no-cache"})

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    host = "0.0.0.0" if os.getenv("K_SERVICE") or os.getenv("ENV") == "production" else "127.0.0.1"
    uvicorn.run(app, host=host, port=port)
