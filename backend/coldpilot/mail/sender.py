"""Sending with compliance footer, caps, warm-up, dry-run, quiet safety rails and plain-text MIME."""
from __future__ import annotations

import datetime as _dt
import smtplib
import ssl
import time
from typing import Any

from ..accounts import account_secret, effective_daily_cap, gmail_access_token, sent_today, increment_stat, xoauth2_string
from ..config import get_paths
from ..db import get_all_settings, log_app
from ..mail.mime import EMAIL_RE, build_message, choose_attachment_mime, normalize_message_id
from ..util import utcnow
from ..vault import VAULT, VaultError

DEFAULT_OPT_OUT = "If you'd rather not hear from me again, reply \"unsubscribe\" and I'll remove your details."
DEFAULT_SENDER_IDENTITY = "I'm reaching out personally from my own small studio."

# Standard-time UTC offsets for recipient-local send windows.  IANA zones are tried first when available.
COUNTRY_UTC_OFFSETS = {
    "united states": -6, "usa": -6, "us": -6, "canada": -5, "united kingdom": 0, "uk": 0, "ireland": 0, "portugal": 0,
    "germany": 1, "france": 1, "spain": 1, "italy": 1, "netherlands": 1, "belgium": 1, "sweden": 1, "norway": 1, "denmark": 1,
    "poland": 1, "czech republic": 1, "austria": 1, "switzerland": 1, "finland": 2, "estonia": 2, "israel": 2, "greece": 2,
    "united arab emirates": 4, "india": 5.5, "singapore": 8, "china": 8, "hong kong": 8, "japan": 9, "south korea": 9,
    "australia": 10, "new zealand": 12, "brazil": -3, "argentina": -3, "mexico": -6, "south africa": 2, "nigeria": 1, "kenya": 3,
}
COUNTRY_ALIASES = {"us": "united states", "usa": "united states", "uk": "united kingdom", "uae": "united arab emirates"}


def _norm_country(country: str | None) -> str:
    c = str(country or "").strip().lower()
    return COUNTRY_ALIASES.get(c, c)


def country_blocked(country: str | None) -> bool:
    if not country:
        return False
    blocked = [str(x).strip().lower() for x in (get_all_settings().get("country_blocklist") or [])]
    c = str(country).strip().lower()
    return c in blocked or _norm_country(c) in [_norm_country(b) for b in blocked]


def recipient_hour(country: str | None = None, tz: str | None = None, now: _dt.datetime | None = None) -> int:
    now = now or _dt.datetime.now(_dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_dt.timezone.utc)
    if tz:
        try:
            from zoneinfo import ZoneInfo

            return now.astimezone(ZoneInfo(tz)).hour
        except Exception:
            pass
    offset = COUNTRY_UTC_OFFSETS.get(_norm_country(country) if country else "", 0)
    local = now.astimezone(_dt.timezone.utc) + _dt.timedelta(hours=offset)
    return local.hour


def within_send_window(country: str | None, tz: str | None, settings: dict[str, Any] | None = None, now: _dt.datetime | None = None) -> bool:
    s = settings or get_all_settings()
    start = int(s.get("send_window_start", 8))
    end = int(s.get("send_window_end", 17))
    hour = recipient_hour(country, tz, now)
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def body_has_footer(body: str, settings: dict[str, Any] | None = None) -> bool:
    s = settings or get_all_settings()
    opt = str(s.get("opt_out_line") or DEFAULT_OPT_OUT)
    return opt.lower() in (body or "").lower()


def append_compliance_footer(body: str, account: dict[str, Any], settings: dict[str, Any] | None = None) -> str:
    """Guarantee every outbound email carries sender identity and an opt-out line."""
    s = settings or get_all_settings()
    opt = str(s.get("opt_out_line") or DEFAULT_OPT_OUT).strip()
    identity = str(s.get("sender_identity") or DEFAULT_SENDER_IDENTITY).strip()
    body = (body or "").rstrip()
    if opt.lower() in body.lower() and (account.get("email", "").lower() in body.lower() or account.get("name", "").lower() in body.lower()):
        return body + "\n"
    lines = [body, "", "--", str(account.get("name") or account.get("email") or "Sender").strip()]
    sig = str(account.get("signature") or "").strip()
    if sig:
        lines.append(sig)
    lines.append(f"{identity} · {account.get('email', '')}".strip(" ·"))
    lines.append(opt)
    return "\n".join(lines).rstrip() + "\n"


def load_attachments(paths: list[str] | None) -> list[tuple[str, bytes, str, str]]:
    out: list[tuple[str, bytes, str, str]] = []
    total = 0
    p = get_paths()
    for raw in paths or []:
        if not raw:
            continue
        path = p.assert_inside(raw)
        if not path.is_file():
            raise FileNotFoundError(f"Attachment not found inside the data root: {raw}")
        data = path.read_bytes()
        total += len(data)
        if total > 20 * 1024 * 1024:
            raise ValueError("Attachments exceed the 20 MB limit")
        mt, st = choose_attachment_mime(path.name)
        out.append((path.name, data, mt, st))
    return out


