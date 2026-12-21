"""Email parsing, compliance, send policy, mock IMAP/SMTP integration."""
from __future__ import annotations

import datetime as dt
import email
import imaplib
import json

import pytest

from coldpilot.mail import client as client_mod
from coldpilot.mail.mime import (base_subject, build_message, parse_addresses, parse_message_ids, parse_raw_email, sanitize_header,
                                 thread_key)
from coldpilot.mail.sender import (append_compliance_footer, check_send_policy, country_blocked, recipient_hour, within_send_window)


# --------------------------------------------------------------------------- MIME parsing
def test_build_and_parse_roundtrip_plain_text_with_threading():
    raw = build_message(
        from_name="Alex Doe", from_email="alex@acme-mail.example", to_email="maya@northstar.example",
        subject="Quick question about Northstar", body_text="Hi Maya,\n\nAre you free to talk on Thursday?\n\nAlex",
        message_id="<abc123@acme-mail.example>", in_reply_to="<orig@northstar.example>",
        references=["<orig@northstar.example>"],
    )
    msg = email.message_from_bytes(raw)
    assert msg.get_content_type() == "text/plain"
    assert msg.get_content_charset() == "utf-8"
    assert msg.get("List-Unsubscribe") is None and msg.get("Disposition-Notification-To") is None
    # No HTML part and no tracking pixel anywhere in the message.
    assert not msg.is_multipart()
    assert b"<img" not in raw.lower() and b"text/html" not in raw.lower()

    p = parse_raw_email(raw)
    assert p["from"]["email"] == "alex@acme-mail.example" and p["from"]["name"] == "Alex Doe"
    assert p["to"][0]["email"] == "maya@northstar.example"
    assert p["subject"] == "Quick question about Northstar"
    assert p["message_id"] == "<abc123@acme-mail.example>"
    assert p["in_reply_to"] == "<orig@northstar.example>"
    assert p["references"] == ["<orig@northstar.example>"]
    assert "Are you free to talk on Thursday?" in p["body_text"]
    assert p["bounce"]["is_bounce"] is False and p["ooo"] is False and p["unsubscribe"] is False
    assert p["attachments"] == []


def test_header_injection_is_sanitized():
    raw = build_message(from_name="Alex", from_email="alex@acme.example", to_email="bob@x.example",
                        subject="Hello\r\nBcc: victim@evil.example", body_text="Body")
    p = parse_raw_email(raw)
    assert "\n" not in p["subject"] and "\r" not in p["subject"]
    assert "Bcc" not in p["headers"] and "bcc" not in {k.lower() for k in p["headers"]}
    assert sanitize_header("a\r\nb") == "a b"


def test_attachments_are_detected():
    raw = build_message(from_name="Alex", from_email="alex@acme.example", to_email="bob@x.example", subject="Resume",
                        body_text="Attached.", attachments=[("resume.pdf", b"%PDF-1.4 fake", "application", "pdf"),
                                                             ("notes.txt", b"hello", "text", "plain")])
    p = parse_raw_email(raw)
    names = sorted(a["filename"] for a in p["attachments"])
    assert names == ["notes.txt", "resume.pdf"]
    assert "Attached." in p["body_text"]


def test_html_only_mail_is_converted_to_text_and_tracking_pixel_dropped():
    raw = (b"From: Maya <maya@northstar.example>\r\nTo: alex@acme-mail.example\r\nSubject: Re: Hello\r\n"
           b"Message-ID: <m2@northstar.example>\r\nIn-Reply-To: <m1@acme-mail.example>\r\nMIME-Version: 1.0\r\n"
           b"Content-Type: text/html; charset=utf-8\r\n\r\n"
           b"<html><body><p>Yes, I am <b>interested</b>!</p><p>Call me Thursday.</p>"
           b"<img src='https://tracker.example/open.gif' width='1' height='1'></body></html>")
    p = parse_raw_email(raw)
    assert "interested" in p["body_text"] and "Thursday" in p["body_text"]
    assert "<p>" not in p["body_text"]
    assert "tracker.example" not in p["body_text"]


