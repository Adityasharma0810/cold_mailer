"""Assistant, voice and widget-support API."""
from __future__ import annotations

import base64
import json
import os
import tempfile
from typing import Any

from fastapi import APIRouter, Body, File, Form, HTTPException, UploadFile
from fastapi.responses import Response

from . import alerts as alerts_mod
from . import assistant as asst
from . import voice as voicemod
from .api_common import as_bool, as_float, as_int, ensure_dict, require_unlocked
from .config import get_paths, is_inside
from .db import db, get_all_settings, get_setting, log_app, one, rows, set_setting
from .llama import LLAMA
from .llm_router import ROUTER
from .mail.watcher import WATCHER
from .util import utcnow

router = APIRouter()


# --------------------------------------------------------------------------- assistant
@router.get("/api/assistant/history")
def assistant_history(limit: int = 100) -> dict[str, Any]:
    return {"messages": asst.list_history(max(1, min(500, limit))), "pending": asst.pending_state()}


@router.delete("/api/assistant/history")
def assistant_clear() -> dict[str, Any]:
    n = asst.clear_history()
    set_setting(asst.PENDING_KEY, None)
    return {"cleared": n}


@router.get("/api/assistant/pending")
def assistant_pending() -> dict[str, Any]:
    return {"pending": asst.pending_state()}


@router.post("/api/assistant/message")
def assistant_message(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "Message text is required")
    res = asst.answer(text, via_voice=as_bool(payload.get("via_voice", False)), use_llm=as_bool(payload.get("use_llm", True)))
    res["pending"] = asst.pending_state()
    return res