def check_send_policy(account: dict[str, Any], to_email: str, *, country: str | None = None, now: _dt.datetime | None = None,
                      enforce_window: bool = False) -> str | None:
    """Return a human-readable block reason, or None if sending is allowed."""
    s = get_all_settings()
    if s.get("kill_switch"):
        return "Global kill switch is ON — all sending is paused."
    to_email = (to_email or "").strip().lower()
    if not EMAIL_RE.match(to_email):
        return "Invalid recipient email address."
    from ..db import db

    with db() as conn:
        sup = conn.execute("SELECT reason FROM suppression WHERE email=?", (to_email,)).fetchone()
    if sup:
        return "Recipient is on the suppression list."
    if country_blocked(country):
        return f"Country '{country}' is on the block list."
    cap = effective_daily_cap(account, now)
    used = sent_today(account["id"], now)
    if used >= cap:
        return f"Daily cap reached for this account ({used}/{cap})."
    if enforce_window and str(s.get("send_window_mode", "recipient_local")) != "off":
        if not within_send_window(country, None, s, now):
            return "Outside the recipient's local send window."
    return None


def _send_via_smtp(account: dict[str, Any], raw: bytes, to_email: str, smtp_client: smtplib.SMTP | None = None) -> None:
    host, port = account.get("smtp_host"), int(account.get("smtp_port") or 587)
    if not host:
        raise ValueError("Account has no SMTP host configured")
    security = int(account.get("smtp_ssl") if account.get("smtp_ssl") is not None else 0)
    own = smtp_client is None
    smtp = smtp_client
    if smtp is None:
        if security == 1:
            smtp = smtplib.SMTP_SSL(host, port, timeout=30, context=ssl.create_default_context())
        else:
            smtp = smtplib.SMTP(host, port, timeout=30)
    try:
        if own:
            smtp.ehlo()
        if security == 0 and smtp.has_extn("starttls"):
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        if account.get("provider") == "gmail":
            token = gmail_access_token(account)
            auth = xoauth2_string(account.get("username") or account["email"], token)
            smtp.auth("XOAUTH2", lambda challenge=None: auth)
        else:
            smtp.login(account.get("username") or account["email"], account_secret(account))
        smtp.sendmail(account["email"], [to_email], raw)
    finally:
        if own and smtp is not None:
            try:
                smtp.quit()
            except Exception:
                try:
                    smtp.close()
                except Exception:
                    pass


def send_email(account: dict[str, Any], to_email: str, subject: str, body: str, *, attachments: list[str] | None = None,
               in_reply_to: str | None = None, references: list[str] | None = None, country: str | None = None,
               enforce_window: bool = False, dry_run: bool | None = None, smtp_client: smtplib.SMTP | None = None,
               from_name: str | None = None, now: _dt.datetime | None = None) -> dict[str, Any]:
    """Send (or dry-run) one plain-text email.  Returns a result dict; never raises for policy blocks."""
    s = get_all_settings()
    dry = bool(s.get("dry_run", True)) if dry_run is None else bool(dry_run)
    blocked = check_send_policy(account, to_email, country=country, now=now, enforce_window=enforce_window)
    if blocked:
        return {"status": "blocked", "reason": blocked, "to": to_email}
    # In dry-run mode still honour kill switch and invalid/blocked/over-cap states above, but never open a connection.
    final_body = append_compliance_footer(body, account, s)
    sender_name = from_name if from_name is not None else str(account.get("name") or "")
    attachments_raw = load_attachments(attachments)
    # Message-ID uses the sender's domain; Gmail rewrites it on send, which is fine.
    raw = build_message(from_name=sender_name, from_email=account["email"], to_email=to_email, subject=subject, body_text=final_body,
                        reply_to=account["email"], in_reply_to=in_reply_to, references=references or ([in_reply_to] if in_reply_to else None),
                        attachments=attachments_raw)
    # Extract generated Message-ID for threading.
    import email

    parsed = email.message_from_bytes(raw)
    message_id = str(parsed.get("Message-ID") or "")
    if dry:
        return {"status": "dry_run", "reason": "Dry-run mode — no email was sent.", "to": to_email, "subject": subject, "body": final_body,
                "message_id": message_id, "provider": account.get("provider")}
    try:
        _send_via_smtp(account, raw, to_email, smtp_client=smtp_client)
    except Exception as exc:
        log_app("ERROR", "sender", "Send failed", {"account_id": account.get("id"), "to": to_email, "error": f"{type(exc).__name__}: {exc}"})
        return {"status": "failed", "reason": f"{type(exc).__name__}: {exc}", "to": to_email, "message_id": message_id}
    increment_stat(account["id"], "sent", 1, day=(now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc).date().isoformat())
    log_app("INFO", "sender", "Email sent", {"account_id": account.get("id"), "to": to_email, "subject": subject, "dry_run": False})
    return {"status": "sent", "to": to_email, "subject": subject, "body": final_body, "message_id": message_id, "provider": account.get("provider")}