def test_dsn_bounce_detection_parses_failed_recipient_and_status():
    raw = (b"From: Mail Delivery Subsystem <MAILER-DAEMON@mx.google.example>\r\n"
           b"To: alex@acme-mail.example\r\nSubject: Delivery Status Notification (Failure)\r\n"
           b"Message-ID: <dsn1@mx.google.example>\r\nMIME-Version: 1.0\r\n"
           b"Content-Type: multipart/report; report-type=delivery-status; boundary=\"bnd\"\r\n\r\n"
           b"--bnd\r\nContent-Type: text/plain; charset=us-ascii\r\n\r\n"
           b"Your message to nobody@ghost.example could not be delivered: 550 5.1.1 The email account does not exist.\r\n"
           b"--bnd\r\nContent-Type: message/delivery-status\r\n\r\n"
           b"Reporting-MTA: dns; mx.google.example\r\n\r\n"
           b"Final-Recipient: rfc822; nobody@ghost.example\r\nAction: failed\r\nStatus: 5.1.1\r\n\r\n"
           b"--bnd--\r\n")
    p = parse_raw_email(raw)
    b = p["bounce"]
    assert b["is_bounce"] is True
    assert b["failed_recipients"] == ["nobody@ghost.example"]
    assert b["status"] == "5.1.1" and b["permanent"] is True
    assert "does not exist" in b["reason"]
    assert p["ooo"] is False and p["unsubscribe"] is False


def test_soft_bounce_and_domain_not_found():
    raw = (b"From: postmaster@mx.example\r\nTo: alex@acme-mail.example\r\nSubject: Undelivered Mail Returned to Sender\r\n"
           b"Message-ID: <dsn2@mx.example>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
           b"<bob@nowhere.invalid>: host mx.nowhere.invalid said: 450 4.4.4 Domain not found (temporary failure)\r\n")
    p = parse_raw_email(raw)
    assert p["bounce"]["is_bounce"] is True
    assert p["bounce"]["permanent"] is False
    assert "domain not found" in p["bounce"]["reason"] or "temporary" in p["bounce"]["reason"]


def test_ooo_and_unsubscribe_detection():
    ooo = parse_raw_email(
        b"From: Maya <maya@northstar.example>\r\nTo: alex@acme-mail.example\r\nSubject: Automatic reply: Out of office\r\n"
        b"Auto-Submitted: auto-replied\r\nMessage-ID: <ooo1@northstar.example>\r\n\r\n"
        b"I am currently out of the office with limited access to email. I will reply when I return on Monday.\r\n")
    assert ooo["ooo"] is True and ooo["bounce"]["is_bounce"] is False and ooo["unsubscribe"] is False

    unsub = parse_raw_email(
        b"From: Maya <maya@northstar.example>\r\nTo: alex@acme-mail.example\r\nSubject: Re: Quick question\r\n"
        b"Message-ID: <unsub1@northstar.example>\r\nIn-Reply-To: <abc@acme-mail.example>\r\n\r\n"
        b"Please remove me from your list. Unsubscribe me.\r\nThanks")
    assert unsub["unsubscribe"] is True and unsub["ooo"] is False

    # A marketing subject line containing the word "unsubscribe" is NOT an opt-out request.
    marketing = parse_raw_email(
        b"From: News <news@shop.example>\r\nTo: alex@acme-mail.example\r\nSubject: Last chance - unsubscribe anytime\r\n"
        b"Message-ID: <mkt1@shop.example>\r\n\r\n<p>Big sale on now!</p>")
    assert marketing["unsubscribe"] is False


def test_complaint_feedback_report_detected():
    p = parse_raw_email(
        b"From: abuse@isp.example\r\nTo: alex@acme-mail.example\r\nSubject: FW: Feedback loop abuse report\r\n"
        b"Message-ID: <fb1@isp.example>\r\nContent-Type: text/plain\r\n\r\nThis is a complaint about your message.\r\n")
    assert p["complaint"] is True


