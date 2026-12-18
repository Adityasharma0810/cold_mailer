"""Alerts: toast/widget flash, optional spoken TTS, Telegram, ntfy, quiet hours, VIP and daily digest."""
from __future__ import annotations

import datetime as _dt
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from .config import get_paths
from .db import db, get_all_settings, get_setting, log_app, new_id, one, rows, set_setting
from .util import utcnow
from .vault import VAULT, VaultError

_http_client: httpx.Client | None = None


def _client() -> httpx.Client:
    if _http_client is not None:
        return _http_client
    return httpx.Client(timeout=httpx.Timeout(connect=10, read=15, write=10, pool=5))


def parse_hm(value: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        h, m = str(value).split(":", 1)
        hh, mm = int(h), int(m)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    except Exception:
        pass
    return default


def in_quiet_hours(now: _dt.datetime | None = None, settings: dict[str, Any] | None = None) -> bool:
    s = settings or get_all_settings()
    if not s.get("quiet_hours_enabled"):
        return False
    now = now or _dt.datetime.now()
    sh, sm = parse_hm(s.get("quiet_hours_start", "22:00"), (22, 0))
    eh, em = parse_hm(s.get("quiet_hours_end", "07:00"), (7, 0))
    minutes = now.hour * 60 + now.minute
    start, end = sh * 60 + sm, eh * 60 + em
    if start == end:
        return False
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def is_vip(email: str | None = None, company: str | None = None, settings: dict[str, Any] | None = None) -> bool:
    s = settings or get_all_settings()
    vip_emails = {str(x).strip().lower() for x in (s.get("vip_emails") or [])}
    vip_domains = {str(x).strip().lower().lstrip("@") for x in (s.get("vip_domains") or [])}
    if email:
        e = email.strip().lower()
        if e in vip_emails:
            return True
        dom = e.split("@", 1)[1] if "@" in e else ""
        if dom and dom in vip_domains:
            return True
    if company:
        comp = company.strip().lower()
        if comp in {d.split(".")[0] for d in vip_domains}:
            return True
    return False


def _synthesize_spoken(alert_id: str, text: str) -> str | None:
    try:
        from .voice import TTS

        if TTS.status().get("engine") == "unavailable":
            return None
        wav, _engine = TTS.synthesize(text, volume=None)
        out = get_paths().cache / "alerts"
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"alert-{alert_id}.wav"
        path.write_bytes(wav)
        return str(path)
    except Exception as exc:
        log_app("DEBUG", "alerts", "Spoken alert TTS unavailable", {"error": str(exc)[:200]})
        return None


def _deliver_telegram(text: str, thread_id: str | None = None) -> tuple[bool, str]:
    s = get_all_settings()
    chat_id = str(s.get("telegram_chat_id") or "").strip()
    if not chat_id:
        return False, "Telegram chat ID is not configured"
    try:
        token = VAULT.get("telegram_bot_token")
    except VaultError:
        token = None
    if not token:
        return False, "Telegram bot token is missing from the vault"
    try:
        resp = _client().post(f"https://api.telegram.org/bot{token}/sendMessage", json={
            "chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True,
        })
        if resp.status_code >= 400:
            return False, f"Telegram HTTP {resp.status_code}: {resp.text[:160]}"
        return True, "sent"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _deliver_ntfy(title: str, text: str, thread_id: str | None = None, priority: str = "high") -> tuple[bool, str]:
    s = get_all_settings()
    topic = str(s.get("ntfy_topic") or "").strip().strip("/")
    if not topic:
        return False, "ntfy topic is not configured"
    base = str(s.get("ntfy_server") or "https://ntfy.sh").rstrip("/")
    headers = {"Title": title.encode("utf-8").decode("latin-1", "ignore") or "ColdPilot", "Priority": priority, "Tags": "incoming_envelope"}
    if thread_id:
        headers["Click"] = f"http://127.0.0.1:17850/?thread={thread_id}"
    try:
        resp = _client().post(f"{base}/{topic}", content=text.encode("utf-8"), headers=headers)
        if resp.status_code >= 400:
            return False, f"ntfy HTTP {resp.status_code}: {resp.text[:160]}"
        return True, "sent"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def create_alert(*, kind: str = "important", title: str, body: str = "", summary: str = "", next_action: str = "",
                 company: str = "", thread_id: str | None = None, importance: int = 0, vip: bool = False,
                 force_deliver: bool = False, context: str | None = None) -> dict[str, Any]:
    """Persist an alert and fan it out to enabled channels (respecting quiet hours for non-VIP push)."""
    s = get_all_settings()
    quiet = in_quiet_hours(settings=s) and not vip
    channels: list[str] = ["toast", "widget"]
    alert_id = new_id("alt")
    spoken_path: str | None = None
    spoken_text = f"New {kind.replace('_', ' ')}"
    if company:
        spoken_text = f"New {kind.replace('_', ' ')} from {company}"
    if summary:
        spoken_text += f": {summary}"
    if s.get("alerts_spoken") and not quiet:
        spoken_path = _synthesize_spoken(alert_id, spoken_text)
        if spoken_path:
            channels.append("spoken")
    deliveries: dict[str, Any] = {}
    push_text = f"{title}\n{body or summary}".strip()
    if summary:
        push_text += f"\nSummary: {summary}"
    if next_action:
        push_text += f"\nNext: {next_action}"
    if not quiet or force_deliver or vip:
        if s.get("alerts_telegram") and kind != "digest":
            ok, msg = _deliver_telegram(push_text, thread_id)
            deliveries["telegram"] = {"ok": ok, "detail": msg}
            if ok:
                channels.append("telegram")
        if s.get("alerts_ntfy") and kind != "digest":
            ok, msg = _deliver_ntfy(title, push_text, thread_id)
            deliveries["ntfy"] = {"ok": ok, "detail": msg}
            if ok:
                channels.append("ntfy")
    now = _dt.datetime.now(_dt.timezone.utc)
    flash_until = (now + _dt.timedelta(seconds=12)).isoformat(timespec="seconds") if ("widget" in channels and not quiet) else None
    with db() as conn:
        conn.execute(
            "INSERT INTO alerts(id, kind, title, body, summary, next_action, company, thread_id, importance, channels, read, acknowledged, flash_until, spoken_path, context, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (alert_id, kind, title[:200], body[:2000], summary[:400], next_action[:300], company[:160], thread_id, int(importance),
             json.dumps(channels), 0, 0, flash_until, spoken_path, context, now.isoformat(timespec="seconds")),
        )
    if deliveries:
        log_app("INFO", "alerts", "Alert delivered", {"alert_id": alert_id, "deliveries": {k: v["ok"] for k, v in deliveries.items()}})
    return get_alert(alert_id) | {"deliveries": deliveries} if get_alert(alert_id) else {"id": alert_id}


