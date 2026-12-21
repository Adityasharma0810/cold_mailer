"""Sender accounts: generic IMAP/SMTP with app passwords, Gmail via OAuth, daily caps & warm-up."""
from __future__ import annotations

import datetime as _dt
import imaplib
import smtplib
import ssl
import json
import re
import threading
import time
import urllib.parse
from typing import Any

import httpx

from .config import get_paths
from .db import db, log_app, new_id, one, rows
from .mail.mime import EMAIL_RE
from .util import utcnow
from .vault import VAULT, VaultError, VaultLocked

BACKEND_PORT = 17850
GMAIL_REDIRECT_URI = f"http://127.0.0.1:{BACKEND_PORT}/api/oauth/gmail/callback"
GMAIL_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GMAIL_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GMAIL_SCOPES = "https://mail.google.com/ openid email"
WARMUP_RAMP = [5, 10, 15, 20, 25, 30]
SMTP_SECURITY = {0: "starttls", 1: "ssl", 2: "plain"}

# Test seam: tests can swap in an httpx.Client with a MockTransport.
_http_client: httpx.Client | None = None


def _client() -> httpx.Client:
    if _http_client is not None:
        return _http_client
    return httpx.Client(timeout=httpx.Timeout(connect=20, read=40, write=20, pool=10), follow_redirects=True)


def _today_utc(now: _dt.datetime | None = None) -> _dt.date:
    return (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc).date()


def account_public(row: dict[str, Any], now: _dt.datetime | None = None) -> dict[str, Any]:
    a = dict(row)
    a.pop("secret_ref", None)
    a["smtp_security"] = SMTP_SECURITY.get(int(a.get("smtp_ssl") or 0), "starttls")
    a["has_secret"] = bool(row.get("secret_ref"))
    a["daily_cap"] = int(a.get("daily_cap") or 30)
    a["warmup_enabled"] = bool(a.get("warmup_enabled"))
    a["cap_today"] = effective_daily_cap(row, now)
    a["sent_today"] = sent_today(row["id"], now)
    a["remaining_today"] = max(0, a["cap_today"] - a["sent_today"])
    return a


def list_accounts() -> list[dict[str, Any]]:
    with db() as conn:
        rs = rows(conn, "SELECT * FROM accounts ORDER BY created_at ASC")
    return [account_public(r) for r in rs]


def get_account(account_id: str) -> dict[str, Any] | None:
    with db() as conn:
        return one(conn, "SELECT * FROM accounts WHERE id=?", (account_id,))


def effective_daily_cap(account: dict[str, Any], now: _dt.datetime | None = None) -> int:
    """Daily cap with a gentle warm-up ramp (5,10,15,20,25,30) capped by the account's own daily_cap."""
    cap = int(account.get("daily_cap") or 30)
    if not account.get("warmup_enabled"):
        return cap
    today = _today_utc(now)
    start_raw = account.get("warmup_start") or account.get("created_at") or today.isoformat()
    try:
        start = _dt.date.fromisoformat(str(start_raw)[:10])
    except ValueError:
        start = today
    day_index = max(0, (today - start).days)
    ramp_cap = WARMUP_RAMP[min(day_index, len(WARMUP_RAMP) - 1)]
    return max(1, min(cap, ramp_cap))


def sent_today(account_id: str, now: _dt.datetime | None = None) -> int:
    day = _today_utc(now).isoformat()
    with db() as conn:
        val = conn.execute("SELECT sent FROM daily_stats WHERE day=? AND account_id=?", (day, account_id)).fetchone()
    return int(val["sent"]) if val else 0


def increment_stat(account_id: str, field_name: str, amount: int = 1, day: str | None = None) -> None:
    assert field_name in ("sent", "replies", "bounces", "complaints")
    day = day or _today_utc().isoformat()
    with db() as conn:
        conn.execute(
            f"INSERT INTO daily_stats(day, account_id, {field_name}) VALUES (?,?,?) "
            f"ON CONFLICT(day, account_id) DO UPDATE SET {field_name}={field_name}+excluded.{field_name}",
            (day, account_id, amount),
        )


def _data_paths() -> tuple[str, int, int, str, int, int]:
    return ("", 993, 1, "", 587, 0)


