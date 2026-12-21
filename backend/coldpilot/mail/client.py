"""IMAP client (stdlib imaplib) for generic accounts and Gmail OAuth (XOAUTH2)."""
from __future__ import annotations

import imaplib
import ssl
import socket
import time
from typing import Any

from ..accounts import account_secret, gmail_access_token, xoauth2_string
from ..db import log_app


class MailClientError(Exception):
    pass


class MailClient:
    def __init__(self, account: dict[str, Any], timeout: float = 30.0) -> None:
        self.account = account
        self.timeout = timeout
        self.conn: imaplib.IMAP4 | None = None

    # ---- connection ----------------------------------------------------
    def _open(self, select: bool = True, readonly: bool = True) -> imaplib.IMAP4:
        a = self.account
        host = a.get("imap_host")
        port = int(a.get("imap_port") or 993)
        if not host:
            raise MailClientError("Account has no IMAP host configured")
        try:
            if int(a.get("imap_ssl") or 0):
                conn: imaplib.IMAP4 = imaplib.IMAP4_SSL(host, port, timeout=self.timeout, ssl_context=ssl.create_default_context())
            else:
                conn = imaplib.IMAP4(host, port, timeout=self.timeout)
        except (OSError, imaplib.IMAP4.error) as exc:
            raise MailClientError(f"Could not connect to IMAP server {host}:{port}: {exc}") from exc
        try:
            if a.get("provider") == "gmail":
                token = gmail_access_token(a)
                auth = xoauth2_string(a.get("username") or a["email"], token)
                typ, data = conn.authenticate("XOAUTH2", lambda challenge: b"" if challenge else auth.encode("utf-8"))
                if typ != "OK":
                    raise MailClientError(f"Gmail IMAP XOAUTH2 authentication failed: {data}")
            else:
                pwd = account_secret(a)
                conn.login(a.get("username") or a["email"], pwd)
            if select:
                typ, data = conn.select("INBOX", readonly=readonly)
                if typ != "OK":
                    raise MailClientError(f"Could not select INBOX: {data}")
            return conn
        except MailClientError:
            try:
                conn.logout()
            except Exception:
                pass
            raise
        except (imaplib.IMAP4.error, OSError, ValueError) as exc:
            try:
                conn.logout()
            except Exception:
                pass
            raise MailClientError(f"IMAP authentication failed for {a.get('email')}: {exc}") from exc

    def connect(self) -> "MailClient":
        self.close()
        self.conn = self._open(select=True, readonly=False)
        return self

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.logout()
            except Exception:
                pass
            self.conn = None

    def __enter__(self) -> "MailClient":
        return self.connect()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---- fetching ------------------------------------------------------
    @staticmethod
    def _extract_fetch(data: Any) -> bytes | None:
        if not data:
            return None
        for item in data:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                return bytes(item[1])
        return None

    def fetch_unseen(self, limit: int = 50, mark_seen: bool = True) -> list[dict[str, Any]]:
        if self.conn is None:
            self.connect()
        assert self.conn is not None
        try:
            typ, data = self.conn.uid("search", None, "UNSEEN")
            if typ != "OK":
                raise MailClientError(f"IMAP search failed: {data}")
            uids: list[bytes] = []
            for chunk in data or []:
                if chunk:
                    uids.extend(chunk.split())
            uids = uids[:limit]
            out: list[dict[str, Any]] = []
            for uid in uids:
                typ, fetched = self.conn.uid("fetch", uid, "(BODY.PEEK[])")
                if typ != "OK":
                    continue
                raw = self._extract_fetch(fetched)
                if raw:
                    out.append({"uid": uid.decode("ascii", "replace"), "raw": raw})
                    if mark_seen:
                        self.conn.uid("store", uid, "+FLAGS", "(\\Seen)")
            return out
        except imaplib.IMAP4.error as exc:
            raise MailClientError(f"IMAP fetch failed: {exc}") from exc

    def search(self, criterion: str = "ALL", limit: int = 200) -> list[str]:
        if self.conn is None:
            self.connect()
        assert self.conn is not None
        typ, data = self.conn.uid("search", None, criterion)
        if typ != "OK":
            return []
        uids: list[str] = []
        for chunk in data or []:
            if chunk:
                uids.extend(x.decode("ascii", "replace") for x in chunk.split())
        return uids[:limit]

    def capabilities(self) -> list[str]:
        if self.conn is None:
            self.connect()
        assert self.conn is not None
        try:
            typ, data = self.conn.capability()
            if typ != "OK":
                return []
            return [str(x, "ascii", "replace").upper() if isinstance(x, bytes) else str(x).upper() for x in (data or [])]
        except imaplib.IMAP4.error:
            return []

    # ---- IDLE ------------------------------------------------------------
    def supports_idle(self) -> bool:
        caps = self.capabilities()
        return any("IDLE" in c for c in caps)

    def wait_for_change(self, timeout: float = 300.0) -> bool:
        """Wait for an IMAP IDLE notification on a dedicated connection.

        Returns True if the server reported a change, False on timeout or when
        IDLE is unsupported/failed (the caller then falls back to polling).
        """
        if self.account.get("provider") == "gmail" and not int(self.account.get("imap_ssl") or 0):
            return False
        try:
            conn = self._open(select=True, readonly=True)
        except MailClientError:
            return False
        try:
            typ, cap = conn.capability()
            caps = " ".join(str(c) for c in (cap or []))
            if typ != "OK" or "IDLE" not in caps.upper():
                time.sleep(min(timeout, 5.0))
                return False
            sock = conn.sock
            if sock is None:
                return False
            tag = conn._new_tag()  # type: ignore[attr-defined]
            conn.send(tag + b" IDLE\r\n")
            sock.settimeout(min(timeout, 30.0))
            deadline = time.time() + timeout
            # Wait for continuation "+ idling".
            while time.time() < deadline:
                line = conn.readline()
                if not line:
                    return False
                if line.startswith(b"+"):
                    break
                if line.startswith(tag):
                    return False
            changed = False
            timed_out = False
            while time.time() < deadline:
                sock.settimeout(max(0.2, min(30.0, deadline - time.time())))
                try:
                    line = conn.readline()
                except (socket.timeout, TimeoutError, OSError):
                    timed_out = True
                    break
                if not line:
                    break
                up = line.upper()
                if b"EXISTS" in up or b"RECENT" in up or b"EXPUNGE" in up:
                    changed = True
                    break
                if b"BYE" in up:
                    break
            # Terminate IDLE and drain the tagged completion.
            try:
                sock.settimeout(3.0)
                conn.send(b"DONE\r\n")
                drain_until = time.time() + 3.0
                while time.time() < drain_until:
                    line = conn.readline()
                    if not line or line.startswith(tag):
                        break
            except Exception:
                pass
            if not changed and timed_out:
                return False
            return changed
        except Exception as exc:
            log_app("DEBUG", "imap", "IDLE wait failed, falling back to polling", {"error": str(exc)})
            return False
        finally:
            try:
                conn.logout()
            except Exception:
                pass
