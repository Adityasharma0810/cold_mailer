"""Cloud LLM API: Groq/Gemini keys, model discovery, quota meters and limits."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException

from .api_common import as_bool, as_int, ensure_dict, require_unlocked, unlocked
from .db import get_all_settings, log_app
from .llm_router import ROUTER

router = APIRouter()


@router.get("/api/cloud/status")
def cloud_status() -> dict[str, Any]:
    st = ROUTER.status()
    try:
        st["keys"] = ROUTER.key_summaries() if unlocked() else {"groq": [], "gemini": [], "locked": True}
    except Exception:
        st["keys"] = {"groq": [], "gemini": [], "locked": not unlocked()}
    return st


@router.post("/api/cloud/keys")
def cloud_add_key(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    require_unlocked()
    provider = str(payload.get("provider") or "").lower()
    key = str(payload.get("key") or "")
    try:
        count = ROUTER.add_key(provider, key)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    log_app("INFO", "cloud", "API key added", {"provider": provider})
    out = cloud_status()
    out["count"] = count
    return out


@router.delete("/api/cloud/keys/{provider}/{key_id}")
def cloud_remove_key(provider: str, key_id: str) -> dict[str, Any]:
    require_unlocked()
    ROUTER.remove_key(provider, key_id)
    return cloud_status()


@router.post("/api/cloud/refresh-models")
def cloud_refresh_models(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    res = ROUTER.refresh_models(force=as_bool(payload.get("force", True)))
    return {"refresh": res, "models": ROUTER.models_summary(), "status": cloud_status()}


@router.get("/api/cloud/models")
def cloud_models() -> dict[str, Any]:
    return {"models": ROUTER.models_summary(), "ensure": ROUTER.ensure_models()}


@router.post("/api/cloud/models/select")
def cloud_select_model(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Manually pin the preferred discovered model for a provider (still must pass the discovery filter)."""
    payload = ensure_dict(payload)
    provider = str(payload.get("provider") or "").lower()
    model_id = str(payload.get("model_id") or "").strip()
    if provider not in ("groq", "gemini"):
        raise HTTPException(400, "provider must be groq or gemini")
    if not model_id:
        raise HTTPException(400, "model_id is required")
    from .db import db
    from .util import utcnow

    with db() as conn:
        conn.execute("UPDATE cloud_models SET rank=0, refreshed_at=? WHERE provider=? AND model_id=?", (utcnow(), provider, model_id))
        if conn.total_changes == 0:
            pass
    ROUTER._clear_model_cache(provider) if hasattr(ROUTER, "_clear_model_cache") else None
    return {"models": ROUTER.models_summary()}


@router.post("/api/cloud/limits")
def cloud_set_limits(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    provider = str(payload.get("provider") or "").lower()
    if provider not in ("groq", "gemini"):
        raise HTTPException(400, "provider must be groq or gemini")
    limits = {}
    for k in ("rpm", "rpd", "tpm", "tpd"):
        if payload.get(k) not in (None, ""):
            v = as_int(payload[k])
            if v < 1:
                raise HTTPException(400, f"{k} must be positive")
            limits[k] = v
    if not limits:
        raise HTTPException(400, "Provide at least one of rpm, rpd, tpm, tpd")
    res = ROUTER.tracker.set_limits(provider, **limits)
    return {"limits": res, "quota": ROUTER.quota()}


@router.get("/api/cloud/quota")
def cloud_quota() -> dict[str, Any]:
    return ROUTER.quota()


@router.post("/api/cloud/test")
def cloud_test(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    task = str(payload.get("task") or "cold_email")
    messages = [
        {"role": "system", "content": "You are testing a writing model. Reply with a short, friendly one-line confirmation that you are ready to write outreach emails."},
        {"role": "user", "content": str(payload.get("prompt") or "Say hello and confirm you are ready.")},
    ]
    try:
        res = ROUTER.generate(task if task in ("cold_email", "followup", "reply_draft", "rewrite", "subject", "variants") else "cold_email", messages, max_tokens=60, temperature=0.2, allow_local=False)
    except Exception as exc:
        raise HTTPException(503, f"Cloud providers unavailable: {type(exc).__name__}: {str(exc)[:240]}")
    return {"ok": True, "result": res}