def get_alert(alert_id: str) -> dict[str, Any] | None:
    with db() as conn:
        row = one(conn, "SELECT * FROM alerts WHERE id=?", (alert_id,))
    return _public(row) if row else None


def _public(row: dict[str, Any]) -> dict[str, Any]:
    a = dict(row)
    try:
        a["channels"] = json.loads(a.get("channels") or "[]")
    except ValueError:
        a["channels"] = []
    a["read"] = bool(a.get("read"))
    a["acknowledged"] = bool(a.get("acknowledged"))
    a["has_speech"] = bool(a.get("spoken_path") and Path(a["spoken_path"]).exists())
    # Never expose the absolute path to clients.
    a.pop("spoken_path", None)
    try:
        a["context"] = json.loads(a["context"]) if a.get("context") else {}
    except ValueError:
        a["context"] = {}
    return a


def list_alerts(*, unread_only: bool = False, limit: int = 100) -> list[dict[str, Any]]:
    with db() as conn:
        q = "SELECT * FROM alerts" + (" WHERE read=0" if unread_only else "") + " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        rs = rows(conn, q, (limit,))
    return [_public(r) for r in rs]


def unread_important_count() -> int:
    with db() as conn:
        return int(conn.execute("SELECT COUNT(*) AS c FROM alerts WHERE read=0 AND kind!='system' AND importance>=70").fetchone()["c"])


def mark_read(alert_id: str, read: bool = True) -> bool:
    with db() as conn:
        cur = conn.execute("UPDATE alerts SET read=? WHERE id=?", (1 if read else 0, alert_id))
        return cur.rowcount > 0


def acknowledge(alert_id: str) -> bool:
    with db() as conn:
        cur = conn.execute("UPDATE alerts SET acknowledged=1, read=1 WHERE id=?", (alert_id,))
        return cur.rowcount > 0


