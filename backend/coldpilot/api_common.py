"""Shared FastAPI helpers: vault lock gating, background gating and small utilities."""
from __future__ import annotations

import os
import time
from typing import Any

from fastapi import HTTPException

from .vault import VAULT, VaultError, VaultLocked

STARTED_AT = time.time()


def bg_enabled() -> bool:
    return os.environ.get("COLD_PILOT_NO_BACKGROUND", "") not in ("1", "true", "yes")


def unlocked() -> bool:
    try:
        return bool(VAULT.unlocked)
    except Exception:
        return False


def require_unlocked() -> None:
    if not unlocked():
        raise HTTPException(status_code=423, detail="Vault is locked. Enter your passphrase to unlock secrets first.")


def vault_status() -> dict[str, Any]:
    meta: dict[str, Any] = {}
    try:
        meta = VAULT.meta() or {}
    except Exception:
        meta = {}
    return {
        "exists": VAULT.exists(), "unlocked": unlocked(),
        "remembered": VAULT.dpapi_path.exists(),
        "meta": {k: v for k, v in meta.items() if k not in ("salt", "nonce", "ciphertext")},
    }


def ensure_dict(value: Any, name: str = "body") -> dict[str, Any]:
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail=f"{name} must be a JSON object")
    return value


def as_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def as_int(v: Any, default: int | None = None) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        if default is None:
            raise ValueError("Expected an integer")
        return default


def as_float(v: Any, default: float | None = None) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        if default is None:
            raise ValueError("Expected a number")
        return default