def test_threading_helpers():
    assert base_subject("Re: Fwd: Quick question") == "Quick question"
    assert base_subject("RE: RE: Hello") == "Hello"
    assert thread_key("<a@x>", None, []) == "<a@x>"
    assert thread_key(None, "<parent@x>", []) == "<parent@x>"
    assert thread_key(None, None, ["<root@x>", "<mid@x>"]) == "<root@x>"
    assert parse_message_ids("<a@x> <b@x>\n <c@x>") == ["<a@x>", "<b@x>", "<c@x>"]
    addrs = parse_addresses("Maya Rao <maya@northstar.example>, bob@x.example")
    assert [a["email"] for a in addrs] == ["maya@northstar.example", "bob@x.example"]
    assert addrs[0]["name"] == "Maya Rao"


# --------------------------------------------------------------------------- compliance / policy
def test_compliance_footer_is_appended_once():
    account = {"email": "alex@acme-mail.example", "name": "Alex Doe", "signature": "Acme Studio"}
    body = "Hi Maya,\n\nQuick question.\n\nAlex"
    final = append_compliance_footer(body, account, {"opt_out_line": "Reply stop to opt out.", "sender_identity": "Sent personally from Acme."})
    assert "Reply stop to opt out." in final and "alex@acme-mail.example" in final and "Sent personally from Acme." in final
    again = append_compliance_footer(final, account, {"opt_out_line": "Reply stop to opt out.", "sender_identity": "Sent personally from Acme."})
    assert again.count("Reply stop to opt out.") == 1


def test_send_window_uses_recipient_local_hour():
    # 2026-01-15 15:00 UTC -> 09:00 in US Central (UTC-6), 23:00 in Singapore (UTC+8)
    now = dt.datetime(2026, 1, 15, 15, 0, tzinfo=dt.timezone.utc)
    s = {"send_window_start": 8, "send_window_end": 17}
    assert recipient_hour("United States", None, now) == 9
    assert recipient_hour("Singapore", None, now) == 23
    assert within_send_window("United States", None, s, now) is True
    assert within_send_window("Singapore", None, s, now) is False
    # Wrap-around window across midnight (22:00 - 06:00); 05:00 UTC is 23:00 US Central.
    late = dt.datetime(2026, 1, 16, 5, 0, tzinfo=dt.timezone.utc)
    assert within_send_window("United States", None, {"send_window_start": 22, "send_window_end": 6}, late) is True
    assert within_send_window("United States", None, {"send_window_start": 8, "send_window_end": 8}, late) is True


@pytest.mark.usefixtures("unlocked")
def test_send_policy_blocks_suppressed_kill_switch_and_blocked_country():
    from coldpilot.db import db, set_setting
    from coldpilot.util import utcnow

    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO suppression(email, reason, source, created_at) VALUES (?,?,?,?)",
                     ("optout@blocked.example", "test", "test", utcnow()))
    account = {"id": "acct_policy", "email": "alex@acme-mail.example", "daily_cap": 30, "warmup_enabled": 0}
    assert check_send_policy(account, "not-an-email") is not None
    assert "suppression" in (check_send_policy(account, "optout@blocked.example") or "")
    old_block = __import__("coldpilot.db", fromlist=["get_setting"]).get_setting("country_blocklist", [])
    old_kill = __import__("coldpilot.db", fromlist=["get_setting"]).get_setting("kill_switch", False)
    try:
        set_setting("country_blocklist", ["North Korea"])
        assert country_blocked("north korea") is True
        assert "block list" in (check_send_policy(account, "x@y.example", country="North Korea") or "")
        set_setting("kill_switch", True)
        assert "kill switch" in (check_send_policy(account, "ok@y.example") or "").lower()
    finally:
        set_setting("country_blocklist", old_block)
        set_setting("kill_switch", old_kill)
    assert check_send_policy({**account, "warmup_enabled": 1, "warmup_start": "2020-01-01", "created_at": "2020-01-01T00:00:00+00:00"}, "ok@y.example") is None or check_send_policy(account, "ok@y.example") is None