def connect_personal_gmail(email: str, app_password: str) -> dict[str, Any]:
    """Check both logins over verified TLS before storing a personal Gmail account."""
    email = email.strip().lower()
    password = "".join(app_password.split())
    if not EMAIL_RE.fullmatch(email) or email.split("@")[-1] not in {"gmail.com", "googlemail.com"}:
        raise ValueError("Use your full personal Gmail address.")
    if not re.fullmatch(r"[a-zA-Z0-9]{16}", password):
        raise ValueError("Enter the 16-character app password created by Google. Never enter your normal password.")
    if not VAULT.unlocked:
        raise VaultLocked("Unlock your vault before connecting Gmail.")
    with db() as conn:
        if one(conn, "SELECT id FROM accounts WHERE lower(email)=?", (email,)):
            raise ValueError("This address is already saved. Use Test connection on the existing account.")
    context = ssl.create_default_context()
    stage = "IMAP"
    try:
        with imaplib.IMAP4_SSL("imap.gmail.com", 993, ssl_context=context, timeout=20) as inbox:
            inbox.login(email, password)
        stage = "SMTP"
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=20) as smtp:
            smtp.login(email, password)
    except (imaplib.IMAP4.error, smtplib.SMTPAuthenticationError):
        raise ValueError(f"Gmail rejected the {stage} login. Check the Gmail address and generate a new app password for that same account.") from None
    except OSError:
        raise ValueError(f"Could not reach Gmail over a secure {stage} connection. Check your network and retry.") from None
    account = create_imap_account({"email": email, "password": password, "imap_host": "imap.gmail.com",
                                   "imap_port": 993, "imap_ssl": True, "smtp_host": "smtp.gmail.com",
                                   "smtp_port": 465, "smtp_ssl": True})
    with db() as conn:
        conn.execute("UPDATE accounts SET status='connected' WHERE id=?", (account["id"],))
    return {**account, "status": "connected"}


def create_imap_account(payload: dict[str, Any]) -> dict[str, Any]:
    """Create a generic IMAP/SMTP account and store its app password in the encrypted vault."""
    email = str(payload.get("email") or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise ValueError("Enter a valid sender email address")
    password = str(payload.get("password") or "")
    if not password:
        raise ValueError("An app password is required")
    if not VAULT.unlocked:
        raise VaultLocked("Unlock the secrets vault before adding an account")
    imap_host = str(payload.get("imap_host") or "").strip()
    smtp_host = str(payload.get("smtp_host") or "").strip()
    if not imap_host or not smtp_host:
        raise ValueError("IMAP and SMTP host names are required")
    aid = new_id("acct")
    secret_ref = f"account:{aid}:password"
    try:
        VAULT.set(secret_ref, password)
    except VaultLocked:
        raise
    now = utcnow()
    row = {
        "id": aid, "name": str(payload.get("name") or email.split("@")[0]).strip(), "email": email, "provider": "imap",
        "imap_host": imap_host, "imap_port": int(payload.get("imap_port") or 993), "imap_ssl": 1 if payload.get("imap_ssl", True) else 0,
        "smtp_host": smtp_host, "smtp_port": int(payload.get("smtp_port") or 587),
        "smtp_ssl": int(payload.get("smtp_ssl") if payload.get("smtp_ssl") is not None else (2 if int(payload.get("smtp_port") or 587) == 1025 else 0)),
        "username": str(payload.get("username") or email), "secret_ref": secret_ref, "status": "configured",
        "daily_cap": int(payload.get("daily_cap") or 30), "warmup_enabled": 1 if payload.get("warmup_enabled", True) else 0,
        "warmup_start": now[:10], "signature": str(payload.get("signature") or ""), "timezone": str(payload.get("timezone") or "UTC"),
        "created_at": now,
    }
    with db() as conn:
        conn.execute(
            "INSERT INTO accounts(id, name, email, provider, imap_host, imap_port, imap_ssl, smtp_host, smtp_port, smtp_ssl, username, secret_ref, status, daily_cap, warmup_enabled, warmup_start, signature, timezone, created_at) "
            "VALUES (:id,:name,:email,:provider,:imap_host,:imap_port,:imap_ssl,:smtp_host,:smtp_port,:smtp_ssl,:username,:secret_ref,:status,:daily_cap,:warmup_enabled,:warmup_start,:signature,:timezone,:created_at)",
            row,
        )
    log_app("INFO", "accounts", "Added IMAP/SMTP account", {"account_id": aid, "email": email})
    return account_public(row)


def update_account(account_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    row = get_account(account_id)
    if not row:
        raise KeyError("Account not found")
    allowed = {"name", "imap_host", "imap_port", "imap_ssl", "smtp_host", "smtp_port", "smtp_ssl", "username", "daily_cap", "warmup_enabled", "signature", "timezone"}
    updates: dict[str, Any] = {}
    for k, v in patch.items():
        if k in allowed:
            updates[k] = int(v) if k in ("imap_port", "imap_ssl", "smtp_port", "smtp_ssl", "daily_cap", "warmup_enabled") else v
    if "password" in patch and patch["password"]:
        if row["provider"] != "imap":
            raise ValueError("Gmail accounts are authenticated with OAuth, not a password")
        VAULT.set(row["secret_ref"] or f"account:{account_id}:password", str(patch["password"]))
    if updates:
        sets = ",".join(f"{k}=?" for k in updates)
        with db() as conn:
            conn.execute(f"UPDATE accounts SET {sets} WHERE id=?", [*updates.values(), account_id])
    return account_public(get_account(account_id) or row)


def delete_account(account_id: str) -> bool:
    row = get_account(account_id)
    if not row:
        return False
    for name in (f"account:{account_id}:password", f"account:{account_id}:oauth"):
        try:
            VAULT.delete(name)
        except VaultError:
            pass
    with db() as conn:
        conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))
    return True


