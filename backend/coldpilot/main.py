"""ColdPilot FastAPI application entry point (HTTP sidecar on 127.0.0.1:17850)."""
from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, alerts as alerts_mod
from . import api_assist, api_cloud, api_core, api_leads, api_mail, api_models, api_work
from .campaigns import ENGINE
from .config import get_paths
from .db import init_db, log_app
from .discovery import SCHEDULER as DISCOVERY_SCHEDULER
from .discovery import recover_jobs
from .downloads import DownloadError
from .gguf import GGUFError
from .leak_audit import AUDITOR
from .llama import LLAMA, ModelError
from .llm_router import AllProvidersExhausted
from .logging_setup import setup_logging
from .mail.watcher import WATCHER
from .models_catalog import CatalogError, ResolveError
from .vault import VAULT, VaultError, VaultLocked

log = logging.getLogger("coldpilot.main")


def _bg_enabled() -> bool:
    return os.environ.get("COLD_PILOT_NO_BACKGROUND", "") not in ("1", "true", "yes")


def _frontend_dir() -> Path | None:
    env = os.environ.get("COLD_PILOT_FRONTEND_DIR")
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env))
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
        candidates += [base / "frontend" / "dist", base.parent / "frontend" / "dist", base / "_internal" / "frontend" / "dist"]
    candidates.append(Path(__file__).resolve().parents[2] / "frontend" / "dist")
    for c in candidates:
        if (c / "index.html").exists():
            return c
    return None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    paths = get_paths().ensure()
    setup_logging(os.environ.get("COLD_PILOT_LOG_LEVEL", "INFO"))
    init_db()
    # Unlock automatically if the user chose "remember on this PC" (Windows DPAPI).
    try:
        if VAULT.exists() and not VAULT.unlocked and VAULT.dpapi_path.exists():
            VAULT.unlock_with_dpapi()
    except Exception as exc:
        log_app("WARNING", "vault", "DPAPI auto-unlock failed", {"error": str(exc)[:160]})
    # Leak-audit baseline is taken as early as possible after start-up.
    if os.environ.get("COLD_PILOT_DISABLE_AUDIT_BASELINE", "") not in ("1", "true", "yes"):
        try:
            import threading
            threading.Thread(target=AUDITOR.reset, args=(paths,), daemon=True, name="audit-baseline").start()
        except Exception as exc:
            log_app("WARNING", "leak-audit", "Baseline snapshot failed", {"error": str(exc)[:200]})
    if _bg_enabled():
        try:
            LLAMA.set_notifier(alerts_mod.on_llama_event)
            ENGINE.start()
            alerts_mod.SCHEDULER.start()
            WATCHER.start()
            DISCOVERY_SCHEDULER.start()
        except Exception as exc:
            log_app("WARNING", "main", "Background services failed to start", {"error": f"{type(exc).__name__}: {exc}"[:240]})
    log_app("INFO", "main", "ColdPilot backend started", {"root": str(paths.root), "frozen": bool(getattr(sys, "frozen", False)), "background": _bg_enabled()})
    try:
        yield
    finally:
        for name, stopper in (("watcher", WATCHER.stop), ("campaigns", ENGINE.stop), ("alerts", alerts_mod.SCHEDULER.stop), ("discovery", DISCOVERY_SCHEDULER.stop)):
            try:
                stopper()
            except Exception:
                pass
        try:
            LLAMA.shutdown()
        except Exception:
            pass
        log_app("INFO", "main", "ColdPilot backend stopped", {})


def create_app() -> FastAPI:
    app = FastAPI(title="ColdPilot", version=__version__, lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", "http://tauri.localhost", "https://tauri.localhost", "tauri://localhost"],
        allow_origin_regex=r"^(https?://(localhost|127\.0\.0\.1)(:\d+)?|https?://tauri\.localhost|tauri://localhost)$",
        allow_credentials=False, allow_methods=["*"], allow_headers=["*"], expose_headers=["X-TTS-Engine", "Content-Disposition"],
    )

    token = os.environ.get("COLDPILOT_SESSION")
    if token:
        @app.middleware("http")
        async def desktop_session(request: Request, call_next):
            import secrets
            callback = request.url.path == "/api/oauth/gmail/callback" and request.method == "GET"
            if not callback and not secrets.compare_digest(request.headers.get("x-coldpilot", ""), token):
                return JSONResponse({"detail": "Desktop session required"}, status_code=403)
            return await call_next(request)

    # ---- exception handlers: turn domain errors into clean JSON -------------------------------
    @app.exception_handler(VaultLocked)
    async def _vault_locked(request: Request, exc: VaultLocked) -> JSONResponse:
        return JSONResponse(status_code=423, content={"detail": str(exc) or "Vault is locked"})

    @app.exception_handler(VaultError)
    async def _vault_error(request: Request, exc: VaultError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(ValueError)
    async def _value_error(request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(KeyError)
    async def _key_error(request: Request, exc: KeyError) -> JSONResponse:
        msg = exc.args[0] if exc.args else "Not found"
        return JSONResponse(status_code=404, content={"detail": str(msg)})

    @app.exception_handler(AllProvidersExhausted)
    async def _all_exhausted(request: Request, exc: AllProvidersExhausted) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": f"All writing providers are unavailable or over quota: {exc}"})

    @app.exception_handler(ModelError)
    async def _model_error(request: Request, exc: ModelError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc) or "Local model is unavailable"})

    @app.exception_handler(CatalogError)
    async def _catalog_error(request: Request, exc: CatalogError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(ResolveError)
    async def _resolve_error(request: Request, exc: ResolveError) -> JSONResponse:
        return JSONResponse(status_code=502, content={"detail": f"Could not resolve the model: {exc}"})

    @app.exception_handler(GGUFError)
    async def _gguf_error(request: Request, exc: GGUFError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": f"Invalid GGUF file: {exc}"})

    @app.exception_handler(DownloadError)
    async def _download_error(request: Request, exc: DownloadError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        # Never leak stack traces or absolute paths to the UI; log the full detail locally.
        log_app("ERROR", "api", "Unhandled API error", {"path": request.url.path, "error": f"{type(exc).__name__}: {str(exc)[:400]}"})
        return JSONResponse(status_code=500, content={"detail": f"Internal error: {type(exc).__name__}"})

    for r in (api_core.router, api_mail.router, api_work.router, api_assist.router, api_models.router, api_leads.router, api_cloud.router):
        app.include_router(r)

    # ---- optional static frontend (dev build / single-process preview) ------------------------
    dist = _frontend_dir()
    if dist is not None:
        assets = dist / "assets"
        if assets.exists():
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa(full_path: str) -> Any:
            if full_path.startswith("api/"):
                raise HTTPException(404, "Not found")
            candidate = (dist / full_path).resolve()
            try:
                if full_path and candidate.is_file() and candidate.is_relative_to(dist.resolve()):
                    return FileResponse(str(candidate))
            except OSError:
                pass
            return FileResponse(str(dist / "index.html"), headers={"Cache-Control": "no-cache"})
    else:
        @app.get("/", include_in_schema=False)
        async def root_json() -> dict[str, Any]:
            return {"name": "ColdPilot backend", "status": "ok", "ui": "Frontend build not found — run the Vite dev server (npm run dev) or build the Tauri app.", "docs": "/api/docs"}

    return app


app = create_app()


def run() -> None:
    import uvicorn

    port = int(os.environ.get("BACKEND_PORT", "17850"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    run()