# --------------------------------------------------------------------------- mock SMTP
class FakeSMTP:
    def __init__(self):
        self.sent: list[tuple[str, list[str], bytes]] = []
        self.logged_in: tuple[str, str] | None = None
        self.started_tls = False
        self.quit_called = False

    def ehlo(self):
        return (250, b"ok")

    def has_extn(self, name):
        return name.lower() == "starttls"

    def starttls(self, context=None):
        self.started_tls = True

    def login(self, user, password):
        self.logged_in = (user, password)
        return (235, b"ok")

    def sendmail(self, from_addr, to_addrs, msg):
        self.sent.append((from_addr, list(to_addrs), msg))
        return {}

    def quit(self):
        self.quit_called = True


@pytest.mark.usefixtures("unlocked")
def test_mock_smtp_send_plain_text_with_footer_and_stats():
    from coldpilot import accounts as acct
    from coldpilot.db import db, get_setting, set_setting
    from coldpilot.mail.sender import send_email

    email_addr = f"smtp-sender-{__import__('uuid').uuid4().hex[:6]}@acme-mail.example"
    created = acct.create_imap_account({"name": "SMTP Test", "email": email_addr, "password": "app-password-123", "imap_host": "imap.example.test",
                                        "imap_port": 993, "imap_ssl": 1, "smtp_host": "smtp.example.test", "smtp_port": 587, "smtp_ssl": 0,
                                        "daily_cap": 30, "warmup_enabled": 0})
    row = acct.get_account(created["id"])
    old_dry = get_setting("dry_run", True)
    set_setting("dry_run", True)
    try:
        # Dry run: nothing is sent, body carries the compliance footer.
        dry = send_email(row, "maya@northstar.example", "Hello", "Quick question about your team.", smtp_client=FakeSMTP())
        assert dry["status"] == "dry_run" and "unsubscribe" in dry["body"].lower()
        # Real send through the mock SMTP server.
        smtp = FakeSMTP()
        res = send_email(row, "maya@northstar.example", "Hello from Alex", "Quick question about your team.", dry_run=False, smtp_client=smtp)
        assert res["status"] == "sent", res
        assert len(smtp.sent) == 1
        from_addr, to_addrs, raw = smtp.sent[0]
        assert from_addr == email_addr and to_addrs == ["maya@northstar.example"]
        assert smtp.logged_in == (email_addr, "app-password-123")
        parsed = parse_raw_email(raw)
        assert parsed["subject"] == "Hello from Alex" and "Quick question about your team." in parsed["body_text"]
        assert "unsubscribe" in parsed["body_text"].lower()
        assert parsed["headers"].get("List-Unsubscribe") is None
        with db() as conn:
            day = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).date().isoformat()
            n = conn.execute("SELECT sent FROM daily_stats WHERE day=? AND account_id=?", (day, row["id"])).fetchone()["sent"]
        assert n == 1
    finally:
        set_setting("dry_run", old_dry)


# --------------------------------------------------------------------------- mock IMAP
class FakeIMAP:
    instances: list["FakeIMAP"] = []
    messages: dict[bytes, bytes] = {}

    def __init__(self, host, port, timeout=None, ssl_context=None):
        self.host, self.port = host, port
        self.logged_in = None
        self.selected = None
        self.readonly = None
        self.stored: list[tuple] = []
        self.logged_out = False
        FakeIMAP.instances.append(self)

    def login(self, user, password):
        self.logged_in = (user, password)
        return ("OK", [b"logged in"])

    def select(self, mailbox="INBOX", readonly=False):
        self.selected, self.readonly = mailbox, readonly
        return ("OK", [b"1"])

    def uid(self, command, *args):
        cmd = command.lower()
        if cmd == "search":
            return ("OK", [b" ".join(sorted(FakeIMAP.messages))])
        if cmd == "fetch":
            uid = args[0]
            raw = FakeIMAP.messages.get(uid)
            if raw is None:
                return ("NO", [])
            return ("OK", [(f"1 (UID {uid.decode()} BODY[] {{{len(raw)}}}".encode(), raw), b")"])
        if cmd == "store":
            self.stored.append(args)
            return ("OK", [b"stored"])
        return ("OK", [b""])

    def capability(self):
        return ("OK", [b"IMAP4rev1", b"IDLE", b"MOVE"])

    def logout(self):
        self.logged_out = True
        return ("BYE", [b"bye"])