def snooze_alert(alert_id: str, until_iso: str) -> bool:
    with db() as conn:
        cur = conn.execute("UPDATE alerts SET snoozed_until=?, read=1 WHERE id=?", (until_iso, alert_id))
        return cur.rowcount > 0


def on_llama_event(event: dict[str, Any]) -> None:
    """Called by the model manager when an automatic tier fallback happens."""
    create_alert(
        kind="model_fallback", title="Local model fallback", body=event.get("message", "A smaller model is now active."),
        summary=f"{event.get('slot', 'assistant').title()} slot: {event.get('failed_name', 'model')} → {event.get('fallback_name', 'fallback')}",
        next_action="Review the Models & Voice page or lower the context length.", company="ColdPilot", importance=75,
    )


def build_daily_digest(now: _dt.datetime | None = None) -> dict[str, Any]:
    now = now or _dt.datetime.now(_dt.timezone.utc)
    day = now.astimezone(_dt.timezone.utc).date().isoformat()
    with db() as conn:
        sent = int(conn.execute("SELECT COALESCE(SUM(sent),0) AS n FROM daily_stats WHERE day=?", (day,)).fetchone()["n"])
        replies = int(conn.execute("SELECT COUNT(*) AS n FROM messages WHERE direction='in' AND substr(date,1,10)=?", (day,)).fetchone()["n"])
        bounces = int(conn.execute("SELECT COALESCE(SUM(bounces),0) AS n FROM daily_stats WHERE day=?", (day,)).fetchone()["n"])
        pending = int(conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE status='pending'").fetchone()["n"])
        unread_imp = int(conn.execute("SELECT COUNT(*) AS n FROM alerts WHERE read=0 AND importance>=70 AND kind!='digest'").fetchone()["n"])
        important = rows(conn, "SELECT title, summary, company, thread_id FROM alerts WHERE read=0 AND importance>=70 AND kind!='digest' ORDER BY importance DESC, created_at DESC LIMIT 5")
        new_leads = int(conn.execute("SELECT COUNT(*) AS n FROM leads WHERE substr(created_at,1,10)=?", (day,)).fetchone()["n"])
    title = "Daily digest"
    body = f"{day}: {sent} sent, {replies} replies, {bounces} bounces. {pending} drafts awaiting approval. {new_leads} new leads. {unread_imp} important unread alerts."
    top = "; ".join(f"{x['company'] or 'Mail'}: {x['summary'] or x['title']}" for x in important[:3])
    summary = top or "No important unread replies — you're all caught up."
    next_action = f"Review {pending} pending drafts." if pending else "Review your inbox queue."
    return {"title": title, "body": body, "summary": summary, "next_action": next_action, "stats": {"sent": sent, "replies": replies, "bounces": bounces, "pending": pending, "unread_important": unread_imp, "new_leads": new_leads}}


def send_daily_digest(force: bool = False, now: _dt.datetime | None = None) -> dict[str, Any] | None:
    now = now or _dt.datetime.now()
    today = now.date().isoformat()
    s = get_all_settings()
    if not force:
        if str(s.get("last_daily_digest") or "") == today:
            return None
        th, tm = parse_hm(s.get("daily_digest_time", "18:00"), (18, 0))
        if now.hour != th or abs(now.minute - tm) > 2:
            return None
    digest = build_daily_digest()
    alert = create_alert(kind="digest", title=digest["title"], body=digest["body"], summary=digest["summary"],
                         next_action=digest["next_action"], importance=60, force_deliver=True)
    set_setting("last_daily_digest", today)
    # Digest is push-friendly: send via Telegram/ntfy even though create_alert skips those for kind='digest'.
    s = get_all_settings()
    text = f"{digest['title']}\n{digest['body']}\n{digest['summary']}\nNext: {digest['next_action']}"
    if s.get("alerts_telegram"):
        _deliver_telegram(text)
    if s.get("alerts_ntfy"):
        _deliver_ntfy("ColdPilot daily digest", text)
    log_app("INFO", "alerts", "Daily digest created", digest["stats"])
    return alert


class AlertScheduler:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="alert-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        # Initial small delay so startup is never blocked.
        self._stop.wait(5)
        while not self._stop.is_set():
            try:
                send_daily_digest()
            except Exception as exc:
                log_app("ERROR", "alerts", "Digest scheduler error", {"error": str(exc)})
            self._stop.wait(30)


SCHEDULER = AlertScheduler()