@router.post("/api/assistant/confirm")
def assistant_confirm(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    res = asst.confirm_pending(as_bool(payload.get("confirmed")), via_voice=as_bool(payload.get("via_voice", False)))
    res["pending"] = asst.pending_state()
    res["history"] = asst.list_history(40)
    return res


@router.get("/api/assistant/tools")
def assistant_tools() -> dict[str, Any]:
    return {"tools": [{"name": t["function"]["name"], "description": t["function"]["description"], "parameters": t["function"]["parameters"],
                       "requires_confirmation": t["function"]["name"] in asst.CONFIRM_REQUIRED} for t in asst.TOOL_SCHEMAS]}


@router.get("/api/assistant/tool-logs")
def assistant_tool_logs(limit: int = 100) -> dict[str, Any]:
    ls = asst.tool_logs(max(1, min(500, limit)))
    for l in ls:
        try:
            l["args"] = json.loads(l.get("args") or "{}")
        except Exception:
            pass
    return {"logs": ls}


@router.post("/api/assistant/ask")
def assistant_ask(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Alias used by the desktop widget / global hotkey flow."""
    return assistant_message(payload)


# --------------------------------------------------------------------------- voice
@router.get("/api/voice/status")
def voice_status() -> dict[str, Any]:
    return {"stt": voicemod.STT.status(), "tts": voicemod.TTS.status(), "settings": {k: get_all_settings().get(k) for k in ("stt_engine", "stt_model", "stt_compute_type", "stt_vad", "always_on_mic", "hotkey", "tts_voice", "tts_speed", "tts_volume", "alerts_spoken")}}


@router.post("/api/voice/transcribe")
async def voice_transcribe(file: UploadFile = File(...), engine: str | None = Form(None), model: str | None = Form(None)) -> dict[str, Any]:
    data = await file.read()
    if not data:
        raise HTTPException(400, "Empty audio upload")
    if len(data) > 40 * 1024 * 1024:
        raise HTTPException(413, "Audio upload is too large (40 MB max)")
    suffix = os.path.splitext(file.filename or "audio.webm")[1].lower() or ".webm"
    if suffix not in (".webm", ".wav", ".mp3", ".ogg", ".m4a", ".mp4", ".flac", ".opus"):
        suffix = ".webm"
    d = get_paths().tmp / "voice"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"mic-{utcnow().replace(':', '').replace('+', '_')}{suffix}"
    path.write_bytes(data)
    try:
        res = voicemod.STT.transcribe(path, engine=engine or None, model=model or None)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    finally:
        # Keep disk tidy: recordings are transient.
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    res["ok"] = True
    return res


@router.post("/api/voice/tts")
def voice_tts(payload: dict[str, Any] = Body(...)) -> Response:
    payload = ensure_dict(payload)
    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "Text is required")
    try:
        wav, engine = voicemod.TTS.synthesize(text, voice=payload.get("voice") or None, speed=payload.get("speed") if payload.get("speed") is not None else None, volume=payload.get("volume") if payload.get("volume") is not None else None)
    except (RuntimeError, ImportError) as exc:
        raise HTTPException(503, f"Text-to-speech is not available yet: {exc}")
    return Response(content=wav, media_type="audio/wav", headers={"X-TTS-Engine": engine, "Cache-Control": "no-store"})


@router.post("/api/voice/tts-chunks")
def voice_tts_chunks(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Sentence-chunk streaming: the client queues each chunk and starts playback of chunk 0 while later ones synthesize."""
    payload = ensure_dict(payload)
    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "Text is required")
    if len(text) > 8000:
        text = text[:8000]
    try:
        chunks = voicemod.TTS.synthesize_chunks(text, voice=payload.get("voice") or None, speed=payload.get("speed") if payload.get("speed") is not None else None, volume=payload.get("volume") if payload.get("volume") is not None else None)
    except (RuntimeError, ImportError) as exc:
        raise HTTPException(503, f"Text-to-speech is not available yet: {exc}")
    out = []
    for i, c in enumerate(chunks):
        out.append({"index": i, "text": c["text"], "engine": c["engine"], "mime": "audio/wav", "audio_base64": base64.b64encode(c["audio"]).decode("ascii")})
    return {"chunks": out, "engine": chunks[0]["engine"] if chunks else None, "count": len(out)}


@router.post("/api/voice/tts-stream")
def voice_tts_stream(payload: dict[str, Any] = Body(...)) -> Response:
    """Single-shot wav (first sentence) for minimal clients; use /tts-chunks for streaming."""
    return voice_tts(payload)


@router.post("/api/voice/download-piper")
def voice_download_piper() -> dict[str, Any]:
    try:
        voicemod.download_voice_model("piper")
    except Exception as exc:
        raise HTTPException(502, f"Piper download failed: {type(exc).__name__}: {str(exc)[:200]}")
    return voicemod.TTS.status()


@router.post("/api/voice/download-kokoro")
def voice_download_kokoro() -> dict[str, Any]:
    try:
        res = voicemod.TTS.download_kokoro_assets()
    except Exception as exc:
        raise HTTPException(502, f"Kokoro download failed: {type(exc).__name__}: {str(exc)[:200]}")
    return {"result": res, "tts": voicemod.TTS.status()}


@router.get("/api/alerts/{alert_id}/speech")
def alert_speech(alert_id: str) -> Response:
    require_unlocked()
    with db() as conn:
        a = one(conn, "SELECT spoken_path FROM alerts WHERE id=?", (alert_id,))
    if not a:
        raise HTTPException(404, "Alert not found")
    p = a.get("spoken_path")
    if not p or not is_inside(get_paths().root, p) or not os.path.exists(p):
        raise HTTPException(404, "No spoken audio is stored for this alert")
    with open(p, "rb") as fh:
        data = fh.read()
    return Response(content=data, media_type="audio/wav", headers={"Cache-Control": "no-store"})


# --------------------------------------------------------------------------- widget support
@router.post("/api/widget/reply-notice")
def claim_reply_notice() -> dict[str, Any]:
    """Consume a burst once, even when the widget refreshes during playback."""
    require_unlocked()
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        settings = get_all_settings()
        allowed = settings.get("alerts_spoken") and not alerts_mod.in_quiet_hours(settings=settings)
        count = conn.execute("""SELECT COUNT(DISTINCT message_id) FROM messages
                                WHERE reply_notice=1 AND is_read=0
                                AND datetime(created_at)>=datetime('now','-2 minutes')""").fetchone()[0]
        conn.execute("UPDATE messages SET reply_notice=0 WHERE reply_notice=1")
    return {"count": count if allowed else 0, "volume": settings.get("tts_volume", 0.9)}


@router.get("/api/widget/state")
def widget_state() -> dict[str, Any]:
    s = get_all_settings()
    now = utcnow()
    today = now[:10]
    with db() as conn:
        pending_voice = one(conn, "SELECT id FROM messages WHERE reply_notice=1 LIMIT 1")
        latest_reply = one(conn, """SELECT thread_id FROM messages WHERE reply_notice IS NOT NULL
                               ORDER BY created_at DESC, rowid DESC LIMIT 1""")
        unread_threads = conn.execute("SELECT COUNT(*) AS n FROM threads WHERE unread=1").fetchone()["n"]
        pending_drafts = conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE status='pending'").fetchone()["n"]
        today_row = one(conn, "SELECT COALESCE(SUM(sent),0) AS sent, COALESCE(SUM(replies),0) AS replies FROM daily_stats WHERE day=?", (today,)) or {}
        latest_alert = one(conn, "SELECT * FROM alerts WHERE kind!='digest' AND (snoozed_until IS NULL OR snoozed_until<=?) ORDER BY created_at DESC, rowid DESC LIMIT 1", (now,))
        flash = one(conn, "SELECT id, title, company, flash_until FROM alerts WHERE flash_until IS NOT NULL AND flash_until>? ORDER BY created_at DESC, rowid DESC LIMIT 1", (now,))
        campaigns = rows(conn, "SELECT id, name, status FROM campaigns WHERE status IN ('active','paused') ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, updated_at DESC LIMIT 6")
    if latest_alert:
        latest_alert.pop("spoken_path", None)
        try:
            latest_alert["channels_list"] = json.loads(latest_alert.get("channels") or "[]")
        except Exception:
            latest_alert["channels_list"] = []
    llama = LLAMA.status()
    slots = {}
    for slot in ("triage", "assistant"):
        st = (llama.get("slots") or {}).get(slot) or {}
        slots[slot] = {"configured_id": (llama.get("slots") or {}).get(slot, {}).get("configured_id"), "effective_id": st.get("effective_id"), "effective_name": st.get("effective_name"), "running": bool(st.get("running")), "tier": next((m.get("tier") for m in llama.get("models") or [] if m.get("id") == st.get("effective_id")), None)}
    models_downloaded = [{"id": m["id"], "name": m["name"], "tier": m["tier"], "downloaded": True, "active_triage": (slots["triage"].get("effective_id") == m["id"]), "active_assistant": (slots["assistant"].get("effective_id") == m["id"])} for m in (llama.get("models") or []) if m.get("downloaded")]
    return {
        "at": now, "dry_run": bool(s.get("dry_run", True)), "kill_switch": bool(s.get("kill_switch", False)),
        "unread_important": alerts_mod.unread_important_count(), "unread_threads": unread_threads, "pending_approvals": pending_drafts,
        "latest_alert": latest_alert, "flash": flash, "today": today_row,
        "jarvis": {"enabled": bool(s.get("alerts_spoken")), "quiet": alerts_mod.in_quiet_hours(settings=s),
                   "volume": s.get("tts_volume", 0.9), "pending": (pending_voice or {}).get("id"),
                   "thread_id": (latest_reply or {}).get("thread_id")},
        "quota": ROUTER.quota(), "slots": slots, "active_model": slots["assistant"].get("effective_name") or slots["assistant"].get("configured_id") or "No model loaded",
        "models": models_downloaded, "campaigns": campaigns, "pending_confirmation": asst.pending_state(),
        "hotkey": s.get("hotkey") or "Ctrl+Alt+Space", "widget_dock": s.get("widget_dock") or "none", "widget_collapsed": bool(s.get("widget_collapsed")),
        "vad": s.get("stt_vad", True), "hotkey_mode": s.get("hotkey_mode") or "push-to-talk",
    }


@router.patch("/api/widget/config")
def widget_config(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    allowed = {"hotkey", "widget_dock", "widget_collapsed", "widget_bounds", "always_on_top", "hotkey_mode"}
    out = {}
    for k, v in payload.items():
        if k not in allowed:
            continue
        if k == "widget_collapsed":
            v = as_bool(v)
        set_setting(k, v)
        out[k] = v
    return {"ok": True, "updated": out, "state": {k: get_setting(k) for k in allowed}}