@pytest.mark.usefixtures("unlocked")
def test_mock_imap_login_fetch_search(monkeypatch):
    from coldpilot import accounts as acct
    from coldpilot.mail.client import MailClient

    email_addr = f"imap-user-{__import__('uuid').uuid4().hex[:6]}@acme-mail.example"
    created = acct.create_imap_account({"name": "IMAP Test", "email": email_addr, "password": "imap-app-password", "imap_host": "imap.example.test",
                                        "imap_port": 993, "imap_ssl": 1, "smtp_host": "smtp.example.test", "smtp_port": 587, "smtp_ssl": 0})
    row = acct.get_account(created["id"])
    FakeIMAP.instances.clear()
    FakeIMAP.messages = {
        b"101": build_message(from_name="Maya", from_email="maya@northstar.example", to_email=email_addr, subject="Re: Hello", body_text="Sounds good, call me Thursday."),
        b"102": build_message(from_name="Lee", from_email="lee@orbit.example", to_email=email_addr, subject="Pricing?", body_text="How much does it cost?"),
    }
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)

    with MailClient(row) as c:
        assert c.conn is not None
        assert c.conn.logged_in == (email_addr, "imap-app-password")
        assert c.conn.selected == "INBOX" and c.conn.readonly is False
        assert "IDLE" in c.capabilities() and c.supports_idle() is True
        msgs = c.fetch_unseen(limit=1, mark_seen=True)
        assert len(msgs) == 1 and msgs[0]["uid"] == "101"
        assert b"Sounds good" in msgs[0]["raw"]
        assert c.conn.stored and c.conn.stored[0][-1] == "(\\Seen)"
        msgs2 = c.fetch_unseen(limit=10, mark_seen=False)
        assert [m["uid"] for m in msgs2] == ["101", "102"]
    assert FakeIMAP.instances[0].logged_in == (email_addr, "imap-app-password")


@pytest.mark.usefixtures("unlocked")
def test_check_account_once_pipeline_with_mock_imap(monkeypatch, fake_llama):
    """Full inbound pipeline via mocked IMAP: reply is threaded, classified, alerted and queued for approval."""
    from coldpilot import accounts as acct
    from coldpilot.db import db, one, set_setting
    from coldpilot.mail.watcher import check_account_once, ensure_outbound_thread, process_incoming
    from coldpilot.util import utcnow

    suffix = __import__("uuid").uuid4().hex[:6]
    email_addr = f"pipeline-{suffix}@acme-mail.example"
    created = acct.create_imap_account({"name": "Pipeline", "email": email_addr, "password": "pw-123456", "imap_host": "imap.example.test",
                                        "imap_port": 993, "imap_ssl": 1, "smtp_host": "smtp.example.test", "smtp_port": 587, "smtp_ssl": 0})
    row = acct.get_account(created["id"])
    # Seed an outbound thread so the reply gets threaded by In-Reply-To.
    out_id = f"<out-{suffix}@acme-mail.example>"
    out_thread = ensure_outbound_thread(row, None, None, "Quick question for Northstar", out_id, "maya@northstar.example", "Hi Maya, quick question about your data pipeline. Are you free Thursday?")
    reply = build_message(from_name="Maya Rao", from_email="maya@northstar.example", to_email=email_addr, subject="Re: Quick question for Northstar",
                          body_text="Hi! Thanks for reaching out. Yes, I'm interested - are you free for a 20 minute call on Thursday? What's your pricing?",
                          message_id=f"<reply-{suffix}@northstar.example>", in_reply_to=out_id, references=[out_id])

    FakeIMAP.instances.clear()
    FakeIMAP.messages = {b"201": reply}
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)
    FakeIMAP.messages[b"201"] = reply
    orig_ssl = imaplib.IMAP4_SSL
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)

    res = check_account_once(row["id"], use_llm=False, generate_draft=False)
    assert res["error"] is None and res["processed"] == 1, res
    r0 = res["results"][0]
    assert r0["duplicate"] is False
    assert r0["thread_id"] == out_thread
    cls = r0["classification"]
    assert cls["category"] in ("interested", "meeting_request", "question")
    assert cls["method"] == "heuristic"
    assert r0["alert"] is not None
    with db() as conn:
        t = one(conn, "SELECT * FROM threads WHERE id=?", (out_thread,))
        assert t["unread"] == 1 and t["category"] == cls["category"]
        msgs = conn.execute("SELECT COUNT(*) AS n FROM messages WHERE thread_id=?", (out_thread,)).fetchone()["n"]
        assert msgs >= 2
    # Re-processing the same raw message is idempotent.
    again = process_incoming(reply, row, use_llm=False)
    assert again["duplicate"] is True and again["thread_id"] == out_thread


