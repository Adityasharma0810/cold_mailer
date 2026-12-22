"""Core API: root info, settings, vault, leak audit, logs, data-folder moves and dashboard."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from . import __version__, accounts as acct
from . import alerts as alerts_mod
from .api_common import STARTED_AT, as_bool, as_float, as_int, bg_enabled, ensure_dict, require_unlocked, unlocked, vault_status
from .campaigns import ENGINE, campaign_stats, list_campaigns
from .config import app_dir, get_paths, is_inside, pointer_file, read_root_pointer, runtime_info, write_root_pointer
from .db import DEFAULT_SETTINGS, db, get_all_settings, get_setting, log_app, one, rows, set_setting
from .discovery import SCHEDULER as DISCOVERY_SCHEDULER, discovery_status
from .leak_audit import AUDITOR
from .llama import LLAMA
from .llm_router import ROUTER
from .mail.watcher import WATCHER
from .util import read_json, utcnow, write_json
from .vault import VAULT, VaultError, VaultLocked

router = APIRouter()

SECRET_SETTING_KEYS = {"telegram_bot_token", "groq_api_key", "gemini_api_key", "github_token", "companies_house_key", "opencorporates_key", "producthunt_token"}
BOOL_KEYS = {k for k, v in DEFAULT_SETTINGS.items() if isinstance(v, bool)}
INT_KEYS = {k for k, v in DEFAULT_SETTINGS.items() if isinstance(v, int) and not isinstance(v, bool)}
FLOAT_KEYS = {k for k, v in DEFAULT_SETTINGS.items() if isinstance(v, float)}
LIST_KEYS = {k for k, v in DEFAULT_SETTINGS.items() if isinstance(v, list)}


EXTRA_DEFAULTS: dict[str, Any] = {"ntfy_server": "https://ntfy.sh", "auto_discovery": True, "discovery_sources": ["hackernews", "producthunt", "ycombinator", "github", "funding_rss", "google_news", "sec_edgar", "companies_house", "opencorporates", "startup_india", "eu_startups", "regional", "duckduckgo", "searxng"]}


def _validate_setting(key: str, value: Any) -> Any:
    if key == "auto_reply_categories":
        from .campaigns import AUTO_REPLY_CATEGORIES
        if not isinstance(value, list) or any(not isinstance(v, str) or v not in AUTO_REPLY_CATEGORIES for v in value):
            raise ValueError("Choose only interested, question or meeting_request for automatic replies")
        return list(dict.fromkeys(value))
    if key in EXTRA_DEFAULTS:
        if isinstance(EXTRA_DEFAULTS[key], bool):
            return as_bool(value)
        if isinstance(EXTRA_DEFAULTS[key], list):
            if isinstance(value, str):
                value = [x.strip() for x in value.split(",") if x.strip()]
            if not isinstance(value, list):
                raise ValueError(f"Setting '{key}' must be a list")
            return [str(x).strip() for x in value if str(x).strip()]
        return value
    if key in BOOL_KEYS:
        return as_bool(value)
    if key in INT_KEYS:
        try:
            return int(value)
        except (TypeError, ValueError):
            raise ValueError(f"Setting '{key}' must be an integer")
    if key in FLOAT_KEYS:
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"Setting '{key}' must be a number")
    if key in LIST_KEYS:
        if isinstance(value, str):
            value = [x.strip() for x in value.split(",") if x.strip()]
        if not isinstance(value, list):
            raise ValueError(f"Setting '{key}' must be a list")
        return [str(x).strip() for x in value if str(x).strip()]
    if key == "tts_speed":
        return max(0.5, min(2.0, float(value)))
    if key == "tts_volume":
        return max(0.0, min(1.0, float(value)))
    if key == "gpu_layers":
        return max(-1, min(999, int(value)))
    if key in ("context_length",):
        return max(1024, min(131072, int(value)))
    if key in ("per_domain_delay_s",):
        return max(0.5, min(60.0, float(value)))
    if key in ("discovery_interval_min", "poll_interval_s"):
        return max(1, int(value))
    if key in ("random_delay_min_s", "random_delay_max_s"):
        return max(0, int(value))
    if key in ("send_window_start", "send_window_end"):
        v = int(value)
        if not 0 <= v <= 24:
            raise ValueError("Send window hour must be 0-23")
        return v
    if key in ("daily_cap",):
        return max(1, min(500, int(value)))
    if key in ("tts_voice", "stt_engine", "stt_model", "hotkey", "widget_dock", "active_route", "searxng_url", "telegram_chat_id", "ntfy_topic", "quiet_hours_start", "quiet_hours_end", "daily_digest_time"):
        return str(value).strip()
    if key in DEFAULT_SETTINGS:
        return value
    raise ValueError(f"Unknown setting '{key}'")


# --------------------------------------------------------------------------- root / health
@router.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "uptime_s": round(time.time() - STARTED_AT, 1), "root": str(get_paths().root), "version": __version__}


@router.get("/api/root")
def root_info() -> dict[str, Any]:
    info = runtime_info()
    p = get_paths()
    info["bootstrap_pointer"] = str(pointer_file())
    info["pointer_root"] = str(read_root_pointer()) if read_root_pointer() else None
    info["app_dir"] = str(app_dir())
    info["background_enabled"] = bg_enabled()
    info["dir_sizes_mb"] = {d: round(_dir_size(p.root / d) / (1024 * 1024), 2) for d in ("data", "config", "logs", "models", "cache", "tmp", "bin", "backups", "crawl_cache")}
    return info


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except OSError:
        pass
    return total


# --------------------------------------------------------------------------- vault
@router.get("/api/vault/status")
def vault_get_status() -> dict[str, Any]:
    return vault_status()


@router.post("/api/vault/init")
def vault_init(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    passphrase = str(payload.get("passphrase") or "")
    if len(passphrase) < 8:
        raise HTTPException(400, "Passphrase must be at least 8 characters")
    if VAULT.exists():
        raise HTTPException(409, "Vault already exists. Unlock it instead.")
    VAULT.initialize(passphrase)
    if as_bool(payload.get("remember")):
        try:
            VAULT.remember_on_this_pc()
        except Exception as exc:
            log_app("WARNING", "vault", "Could not enable remember-on-this-PC", {"error": str(exc)[:160]})
    return vault_status()


@router.post("/api/vault/unlock")
def vault_unlock(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    passphrase = str(payload.get("passphrase") or "")
    if not VAULT.exists():
        raise HTTPException(409, "No vault exists yet. Create one first.")
    try:
        VAULT.unlock(passphrase)
    except VaultError as exc:
        log_app("WARNING", "vault", "Failed unlock attempt", {})
        raise HTTPException(401, str(exc) or "Wrong passphrase")
    if as_bool(payload.get("remember")):
        try:
            VAULT.remember_on_this_pc()
        except Exception as exc:
            log_app("WARNING", "vault", "Could not enable remember-on-this-PC", {"error": str(exc)[:160]})
    return vault_status()


@router.post("/api/vault/lock")
def vault_lock() -> dict[str, Any]:
    VAULT.lock()
    return vault_status()


@router.post("/api/vault/change-passphrase")
def vault_change_passphrase(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    require_unlocked()
    old, new = str(payload.get("old") or ""), str(payload.get("new") or "")
    if len(new) < 8:
        raise HTTPException(400, "New passphrase must be at least 8 characters")
    VAULT.change_passphrase(old, new)
    return vault_status()


@router.post("/api/vault/remember")
def vault_remember(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    require_unlocked()
    ok = VAULT.remember_on_this_pc()
    if not ok:
        raise HTTPException(400, "Windows DPAPI is not available on this machine")
    return vault_status()


@router.post("/api/vault/forget")
def vault_forget() -> dict[str, Any]:
    VAULT.forget_on_this_pc()
    return vault_status()


@router.post("/api/vault/auto-unlock")
def vault_auto_unlock() -> dict[str, Any]:
    ok = False
    if VAULT.exists() and not unlocked():
        try:
            ok = VAULT.unlock_with_dpapi()
        except Exception:
            ok = False
    out = vault_status()
    out["auto_unlocked"] = ok
    return out


# --------------------------------------------------------------------------- settings
@router.get("/api/settings")
def settings_get() -> dict[str, Any]:
    s = get_all_settings()
    s["portable_mode"] = not json.loads(os.environ.get("COLDPILOT_WINDOWS_LINKS", "[]"))
    s.pop("assistant_pending", None)
    return s


@router.patch("/api/settings")
def settings_patch(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    if not payload:
        return get_all_settings()
    clean: dict[str, Any] = {}
    secrets: dict[str, str] = {}
    for k, v in payload.items():
        if k in SECRET_SETTING_KEYS:
            try:
                if v not in (None, ""):
                    secrets[k] = str(v).strip()
                else:
                    VAULT.delete(k if k == "telegram_bot_token" else f"setting:{k}")
            except VaultLocked:
                raise HTTPException(423, "Vault is locked; unlock it before changing API keys or tokens.")
            continue
        if k in ("assistant_pending", "leak_audit_baseline"):
            raise HTTPException(400, f"Setting '{k}' is internal")
        clean[k] = _validate_setting(k, v)
    for k, v in clean.items():
        set_setting(k, v)
    if secrets:
        for k, v in secrets.items():
            VAULT.set(k if k == "telegram_bot_token" else f"setting:{k}", v)
        set_setting("secret_settings", sorted(set((get_setting("secret_settings", []) or []) + list(secrets.keys()))))
    if "kill_switch" in clean:
        # The kill switch halts all outbound sending immediately; resuming clears auto-pauses only when the user asks.
        log_app("WARNING" if clean["kill_switch"] else "INFO", "settings", f"Kill switch {'ENGAGED' if clean['kill_switch'] else 'released'}", {})
        alerts_mod.on_kill_switch_change(bool(clean["kill_switch"])) if hasattr(alerts_mod, "on_kill_switch_change") else None
    if any(k in clean for k in ("alerts_spoken", "tts_voice", "tts_speed", "tts_volume")):
        pass
    out = get_all_settings()
    out["secret_settings"] = _secret_presence()
    return out


def _secret_presence() -> dict[str, bool]:
    keys = sorted(set((get_setting("secret_settings", []) or []) + ["telegram_bot_token", "groq_api_key", "gemini_api_key", "github_token", "companies_house_key", "opencorporates_key"]))
    out: dict[str, bool] = {}
    for k in keys:
        try:
            v = VAULT.get(k if k == "telegram_bot_token" else f"setting:{k}") if unlocked() else None
            out[k] = bool(v)
        except Exception:
            out[k] = False
    return out


@router.get("/api/settings/secrets")
def settings_secrets() -> dict[str, Any]:
    return {"unlocked": unlocked(), "present": _secret_presence()}


@router.post("/api/kill-switch")
def kill_switch(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    on = as_bool(payload.get("on"))
    set_setting("kill_switch", on)
    log_app("WARNING" if on else "INFO", "settings", f"Global kill switch {'ENGAGED' if on else 'released'}", {})
    return {"kill_switch": on, "dry_run": bool(get_setting("dry_run", True))}


@router.post("/api/dry-run")
def dry_run_toggle(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    on = as_bool(payload.get("on"))
    set_setting("dry_run", on)
    return {"dry_run": on}


# --------------------------------------------------------------------------- leak audit
@router.get("/api/leak-audit/status")
def leak_status() -> dict[str, Any]:
    return AUDITOR.status()


@router.post("/api/leak-audit/reset")
def leak_reset() -> dict[str, Any]:
    return AUDITOR.reset()


@router.post("/api/leak-audit/check")
def leak_check() -> dict[str, Any]:
    res = AUDITOR.check(reset=True)
    return res


# --------------------------------------------------------------------------- logs
@router.get("/api/logs")
def logs_get(level: str | None = None, component: str | None = None, q: str | None = None, limit: int = Query(300, ge=1, le=2000)) -> dict[str, Any]:
    p = get_paths()
    entries: list[dict[str, Any]] = []
    files = [p.log_file] + [p.log_file.with_name(p.log_file.name + f".{i}") for i in (1, 2, 3)]
    for f in files:
        if not f.exists():
            continue
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        e = json.loads(line)
                    except ValueError:
                        e = {"ts": "", "level": "INFO", "message": line}
                    entries.append(e)
        except OSError:
            continue
    # Log lines carry either 'component'/'message' or 'logger' + message.
    for e in entries:
        if not e.get("component"):
            e["component"] = str(e.get("logger") or "app").replace("coldpilot.", "")
        if e.get("meta") and not e.get("message"):
            e["message"] = str(e.get("meta"))
    lv = (level or "").upper()
    comp = (component or "").lower()
    ql = (q or "").lower()

    def keep(e: dict[str, Any]) -> bool:
        if lv and lv != "ALL" and str(e.get("level") or "").upper() != lv:
            return False
        if comp and comp != "all" and comp not in str(e.get("component") or "").lower():
            return False
        if ql and ql not in json.dumps(e, default=str).lower():
            return False
        return True

    filtered = [e for e in entries if keep(e)]
    return {"total": len(filtered), "entries": filtered[-limit:][::-1], "file": str(p.log_file), "max_bytes": 5 * 1024 * 1024}


@router.delete("/api/logs")
def logs_clear() -> dict[str, Any]:
    p = get_paths()
    cleared = 0
    for f in [p.log_file] + [p.log_file.with_name(p.log_file.name + f".{i}") for i in (1, 2, 3)]:
        try:
            if f.exists():
                f.write_text("", encoding="utf-8")
                cleared += 1
        except OSError:
            pass
    return {"cleared": cleared}


# --------------------------------------------------------------------------- data folder move
_MOVE_LOCK = threading.Lock()
_MOVE_STATE: dict[str, Any] = {"running": False, "result": None}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


SKIP_TOP = {"tmp", "webview2", "cache"}


@router.get("/api/data-folder/status")
def data_folder_status() -> dict[str, Any]:
    p = get_paths()
    pending = read_json(p.config / "old_root_cleanup.json", None)
    return {"root": str(p.root), "windows_links": json.loads(os.environ.get("COLDPILOT_WINDOWS_LINKS", "[]")),
            "pointer_file": str(pointer_file()), "pointer_root": str(read_root_pointer()) if read_root_pointer() else None,
            "pending_old_root": (pending or {}).get("old_root") if isinstance(pending, dict) else None, "moving": _MOVE_STATE["running"], "result": _MOVE_STATE["result"]}


@router.post("/api/data-folder/move")
def data_folder_move(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    new_root = str(payload.get("new_root") or "").strip()
    if not new_root:
        raise HTTPException(400, "new_root is required")
    if not _MOVE_LOCK.acquire(blocking=False):
        raise HTTPException(409, "A data-folder move is already running")
    try:
        p = get_paths()
        old_root = p.root
        try:
            target = Path(new_root).expanduser().resolve()
        except Exception:
            raise HTTPException(400, "Invalid destination path")
        if is_inside(old_root, target) or target == old_root:
            raise HTTPException(400, "Choose a folder outside the current data folder (moving into a subfolder of itself is not allowed)")
        if target.exists() and any(target.iterdir()):
            raise HTTPException(409, "Destination folder is not empty. Choose an empty or new folder so nothing is overwritten.")
        if target.drive.lower() != old_root.drive.lower() and os.name == "nt":
            pass  # cross-drive copies work with shutil.copy2
        _MOVE_STATE["running"] = True
        log_app("INFO", "data-folder", "Starting data-folder move", {"from": str(old_root), "to": str(target)})
        # Flush DB to disk before copying.
        with db() as conn:
            try:
                conn.execute("PRAGMA wal_checkpoint(FULL)")
            except Exception:
                pass
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(400, f"Cannot create destination: {exc}")
        copied: list[tuple[str, str, int]] = []
        skipped: list[str] = []
        errors: list[str] = []
        manifest: dict[str, dict[str, Any]] = {}
        for top in sorted(os.listdir(old_root)):
            src_top = old_root / top
            if src_top.is_symlink() or src_top.is_junction() or top in SKIP_TOP or top == "old_root_cleanup.json":
                skipped.append(top)
                continue
            if src_top.is_file():
                files = [src_top]
            else:
                files = []
                for r, _d, fs in os.walk(src_top):
                    _d[:] = [d for d in _d if not (Path(r) / d).is_symlink() and not (Path(r) / d).is_junction()]
                    for f in fs:
                        fp = Path(r) / f
                        # Skip sqlite WAL/SHM sidecars; the DB is checkpointed above.
                        if fp.is_symlink() or fp.name.endswith(("-wal", "-shm", "-journal")):
                            continue
                        files.append(fp)
            for fp in files:
                rel = fp.relative_to(old_root)
                dst = target / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.copy2(fp, dst)
                    copied.append((str(rel), _sha256(fp), fp.stat().st_size))
                except OSError as exc:
                    errors.append(f"{rel}: {exc}")
        if errors:
            _MOVE_STATE["result"] = {"ok": False, "stage": "copy", "errors": errors[:20], "new_root": str(target)}
            raise HTTPException(500, "Copy failed: " + "; ".join(errors[:3]))
        # Verify checksums of every copied file.
        mismatches: list[str] = []
        for rel, digest, size in copied:
            dst = target / rel
            try:
                if not dst.exists() or dst.stat().st_size != size or _sha256(dst) != digest:
                    mismatches.append(rel)
            except OSError:
                mismatches.append(rel)
        if mismatches:
            _MOVE_STATE["result"] = {"ok": False, "stage": "verify", "mismatches": mismatches[:20], "new_root": str(target)}
            raise HTTPException(500, f"Checksum verification failed for {len(mismatches)} file(s); nothing was switched. Old data is untouched.")
        # Switch: write the pointer beside the exe/project and remember the old root for optional cleanup.
        marker = {"old_root": str(old_root), "moved_at": utcnow(), "files": len(copied), "bytes": sum(s for _, _, s in copied)}
        write_json(target / "config" / "old_root_cleanup.json", marker)
        write_json(target / "config" / "bootstrap.json", {"root": str(target), "moved_from": str(old_root), "updated_at": utcnow()})
        if not (target / "ColdPilot.exe").is_file():
            write_root_pointer(target)
        # Save a list of old-root artifacts so cleanup only deletes what ColdPilot created.
        write_json(target / "config" / "old_root_manifest.json", {"root": str(old_root), "top_level": sorted(os.listdir(old_root))})
        result = {"ok": True, "old_root": str(old_root), "new_root": str(target), "files_copied": len(copied), "bytes_copied": sum(s for _, _, s in copied),
                  "skipped_transient": skipped, "verified": True, "restart_required": True, "pointer_file": str(pointer_file()),
                  "old_root_kept": True, "message": "Data copied and verified. ColdPilot will restart using the new folder; the old folder is kept until you choose to delete it."}
        _MOVE_STATE["result"] = result
        log_app("INFO", "data-folder", "Data-folder move completed and verified", {"to": str(target), "files": len(copied)})
        return result
    finally:
        _MOVE_STATE["running"] = False
        _MOVE_LOCK.release()


@router.post("/api/data-folder/cleanup-old")
def data_folder_cleanup_old(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    confirm = as_bool(payload.get("confirm"))
    p = get_paths()
    marker = read_json(p.config / "old_root_cleanup.json", None)
    if not isinstance(marker, dict) or not marker.get("old_root"):
        raise HTTPException(404, "There is no previous data folder waiting to be removed.")
    old_root = Path(marker["old_root"]).resolve()
    if is_inside(old_root, app_dir()) or is_inside(p.root, old_root):
        raise HTTPException(409, "Refusing to remove an application or active data directory")
    if is_inside(old_root, p.root) or old_root == p.root or not old_root.exists():
        raise HTTPException(409, "The old folder path is not safe to remove, or it no longer exists.")
    if not confirm:
        raise HTTPException(400, "Set confirm=true to permanently delete the old data folder")
    manifest = read_json(p.config / "old_root_manifest.json", {}) or {}
    allowed = set(manifest.get("top_level") or [])
    # Only delete if the old folder still looks like a ColdPilot root created by us.
    try:
        names = set(os.listdir(old_root))
    except OSError as exc:
        raise HTTPException(500, f"Cannot read old folder: {exc}")
    looks_like_root = {"data", "config"} <= names and (old_root / "data" / "coldpilot.db").exists()
    if not looks_like_root:
        raise HTTPException(409, "The old folder no longer looks like a ColdPilot data folder; refusing to delete it. Remove it manually if you are sure.")
    if allowed and not (names <= allowed):
        extra = sorted(names - allowed)
        raise HTTPException(409, "The old folder contains files ColdPilot did not create: " + ", ".join(extra[:5]) + ". Delete them manually if you are sure.")
    deadline = time.time() + 30
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            shutil.rmtree(old_root)
            last_err = None
            break
        except OSError as exc:
            last_err = exc
            time.sleep(0.5)
    if last_err is not None:
        raise HTTPException(409, f"Could not fully remove the old folder (is ColdPilot still using it?): {last_err}")
    try:
        (p.config / "old_root_cleanup.json").unlink()
    except OSError:
        pass
    return {"ok": True, "deleted": str(old_root)}


# --------------------------------------------------------------------------- dashboard
@router.get("/api/dashboard")
def dashboard() -> dict[str, Any]:
    s = get_all_settings()
    now = utcnow()
    today = now[:10]
    with db() as conn:
        unread_threads = conn.execute("SELECT COUNT(*) AS n FROM threads WHERE unread=1").fetchone()["n"]
        pending = conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE status='pending'").fetchone()["n"]
        approved = conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE status='approved'").fetchone()["n"]
        leads_n = conn.execute("SELECT COUNT(*) AS n FROM leads").fetchone()["n"]
        contacts_n = conn.execute("SELECT COUNT(*) AS n FROM contacts").fetchone()["n"]
        sent_today = conn.execute("SELECT COALESCE(SUM(sent),0) AS n FROM daily_stats WHERE day=?", (today,)).fetchone()["n"]
        replies_today = conn.execute("SELECT COALESCE(SUM(replies),0) AS n FROM daily_stats WHERE day=?", (today,)).fetchone()["n"]
        sent_week = conn.execute("SELECT COALESCE(SUM(sent),0) AS n FROM daily_stats WHERE day>=?", (now[:10][:8] + "01",)).fetchone()["n"]
        sent_total = conn.execute("SELECT COALESCE(SUM(sent),0) AS n FROM daily_stats").fetchone()["n"]
        bounces_total = conn.execute("SELECT COALESCE(SUM(bounces),0) AS n FROM daily_stats").fetchone()["n"]
        complaints_total = conn.execute("SELECT COALESCE(SUM(complaints),0) AS n FROM daily_stats").fetchone()["n"]
        suppression_n = conn.execute("SELECT COUNT(*) AS n FROM suppression").fetchone()["n"]
        today_row = one(conn, "SELECT COALESCE(SUM(sent),0) AS sent, COALESCE(SUM(replies),0) AS replies, COALESCE(SUM(bounces),0) AS bounces, COALESCE(SUM(complaints),0) AS complaints FROM daily_stats WHERE day=?", (today,)) or {}
        recent_alerts = rows(conn, "SELECT * FROM alerts WHERE kind!='digest' ORDER BY created_at DESC, rowid DESC LIMIT 8")
        recent_threads = rows(conn, """SELECT t.*, c.name AS contact_name, c.email AS contact_email,
                                             (SELECT m.from_addr FROM messages m WHERE m.thread_id=t.id ORDER BY m.date DESC, m.rowid DESC LIMIT 1) AS latest_from,
                                             (SELECT snippet FROM messages m WHERE m.thread_id=t.id ORDER BY m.date DESC, m.rowid DESC LIMIT 1) AS latest_snippet,
                                             (SELECT COUNT(*) FROM messages m WHERE m.thread_id=t.id AND m.is_read=0 AND m.direction='in') AS unread_messages
                                      FROM threads t LEFT JOIN contacts c ON c.id=t.contact_id ORDER BY t.last_seen DESC, t.last_message_at DESC, t.rowid DESC LIMIT 8""".replace("t.last_seen DESC,", ""))
        stats_days = rows(conn, "SELECT day, SUM(sent) AS sent, SUM(replies) AS replies, SUM(bounces) AS bounces FROM daily_stats GROUP BY day ORDER BY day DESC LIMIT 14")
    campaigns = list_campaigns()
    for c in campaigns[:6]:
        c["stats"] = campaign_stats(c["id"])
    quota = ROUTER.quota()
    llama = LLAMA.status()
    slots = {}
    for slot in ("triage", "assistant"):
        st = (llama.get("slots") or {}).get(slot) or {}
        slots[slot] = {"configured": (llama.get("slots") or {}).get(slot, {}).get("configured_id") or s.get(f"{slot}_model_id"), "effective": st.get("effective_id"), "running": bool(st.get("running")), "effective_name": st.get("effective_name"), "fallback": st.get("fallback")}
    return {
        "at": now, "dry_run": bool(s.get("dry_run", True)), "kill_switch": bool(s.get("kill_switch", False)), "onboarding_complete": bool(s.get("onboarding_complete", False)),
        "counts": {"unread_threads": unread_threads, "pending_approvals": pending, "approved_unsent": approved, "leads": leads_n, "contacts": contacts_n,
                   "sent_today": sent_today, "replies_today": replies_today, "bounces_total": bounces_total, "complaints_total": complaints_total, "suppression": suppression_n,
                   "sent_this_month": sent_week, "sent_all_time": sent_total},
        "today": today_row, "campaigns": campaigns[:6], "recent_alerts": recent_alerts, "recent_threads": recent_threads,
        "trend": list(reversed(stats_days)), "quota": quota, "models": {"slots": slots, "hardware": llama.get("hardware"), "runtime": llama.get("runtime")},
        "accounts": acct.list_accounts(), "watcher": WATCHER.status() if bg_enabled() else {"enabled": False}, "discovery": discovery_status() | {"jobs": []},
        "vault": vault_status(), "auditor": AUDITOR.status(), "alerts_unread_important": alerts_mod.unread_important_count(),
    }


@router.post("/api/onboarding/complete")
def onboarding_complete() -> dict[str, Any]:
    set_setting("onboarding_complete", True)
    return {"onboarding_complete": True}