def account_secret(account: dict[str, Any]) -> str:
    ref = account.get("secret_ref") or f"account:{account['id']}:password"
    val = VAULT.get(ref)
    if val is None:
        raise VaultError("Account credentials are missing from the vault")
    if isinstance(val, dict):
        raise VaultError("This account uses OAuth, not a password")
    return str(val)


# ---------------------------------------------------------------------------
# Gmail OAuth (installed-app flow, loopback redirect to the local backend)
# ---------------------------------------------------------------------------
def gmail_redirect_uri() -> str:
    return GMAIL_REDIRECT_URI


def start_gmail_oauth(client_id: str, client_secret: str) -> dict[str, str]:
    client_id = (client_id or "").strip()
    client_secret = (client_secret or "").strip()
    if not client_id or not client_secret:
        raise ValueError("Google OAuth Client ID and Client Secret are required")
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.apps\.googleusercontent\.com", client_id):
        raise ValueError("Enter the OAuth client ID from Google Cloud. It ends in .apps.googleusercontent.com.")
    if not VAULT.unlocked:
        raise VaultLocked("Unlock the secrets vault first")
    import secrets

    state = secrets.token_urlsafe(24)
    VAULT.set(f"gmail_oauth:{state}", {"client_id": client_id, "client_secret": client_secret, "created_at": utcnow()})
    params = {
        "client_id": client_id, "redirect_uri": GMAIL_REDIRECT_URI, "response_type": "code",
        "scope": GMAIL_SCOPES, "access_type": "offline", "prompt": "select_account consent", "state": state,
    }
    return {"auth_url": f"{GMAIL_AUTH_URL}?{urllib.parse.urlencode(params)}", "redirect_uri": GMAIL_REDIRECT_URI, "state": state}