@pytest.mark.usefixtures("unlocked")
def test_jarvis_only_announces_fresh_human_replies_once(monkeypatch):
    import datetime as dt
    import uuid
    from coldpilot import alerts
    from coldpilot.api_assist import claim_reply_notice, widget_state
    from coldpilot.db import db, get_setting, set_setting
    from coldpilot.mail import watcher

    previous = get_setting("alerts_spoken")
    account = {"id": uuid.uuid4().hex, "email": "jarvis@local.example"}
    out_id = f"<{uuid.uuid4().hex}@local.example>"
    tid = watcher.ensure_outbound_thread(account, None, None, "Hello", out_id, "maya@firm.example")
    quiet = False
    monkeypatch.setattr(watcher, "in_quiet_hours", lambda **kw: quiet)
    monkeypatch.setattr(alerts, "in_quiet_hours", lambda **kw: quiet)
    monkeypatch.setattr(watcher, "needs_alert", lambda *args: False)

    def incoming(body="Thank you for the note.", reply=True, old=False):
        raw = build_message(from_name="Maya", from_email="maya@firm.example", to_email=account["email"],
                            subject="Re: Hello" if reply else "Unrelated question", body_text=body,
                            date=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=int(old)),
                            in_reply_to=out_id if reply else None, message_id=f"<{uuid.uuid4().hex}@firm.example>")
        watcher.process_incoming(raw, account, use_llm=False)
        return raw

    try:
        set_setting("alerts_spoken", True)
        claim_reply_notice()
        incoming(reply=False)
        incoming("I am currently out of the office.")
        incoming(old=True)
        assert claim_reply_notice()["count"] == 0
        raw = incoming()
        assert watcher.process_incoming(raw, account, use_llm=False)["duplicate"]
        state = widget_state()["jarvis"]
        assert state["pending"] and state["thread_id"] == tid
        assert claim_reply_notice()["count"] == 1
        assert claim_reply_notice()["count"] == 0
        incoming()
        incoming()
        assert claim_reply_notice()["count"] == 2
        incoming()
        quiet = True
        assert claim_reply_notice()["count"] == 0
        incoming()
        quiet = False
        assert claim_reply_notice()["count"] == 0
        incoming()
        set_setting("alerts_spoken", False)
        incoming()
        set_setting("alerts_spoken", True)
        assert claim_reply_notice()["count"] == 0
        incoming()
        with db() as conn:
            conn.execute("UPDATE messages SET is_read=1 WHERE thread_id=?", (tid,))
        assert claim_reply_notice()["count"] == 0
    finally:
        set_setting("alerts_spoken", previous)
