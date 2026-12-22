"""Mail API: sender accounts, Gmail OAuth, inbox threads, alerts, suppression list and watcher controls."""
from __future__ import annotations

import json
import smtplib
import ssl
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import HTMLResponse

from . import accounts as acct
from . import alerts as alerts_mod
from .api_common import as_bool, as_int, bg_enabled, ensure_dict, require_unlocked
from .campaigns import generate_reply_draft, get_draft, list_drafts
from .classifier import CATEGORIES
from .db import db, get_all_settings, log_app, new_id, one, rows, set_setting
from .config import get_paths
from .mail.reader import prepare_reader
from .mail.watcher import WATCHER, apply_label_correction, check_account_once
from .util import utcnow
from .vault import VAULT

router = APIRouter()


# --------------------------------------------------------------------------- accounts
@router.get("/api/accounts")
def accounts_list() -> dict[str, Any]:
    return {"accounts": acct.list_accounts(), "gmail_redirect_uri": acct.gmail_redirect_uri()}


@router.post("/api/accounts")
def accounts_create(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    require_unlocked()
    body = {
        "name": str(payload.get("name") or payload.get("email") or "").strip(),
        "email": str(payload.get("email") or "").strip().lower(),
        "password": str(payload.get("password") or ""),
        "imap_host": str(payload.get("imap_host") or "").strip(), "imap_port": as_int(payload.get("imap_port") or 993), "imap_ssl": as_bool(payload.get("imap_ssl", True)),
        "smtp_host": str(payload.get("smtp_host") or "").strip(), "smtp_port": as_int(payload.get("smtp_port") or 587), "smtp_ssl": as_bool(payload.get("smtp_ssl", False)),
        "username": str(payload.get("username") or "").strip() or str(payload.get("email") or "").strip().lower(),
        "daily_cap": as_int(payload.get("daily_cap") or 30), "warmup_enabled": as_bool(payload.get("warmup_enabled", True)),
        "signature": str(payload.get("signature") or ""), "timezone": str(payload.get("timezone") or "UTC"),
    }
    created = acct.create_imap_account(body)
    return {"account": created}


@router.patch("/api/accounts/{account_id}")
def accounts_update(account_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    if "password" in payload and payload["password"]:
        require_unlocked()
    patch = dict(payload)
    for k in ("imap_port", "smtp_port", "daily_cap"):
        if k in patch and patch[k] is not None:
            patch[k] = as_int(patch[k])
    for k in ("imap_ssl", "smtp_ssl", "warmup_enabled"):
        if k in patch and patch[k] is not None:
            patch[k] = as_bool(patch[k])
    return {"account": acct.update_account(account_id, patch)}


@router.delete("/api/accounts/{account_id}")
def accounts_delete(account_id: str) -> dict[str, Any]:
    return {"deleted": acct.delete_account(account_id)}


@router.post("/api/accounts/{account_id}/test")
def accounts_test(account_id: str) -> dict[str, Any]:
    require_unlocked()
    row = acct.get_account(account_id)
    if not row:
        raise HTTPException(404, "Account not found")
    out: dict[str, Any] = {"imap": {"ok": False, "detail": ""}, "smtp": {"ok": False, "detail": ""}}
    try:
        from .mail.client import MailClient

        with MailClient(row) as c:
            caps = c.capabilities()
            out["imap"] = {"ok": True, "detail": "IMAP login ok", "capabilities": caps, "idle": "IDLE" in caps}
    except Exception as exc:
        out["imap"] = {"ok": False, "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}
    try:
        if row.get("smtp_host"):
            host, port = row["smtp_host"], int(row.get("smtp_port") or 587)
            if as_bool(row.get("smtp_ssl")):
                s: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=15, context=ssl.create_default_context())
            else:
                s = smtplib.SMTP(host, port, timeout=15)
            try:
                s.ehlo()
                if not as_bool(row.get("smtp_ssl")):
                    s.starttls(context=ssl.create_default_context())
                    s.ehlo()
                if row.get("provider") == "gmail":
                    acct.gmail_smtp_login(s, row)
                    out["smtp"] = {"ok": True, "detail": "SMTP XOAUTH2 ok"}
                else:
                    s.login(row.get("username") or row["email"], acct.account_secret(row))
                    out["smtp"] = {"ok": True, "detail": "SMTP login ok"}
            finally:
                try:
                    s.quit()
                except Exception:
                    pass
    except Exception as exc:
        out["smtp"] = {"ok": False, "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}
    with db() as conn:
        if out["imap"]["ok"] and out["smtp"]["ok"]:
            conn.execute("UPDATE accounts SET status='connected' WHERE id=?", (account_id,))
        elif out["imap"]["ok"]:
            conn.execute("UPDATE accounts SET status='imap-ok' WHERE id=?", (account_id,))
        else:
            conn.execute("UPDATE accounts SET status='error' WHERE id=?", (account_id,))
    return out


# --------------------------------------------------------------------------- Gmail OAuth
@router.post("/api/accounts/gmail/app-password")
def gmail_app_password(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    require_unlocked()
    account = acct.connect_personal_gmail(str(payload.get("email") or ""), str(payload.get("app_password") or ""))
    return {"account": account}


@router.post("/api/oauth/gmail/start")
def gmail_start(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    require_unlocked()
    res = acct.start_gmail_oauth(str(payload.get("client_id") or ""), str(payload.get("client_secret") or ""))
    return res


@router.get("/api/oauth/gmail/callback")
def gmail_callback(code: str | None = None, state: str | None = None, error: str | None = None) -> HTMLResponse:
    def page(ok: bool, msg: str) -> HTMLResponse:
        from html import escape
        msg = escape(msg)
        color = "#22c55e" if ok else "#ef4444"
        html = f"""<!doctype html><html><head><meta charset="utf-8"><title>ColdPilot — Gmail</title>
<style>body{{font-family:Segoe UI,system-ui,sans-serif;background:#0b1220;color:#e2e8f0;display:flex;align-items:center;justify-content:center;height:100vh;margin:0}}
.card{{background:#111a2e;border:1px solid #1f2b45;border-radius:14px;padding:28px 32px;max-width:440px;text-align:center}}
h1{{font-size:18px;color:{color};margin:0 0 8px}}p{{color:#94a3b8;font-size:14px;line-height:1.5}}</style></head>
<body><div class="card"><h1>{'Gmail connected' if ok else 'Gmail connection failed'}</h1><p>{msg}</p><p>You can close this window and return to ColdPilot.</p>
<script>try{{window.opener&&window.opener.postMessage({{type:'coldpilot-oauth',ok:{str(ok).lower()}}},'*');}}catch(e){{}}setTimeout(function(){{try{{window.close();}}catch(e){{}}}}, {1400 if ok else 100000});</script></div></body></html>"""
        return HTMLResponse(html)

    try:
        account = acct.handle_gmail_callback(code, state, error)
        return page(True, f"Connected {account.get('email')}. Incoming mail and sending are ready.")
    except Exception as exc:
        log_app("WARNING", "accounts", "Gmail OAuth callback failed", {"error": str(exc)[:200]})
        safe = str(exc).replace("<", "&lt;").replace(">", "&gt;")[:300]
        return page(False, safe)


# --------------------------------------------------------------------------- inbox
def _parse_json_field(v: Any, default: Any) -> Any:
    if v in (None, ""):
        return default
    if isinstance(v, (list, dict)):
        return v
    try:
        return json.loads(v)
    except Exception:
        return default


@router.get("/api/inbox/threads")
def inbox_threads(folder: str | None = None, unread: bool | None = None, category: str | None = None, q: str | None = None, account_id: str | None = None,
                  min_importance: int | None = None, limit: int = Query(100, ge=1, le=500), offset: int = 0) -> dict[str, Any]:
    where, params = ["1=1"], []
    if unread:
        where.append("t.unread=1")
    if category:
        where.append("t.category=?")
        params.append(category)
    if account_id:
        where.append("t.account_id=?")
        params.append(account_id)
    if min_importance is not None:
        where.append("t.importance>=?")
        params.append(min_importance)
    if q:
        where.append("(t.subject LIKE ? OR t.company LIKE ? OR t.summary LIKE ? OR c.email LIKE ? OR c.name LIKE ? OR EXISTS (SELECT 1 FROM messages m WHERE m.thread_id=t.id AND (m.body_text LIKE ? OR m.subject LIKE ? OR m.from_addr LIKE ?)))")
        params += [f"%{q}%"] * 8
    if folder == "archived":
        where.append("t.status='archived'")
    elif folder is None or folder == "open":
        where.append("COALESCE(t.status,'open')!='archived'")
    params += [limit, offset]
    with db() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS n FROM threads t LEFT JOIN contacts c ON c.id=t.contact_id WHERE {' AND '.join(where)}", tuple(params[:-2])).fetchone()["n"]
        ts = rows(conn, f"""SELECT t.*, c.name AS contact_name, c.email AS contact_email, c.role AS contact_role,
                                   (SELECT snippet FROM messages m WHERE m.thread_id=t.id ORDER BY m.date DESC, m.rowid DESC LIMIT 1) AS latest_snippet,
                                   (SELECT m.from_addr FROM messages m WHERE m.thread_id=t.id ORDER BY m.date DESC, m.rowid DESC LIMIT 1) AS latest_from,
                                   (SELECT COUNT(*) FROM messages m WHERE m.thread_id=t.id) AS message_count,
                                   (SELECT COUNT(*) FROM messages m WHERE m.thread_id=t.id AND m.is_read=0 AND m.direction='in') AS unread_messages,
                                   (SELECT COUNT(*) FROM drafts d WHERE d.thread_id=t.id AND d.status='pending') AS pending_drafts,
                                   a.email AS account_email
                            FROM threads t LEFT JOIN contacts c ON c.id=t.contact_id LEFT JOIN accounts a ON a.id=t.account_id
                            WHERE {' AND '.join(where)} ORDER BY t.unread DESC, COALESCE(t.last_message_at, t.created_at) DESC, t.rowid DESC LIMIT ? OFFSET ?""", tuple(params))
    return {"total": total, "threads": ts, "categories": CATEGORIES}


@router.get("/api/inbox/threads/{thread_id}")
def inbox_thread(thread_id: str) -> dict[str, Any]:
    with db() as conn:
        t = one(conn, """SELECT t.*, c.name AS contact_name, c.email AS contact_email, c.role AS contact_role, c.title AS contact_title,
                               l.company AS lead_company, l.domain AS lead_domain, l.website AS lead_website, a.email AS account_email
                        FROM threads t LEFT JOIN contacts c ON c.id=t.contact_id LEFT JOIN leads l ON l.id=t.lead_id LEFT JOIN accounts a ON a.id=t.account_id WHERE t.id=?""", (thread_id,))
        if not t:
            raise HTTPException(404, "Thread not found")
        msgs = rows(conn, "SELECT * FROM messages WHERE thread_id=? ORDER BY date ASC, rowid ASC", (thread_id,))
        for m in msgs:
            m["to_list"] = _parse_json_field(m.get("to_addrs"), [])
            m["refs_list"] = _parse_json_field(m.get("refs"), [])
            c = one(conn, "SELECT * FROM classifications WHERE message_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (m["id"],))
            m["classification"] = c
        d = one(conn, "SELECT * FROM drafts WHERE thread_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (thread_id,))
    raw_dir = get_paths().attachments / "raw"
    for message in msgs:
        prepare_reader(message, raw_dir)
    if d:
        for k in ("fact_check", "spam_check"):
            d[k] = _parse_json_field(d.get(k), {})
    return {"thread": t, "messages": msgs, "draft": d, "categories": CATEGORIES}


@router.post("/api/inbox/threads/{thread_id}/read")
def inbox_mark_read(thread_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    read = as_bool(payload.get("read", True))
    with db() as conn:
        conn.execute("UPDATE threads SET unread=? WHERE id=?", (0 if read else 1, thread_id))
        if read:
            conn.execute("UPDATE messages SET is_read=1 WHERE thread_id=? AND direction='in'", (thread_id,))
    return {"thread_id": thread_id, "unread": not read}


@router.post("/api/inbox/threads/{thread_id}/archive")
def inbox_archive(thread_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    archived = as_bool(payload.get("archived", True))
    with db() as conn:
        conn.execute("UPDATE threads SET status=? WHERE id=?", ("archived" if archived else "open", thread_id))
    return {"thread_id": thread_id, "archived": archived}


@router.delete("/api/inbox/threads/{thread_id}")
def inbox_delete_thread(thread_id: str) -> dict[str, Any]:
    with db() as conn:
        conn.execute("DELETE FROM messages WHERE thread_id=?", (thread_id,))
        conn.execute("DELETE FROM classifications WHERE thread_id=?", (thread_id,))
        cur = conn.execute("DELETE FROM threads WHERE id=?", (thread_id,))
    return {"deleted": cur.rowcount > 0}


@router.post("/api/inbox/threads/{thread_id}/draft-reply")
def inbox_draft_reply(thread_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    draft = generate_reply_draft(thread_id, auto=False, instruction=(str(payload.get("instruction")) if payload.get("instruction") else ""))
    return {"draft": draft}


@router.post("/api/inbox/messages/{message_id}/label")
def inbox_label(message_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    cat = str(payload.get("category") or "")
    imp = payload.get("importance")
    res = apply_label_correction(message_id, cat, as_int(imp) if imp is not None and imp != "" else None)
    return res


@router.get("/api/inbox/status")
def inbox_status() -> dict[str, Any]:
    st = WATCHER.status()
    st["background_enabled"] = bg_enabled()
    with db() as conn:
        st["thread_count"] = conn.execute("SELECT COUNT(*) AS n FROM threads").fetchone()["n"]
        st["message_count"] = conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
        st["unread_threads"] = conn.execute("SELECT COUNT(*) AS n FROM threads WHERE unread=1").fetchone()["n"]
    return st


@router.post("/api/inbox/check")
def inbox_check(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    require_unlocked()
    account_id = payload.get("account_id")
    target = [acct.get_account(account_id)] if account_id else [acct.get_account(a["id"]) for a in acct.list_accounts()]
    target = [a for a in target if a]
    if not target:
        raise HTTPException(400, "No sender accounts are configured yet")
    results = []
    for row in target:
        try:
            res = check_account_once(row["id"], use_llm=True, generate_draft=bool(payload.get("generate_draft", False)))
            results.append({"account_id": row["id"], "email": row["email"], **res})
        except Exception as exc:
            results.append({"account_id": row["id"], "email": row["email"], "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    return {"results": results}


# --------------------------------------------------------------------------- per-person deletion / suppression
@router.get("/api/suppression")
def suppression_list(q: str | None = None, limit: int = 500) -> dict[str, Any]:
    with db() as conn:
        if q:
            rs = rows(conn, "SELECT * FROM suppression WHERE email LIKE ? ORDER BY created_at DESC LIMIT ?", (f"%{q}%", limit))
        else:
            rs = rows(conn, "SELECT * FROM suppression ORDER BY created_at DESC LIMIT ?", (limit,))
        total = conn.execute("SELECT COUNT(*) AS n FROM suppression").fetchone()["n"]
    return {"total": total, "items": rs}


@router.post("/api/suppression")
def suppression_add(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    emails = payload.get("emails")
    email = str(payload.get("email") or "").strip().lower()
    reason = str(payload.get("reason") or "manual")
    items = [e.strip().lower() for e in (emails if isinstance(emails, list) else [email]) if e and "@" in str(e)]
    if not items:
        raise HTTPException(400, "A valid email address is required")
    now = utcnow()
    with db() as conn:
        for e in items:
            conn.execute("INSERT OR REPLACE INTO suppression(email, reason, source, created_at) VALUES (?,?,?,?)", (e, reason, "manual", now))
    return {"added": items}


@router.delete("/api/suppression/{email}")
def suppression_delete(email: str) -> dict[str, Any]:
    with db() as conn:
        cur = conn.execute("DELETE FROM suppression WHERE lower(email)=lower(?)", (email,))
    return {"deleted": cur.rowcount > 0}


@router.delete("/api/inbox/people/{email}")
def inbox_delete_person(email: str, suppress: bool = Query(True)) -> dict[str, Any]:
    """Per-person deletion: erase all threads, messages, classifications and drafts for one correspondent, and suppress them."""
    target = email.strip().lower()
    import re
    if not re.fullmatch(r"[^\s<>@,]+@[^\s<>@,]+\.[^\s<>@,]+", target):
        raise HTTPException(400, "Enter a complete email address")
    boundary = r"[\w.!#$%&'*+/=?^_\x60{|}~@-]"
    address = re.compile("(?<!" + boundary + ")" + re.escape(target) + "(?!" + boundary + ")", re.I)
    with db() as conn:
        conn.create_function("matches_address", 1, lambda text: int(bool(address.search(text or ""))))
        threads = rows(conn, """SELECT DISTINCT t.id FROM threads t LEFT JOIN contacts c ON c.id=t.contact_id LEFT JOIN messages m ON m.thread_id=t.id
                                WHERE lower(c.email)=? OR matches_address(m.from_addr) OR matches_address(m.to_addrs)""", (target,))
        ids = [t["id"] for t in threads]
        removed = {"threads": 0, "messages": 0, "classifications": 0, "drafts": 0}
        for tid in ids:
            conn.execute("DELETE FROM label_corrections WHERE message_id IN (SELECT id FROM messages WHERE thread_id=?)", (tid,))
            conn.execute("DELETE FROM alerts WHERE thread_id=?", (tid,))
            removed["messages"] += conn.execute("DELETE FROM messages WHERE thread_id=?", (tid,)).rowcount
            removed["classifications"] += conn.execute("DELETE FROM classifications WHERE thread_id=?", (tid,)).rowcount
            removed["drafts"] += conn.execute("DELETE FROM drafts WHERE thread_id=?", (tid,)).rowcount
            removed["threads"] += conn.execute("DELETE FROM threads WHERE id=?", (tid,)).rowcount
        for table in ("drafts", "campaign_leads"):
            conn.execute(f"DELETE FROM {table} WHERE contact_id IN (SELECT id FROM contacts WHERE lower(email)=?)", (target,))
        conn.execute("DELETE FROM contacts WHERE lower(email)=?", (target,))
        conn.execute("DELETE FROM provenance WHERE lower(email)=?", (target,))
        if suppress:
            conn.execute("INSERT OR REPLACE INTO suppression(email, reason, source, created_at) VALUES (?,?,?,?)", (target, "deletion-request", "user", utcnow()))
    log_app("INFO", "inbox", "Per-person data deleted", removed)
    return {"email": target, "removed": removed, "suppressed": suppress}


# --------------------------------------------------------------------------- alerts
@router.get("/api/alerts")
def alerts_list(unread_only: bool = False, include_digest: bool = False, limit: int = 100) -> dict[str, Any]:
    items = alerts_mod.list_alerts(unread_only=unread_only, limit=limit)
    for a in items:
        a["channels_list"] = _parse_json_field(a.get("channels"), [])
    if not include_digest:
        items = [a for a in items if a.get("kind") != "digest"]
    return {"alerts": items, "unread_important": alerts_mod.unread_important_count()}


@router.post("/api/alerts/{alert_id}/read")
def alerts_read(alert_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    ok = alerts_mod.mark_read(alert_id, as_bool(payload.get("read", True)))
    return {"ok": ok, "unread_important": alerts_mod.unread_important_count()}


@router.post("/api/alerts/{alert_id}/ack")
def alerts_ack(alert_id: str) -> dict[str, Any]:
    return {"ok": alerts_mod.acknowledge(alert_id), "unread_important": alerts_mod.unread_important_count()}


@router.post("/api/alerts/{alert_id}/snooze")
def alerts_snooze(alert_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    import datetime as _dt

    minutes = max(1, min(60 * 24 * 7, as_int(payload.get("minutes") or 60)))
    until = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")
    return {"ok": alerts_mod.snooze_alert(alert_id, until), "snoozed_until": until, "unread_important": alerts_mod.unread_important_count()}


@router.post("/api/alerts/read-all")
def alerts_read_all() -> dict[str, Any]:
    with db() as conn:
        cur = conn.execute("UPDATE alerts SET read=1 WHERE read=0 AND kind!='digest'")
    return {"updated": cur.rowcount, "unread_important": alerts_mod.unread_important_count()}


@router.get("/api/alerts/digest")
def alerts_digest() -> dict[str, Any]:
    return alerts_mod.build_daily_digest()


@router.post("/api/alerts/digest/send")
def alerts_digest_send(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    res = alerts_mod.send_daily_digest(force=True)
    if res is None:
        res = {"sent": False, "reason": "Already sent today (use the Test button to force a channel test)"}
    return res


@router.get("/api/alerts/settings")
def alerts_settings() -> dict[str, Any]:
    s = get_all_settings()
    out = {k: s.get(k) for k in ("quiet_hours_enabled", "quiet_hours_start", "quiet_hours_end", "daily_digest_time", "alerts_toast", "alerts_spoken", "alerts_telegram", "alerts_ntfy", "telegram_chat_id", "ntfy_topic", "vip_domains", "vip_emails", "tts_voice", "tts_speed", "tts_volume")}
    try:
        from .api_core import _secret_presence

        out["secrets"] = _secret_presence()
    except Exception:
        out["secrets"] = {}
    out["quiet_now"] = alerts_mod.in_quiet_hours()
    return out