def handle_gmail_callback(code: str | None, state: str | None, error: str | None = None) -> dict[str, Any]:
    if not state or (not code and not error):
        raise ValueError("This is the return address for Google. Start in ColdPilot under Accounts → Continue to Google and keep the app open until sign-in finishes.")
    pending = VAULT.get(f"gmail_oauth:{state}")
    if not isinstance(pending, dict):
        raise ValueError("Unknown or expired OAuth state; start the Gmail connection again")
    try:
        VAULT.delete(f"gmail_oauth:{state}")
    except VaultError:
        pass
    if error:
        guidance = {
            "access_denied": "Google access was denied. If your Google Cloud project is in Testing, add this Gmail address under Audience → Test users. Retry with that account.",
            "admin_policy_enforced": "Your organization restricts this app. Contact your Google Workspace administrator.",
            "org_internal": "This Google Cloud project only accepts users in its organization. Check the project's Audience.",
            "redirect_uri_mismatch": "Register the exact redirect address shown in ColdPilot for your Google web client.",
        }
        raise ValueError(guidance.get(error, "Google did not authorize this client. Check the app's audience and Gmail permissions in Google Cloud."))
    if not code:
        raise ValueError("Google did not return an authorization code. Restart sign-in from ColdPilot.")
    client = _client()
    resp = client.post(GMAIL_TOKEN_URL, data={
        "code": code, "client_id": pending["client_id"], "client_secret": pending["client_secret"],
        "redirect_uri": GMAIL_REDIRECT_URI, "grant_type": "authorization_code",
    })
    if resp.status_code >= 400:
        raise ValueError("Google could not exchange the sign-in code. Verify your client ID, secret and registered redirect address, then start a fresh sign-in.")
    tok = resp.json()
    access = tok.get("access_token")
    refresh = tok.get("refresh_token")
    if not access:
        raise ValueError("Google did not return an access token")
    if tok.get("scope") and "https://mail.google.com/" not in tok["scope"].split():
        raise ValueError("Gmail access was not granted. The inbox and sending features need the Gmail mail permission.")
    user = client.get(GMAIL_USERINFO_URL, headers={"Authorization": f"Bearer {access}"})
    if user.status_code >= 400:
        raise ValueError("Google did not return your account profile. Check the email permission and sign in again.")
    prof = user.json()
    email = str(prof.get("email") or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise ValueError("Google profile did not include a valid email address")
    now = utcnow()
    with db() as conn:
        existing = one(conn, "SELECT * FROM accounts WHERE provider='gmail' AND email=?", (email,))
    aid = existing["id"] if existing else new_id("acct")
    secret_ref = f"account:{aid}:oauth"
    if not refresh and existing:
        old = VAULT.get(secret_ref, {}) or {}
        refresh = old.get("refresh_token")
    if not refresh:
        raise ValueError("Google did not return a refresh token. Remove ColdPilot from your Google account permissions and try again.")
    VAULT.set(secret_ref, {
        "refresh_token": refresh, "access_token": access, "expires_at": time.time() + float(tok.get("expires_in") or 3600) - 60,
        "client_id": pending["client_id"], "client_secret": pending["client_secret"], "scope": tok.get("scope") or GMAIL_SCOPES, "email": email,
    })
    if existing:
        with db() as conn:
            conn.execute("UPDATE accounts SET secret_ref=?, status='connected' WHERE id=?", (secret_ref, aid))
        log_app("INFO", "accounts", "Reconnected Gmail account", {"account_id": aid, "email": email})
    else:
        row = {
            "id": aid, "name": str(prof.get("name") or email.split("@")[0]), "email": email, "provider": "gmail",
            "imap_host": "imap.gmail.com", "imap_port": 993, "imap_ssl": 1, "smtp_host": "smtp.gmail.com", "smtp_port": 587, "smtp_ssl": 0,
            "username": email, "secret_ref": secret_ref, "status": "connected", "daily_cap": 30, "warmup_enabled": 1,
            "warmup_start": now[:10], "signature": "", "timezone": "UTC", "created_at": now,
        }
        with db() as conn:
            conn.execute(
                "INSERT INTO accounts(id, name, email, provider, imap_host, imap_port, imap_ssl, smtp_host, smtp_port, smtp_ssl, username, secret_ref, status, daily_cap, warmup_enabled, warmup_start, signature, timezone, created_at) "
                "VALUES (:id,:name,:email,:provider,:imap_host,:imap_port,:imap_ssl,:smtp_host,:smtp_port,:smtp_ssl,:username,:secret_ref,:status,:daily_cap,:warmup_enabled,:warmup_start,:signature,:timezone,:created_at)",
                row,
            )
        log_app("INFO", "accounts", "Connected Gmail account via OAuth", {"account_id": aid, "email": email})
    return account_public(get_account(aid) or {})


_token_lock = threading.RLock()


def gmail_access_token(account: dict[str, Any]) -> str:
    if account.get("provider") != "gmail":
        raise ValueError("Not a Gmail account")
    ref = account.get("secret_ref") or f"account:{account['id']}:oauth"
    with _token_lock:
        data = VAULT.get(ref)
        if not isinstance(data, dict):
            raise VaultError("Gmail OAuth token is missing; reconnect the account")
        if data.get("access_token") and float(data.get("expires_at") or 0) > time.time() + 30:
            return str(data["access_token"])
        client = _client()
        resp = client.post(GMAIL_TOKEN_URL, data={
            "client_id": data["client_id"], "client_secret": data["client_secret"], "refresh_token": data["refresh_token"], "grant_type": "refresh_token",
        })
        if resp.status_code >= 400:
            raise VaultError(f"Gmail token refresh failed ({resp.status_code}); reconnect the account")
        tok = resp.json()
        data["access_token"] = tok["access_token"]
        data["expires_at"] = time.time() + float(tok.get("expires_in") or 3600) - 60
        if tok.get("refresh_token"):
            data["refresh_token"] = tok["refresh_token"]
        VAULT.set(ref, data)
        return str(data["access_token"])


def xoauth2_string(email: str, access_token: str) -> str:
    # Both imaplib.authenticate and smtplib.auth perform the Base64 encoding.
    return f"user={email}\x01auth=Bearer {access_token}\x01\x01"


def gmail_smtp_login(smtp: smtplib.SMTP, account: dict[str, Any]) -> None:
    auth = xoauth2_string(account.get("username") or account["email"], gmail_access_token(account))
    status, _ = smtp.auth("XOAUTH2", lambda challenge=None: auth if challenge is None else "")
    if status not in (235, 503):
        raise smtplib.SMTPAuthenticationError(status, b"Gmail SMTP authorization failed")
