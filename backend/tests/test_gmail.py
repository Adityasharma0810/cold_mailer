"""Offline Gmail sign-in regression checks. No connection to a real mailbox."""
import base64
import imaplib
import smtplib
import ssl
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from coldpilot import accounts, api_mail
from coldpilot.mail.client import MailClient
from coldpilot.mail.sender import _send_via_smtp


pytestmark = pytest.mark.usefixtures("unlocked")


def test_personal_gmail_checks_both_logins_before_saving(monkeypatch):
    inbox, smtp = MagicMock(), MagicMock()
    monkeypatch.setattr(imaplib, "IMAP4_SSL", inbox)
    monkeypatch.setattr(smtplib, "SMTP_SSL", smtp)
    email = "fixture.personal@gmail.com"
    payload = {"email": email, "app_password": "abcd efgh ijkl mnop", "smtp_host": "wrong.example"}
    with pytest.raises(ValueError, match="16-character"):
        api_mail.gmail_app_password({**payload, "app_password": "short"})
    inbox.assert_not_called()
    login = smtp.return_value.__enter__.return_value.login
    login.side_effect = smtplib.SMTPAuthenticationError(535, b"rejected")
    keys = accounts.VAULT.keys()
    with pytest.raises(ValueError, match="SMTP login"):
        api_mail.gmail_app_password(payload)
    assert keys == accounts.VAULT.keys()
    assert not any(a["email"] == email for a in accounts.list_accounts())
    login.side_effect = None
    account = api_mail.gmail_app_password(payload)["account"]
    try:
        assert account["status"] == "connected" and account["has_secret"]
        assert "password" not in account and "secret_ref" not in account
        assert inbox.call_args.args == ("imap.gmail.com", 993)
        assert smtp.call_args.args == ("smtp.gmail.com", 465)
        for ctor, param in ((inbox, "ssl_context"), (smtp, "context")):
            ctx = ctor.call_args.kwargs[param]
            assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
            ctor.return_value.__enter__.return_value.login.assert_called_with(email, "abcdefghijklmnop")
        smtp.return_value.__enter__.return_value.sendmail.assert_not_called()
        assert accounts.account_secret(accounts.get_account(account["id"])) == "abcdefghijklmnop"
    finally:
        accounts.delete_account(account["id"])


def test_google_callback_errors_and_state():
    with pytest.raises(ValueError, match="Continue to Google"):
        accounts.handle_gmail_callback(None, None)
    with pytest.raises(ValueError, match="client ID"):
        accounts.start_gmail_oauth("wrong", "secret")
    start = accounts.start_gmail_oauth("fixture.apps.googleusercontent.com", "fixture-secret")
    query = parse_qs(urlparse(start["auth_url"]).query)
    assert "fixture-secret" not in start["auth_url"]
    assert query["redirect_uri"] == [accounts.gmail_redirect_uri()]
    assert "https://mail.google.com/" in query["scope"][0].split()
    with pytest.raises(ValueError, match="Test users"):
        accounts.handle_gmail_callback(None, start["state"], "access_denied")
    with pytest.raises(ValueError, match="expired"):
        accounts.handle_gmail_callback("unused", start["state"])


def test_gmail_oauth_with_imap_smtp_and_failed_connection_test(monkeypatch):
    email = "fixture.oauth@gmail.com"
    def mock_google(request):
        if str(request.url) == accounts.GMAIL_TOKEN_URL:
            return httpx.Response(200, json={"access_token":"example-token", "refresh_token":"refresh", "expires_in":3600})
        assert str(request.url) == accounts.GMAIL_USERINFO_URL
        return httpx.Response(200, json={"email":email})
    monkeypatch.setattr(accounts, "_http_client", httpx.Client(transport=httpx.MockTransport(mock_google)))
    start = accounts.start_gmail_oauth("fixture.apps.googleusercontent.com", "fixture-secret")
    public = accounts.handle_gmail_callback("mock-code", start["state"])
    row = accounts.get_account(public["id"])
    expected = f"user={email}\x01auth=Bearer example-token\x01\x01".encode()
    imap = MagicMock()
    imap.select.return_value = ("OK", [])
    imap.authenticate.return_value = ("OK", [])
    imap.capability.return_value = ("OK", [b"IMAP4rev1"])
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *a, **kw: imap)
    smtp = smtplib.SMTP()
    smtp.ehlo = MagicMock()
    smtp.has_extn = lambda feature: True
    smtp.starttls = MagicMock()
    smtp.docmd = MagicMock(return_value=(235, b"ok"))
    smtp.sendmail = MagicMock()
    smtp.quit = MagicMock()
    try:
        with MailClient(row):
            mechanism, answer = imap.authenticate.call_args.args
            assert mechanism == "XOAUTH2" and answer(b"") == expected
            assert answer(b'{"status":"401"}') == b""
        _send_via_smtp(row, b"fixture", "recipient@example.org", smtp)
        assert smtp.docmd.call_args.args == ("AUTH", "XOAUTH2 " + base64.b64encode(expected).decode())
        smtp.docmd.return_value = (535, b"Rejected")
        monkeypatch.setattr(smtplib, "SMTP", lambda *a, **kw: smtp)
        checks = api_mail.accounts_test(row["id"])
        assert checks["imap"]["ok"] and not checks["smtp"]["ok"]
        assert smtp.sendmail.call_count == 1
    finally:
        accounts.delete_account(row["id"])
