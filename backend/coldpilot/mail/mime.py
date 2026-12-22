"""RFC 5322 parsing, threading fields, and special-mail detection.

Pure functions only: no network, no writes.  Heavy parsing uses Python's
stdlib ``email`` package with the modern policy.
"""
from __future__ import annotations

import base64
import datetime as _dt
import email
import email.policy
import email.utils
import re
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any

from bs4 import BeautifulSoup

EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
_MSGID_RE = re.compile(r"<([^<>\s]+)>")

BOUNCE_SUBJECTS = (
    "undeliverable", "undelivered", "mail delivery failed", "delivery status notification", "delivery failure",
    "mail delivery subsystem", "returned mail", "failure notice", "couldn't be delivered", "message not delivered",
    "delivery has failed", "delivery incomplete",
)
BOUNCE_SENDERS = ("mailer-daemon", "postmaster", "mail-daemon", "bounce", "mail delivery subsystem")
OOO_SUBJECTS = (
    "out of office", "out of the office", "automatic reply", "auto reply", "auto-reply", "autoreply", "automatic response",
    "away from the office", "on vacation", "on annual leave", "on parental leave", "maternity leave", "paternity leave",
    "limited access to email", "abwesenheit", "automatische antwort", "absence du bureau", "réponse automatique", "fuera de la oficina",
)
UNSUB_PATTERNS = (
    r"\bunsubscribe\b", r"\bremove me\b", r"\btake me off\b", r"\bopt[\s-]?out\b", r"\bstop (?:emailing|contacting|messaging|sending)\b",
    r"\bdo not (?:contact|email|message)(?: me)?\b", r"\bdon'?t (?:contact|email|message) me\b", r"\bleave me alone\b",
    r"\bremove (?:my|our) (?:email|address|details)\b", r"\bno more emails\b", r"\babmelden\b", r"\bd[eé]sabonner\b", r"\bbaja\b",
)


def parse_addresses(header_value: str | None) -> list[dict[str, str]]:
    """Parse a From/To/Cc header into [{name,email}] with lowercase addresses."""
    if not header_value:
        return []
    try:
        pairs = email.utils.getaddresses([header_value])
    except Exception:
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for name, addr in pairs:
        addr = (addr or "").strip().lower()
        addr = addr.strip("<>").strip()
        if not addr or "@" not in addr:
            continue
        if not EMAIL_RE.match(addr):
            continue
        if addr in seen:
            continue
        seen.add(addr)
        out.append({"name": _clean_header(name), "email": addr})
    return out


def _clean_header(value: Any) -> str:
    return re.sub(r"[\r\n\t]+", " ", str(value or "")).strip()


def normalize_message_id(value: str | None) -> str | None:
    if not value:
        return None
    value = str(value).strip()
    m = _MSGID_RE.search(value)
    if m:
        return f"<{m.group(1)}>"
    value = re.sub(r"\s+", "", value)
    if not value:
        return None
    return value if value.startswith("<") and value.endswith(">") else f"<{value}>"


def parse_message_ids(value: str | None) -> list[str]:
    if not value:
        return []
    found = _MSGID_RE.findall(str(value))
    if found:
        return [f"<{x}>" for x in found]
    return [x for x in re.split(r"[\s,]+", str(value).strip()) if x]


def thread_key(message_id: str | None, in_reply_to: str | None, references: list[str] | str | None) -> str:
    """Compute a stable thread root: first References entry, else In-Reply-To, else Message-ID."""
    refs = references if isinstance(references, list) else parse_message_ids(references)
    for candidate in refs:
        if candidate:
            return normalize_message_id(candidate) or str(candidate)
    for candidate in (in_reply_to, message_id):
        if candidate:
            return normalize_message_id(candidate) or str(candidate)
    return "<no-message-id>"


def base_subject(subject: str | None) -> str:
    s = _clean_header(subject)
    while True:
        new = re.sub(r"^(re|fw|fwd|aw|sv|wg|tr|r)\s*(\[\d+\])?\s*:\s*", "", s, flags=re.I).strip()
        if new == s:
            break
        s = new
    return s


_HIDDEN = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden|mso-hide\s*:\s*all|opacity\s*:\s*0(?:\.0+)?\s*(?:;|!|$))", re.I)
_MARKUP = re.compile(r"^\s*(?:<!doctype\s+html|<(?:html|body|head|div|table|p|style)\b[^>]*>.*</(?:html|body|head|div|table|p|style)>)", re.I | re.S)


def visible_html(markup: str) -> BeautifulSoup:
    """Extract visible content without loading any resources. Never render this tree directly."""
    soup = BeautifulSoup(markup, "html.parser")
    for node in list(soup.find_all(True)):
        if node.attrs is None:  # deleted with a parent
            continue
        if (node.name in {"script", "head", "title", "style", "template", "noscript", "svg",
                          "object", "embed", "iframe", "canvas", "audio", "video", "input", "select", "textarea"}
                or node.has_attr("hidden") or _HIDDEN.search(str(node.get("style", "")))):
            node.decompose()
        elif node.name == "img":
            alt = str(node.get("alt", "")).strip()
            tiny = any(str(node.get(k, "")).strip() in {"0", "1", "1px"} for k in ("width", "height"))
            node.replace_with(" " + alt + " " if alt and not tiny else "")
    return soup


def _html_to_text(markup: str) -> str:
    try:
        soup = visible_html(markup)
        for br in soup.find_all("br"):
            br.replace_with("\n")
        for block in soup.find_all(["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"]):
            block.insert_before("\n")
            block.append("\n")
        for cell in soup.find_all(["th", "td"]):
            cell.append(" ")
        text = re.sub(r"[\u200b\u00ad\u034f\ufeff\u2060]", "", soup.get_text())
        text = re.sub(r"[ \t\xa0]+", " ", text)
        return re.sub(r"\n{3,}", "\n\n", "\n".join(line.strip() for line in text.splitlines())).strip()
    except (ValueError, RecursionError, AssertionError):
        return re.sub(r"<[^>]+>", " ", markup)


def _part_text(part: email.message.Message) -> str:
    """Decode MIME transfer encoding before resolving missing or inaccurate character sets."""
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return payload if isinstance(payload, str) else ""
    charset = part.get_content_charset()
    if not charset and part.get_content_type() == "text/html":
        match = re.search(br"""<meta\b[^>]*?charset\s*=\s*["']?([\w.-]+)""", payload[:4096], re.I)
        if match:
            charset = match[1].decode("ascii")
    for encoding in (charset, "utf-8-sig", "windows-1252"):
        if encoding:
            try:
                return payload.decode(encoding).removeprefix("\ufeff")
            except (UnicodeError, LookupError, ValueError):
                pass
    return payload.decode("utf-8", errors="replace")


def _delivery_status_failures(msg: email.message.Message) -> list[str]:
    """Extract failed recipient addresses from message/delivery-status parts."""
    failed: list[str] = []
    for part in msg.walk():
        if part.get_content_type() != "message/delivery-status":
            continue
        payload = part.get_payload()
        blocks: list[email.message.Message] = []
        if isinstance(payload, list):
            blocks = [b for b in payload if isinstance(b, email.message.Message)]
        else:
            raw = _part_text(part)
            blocks = list(email.message_from_string(raw, policy=email.policy.default).get_payload() or [])
        for block in blocks:
            if not isinstance(block, email.message.Message):
                continue
            action = str(block.get("Action", "")).lower()
            status = str(block.get("Status", ""))
            recipient = str(block.get("Final-Recipient", "") or block.get("Original-Recipient", ""))
            if not recipient:
                continue
            addr = recipient.split(";", 1)[-1].strip().lower()
            if "@" not in addr:
                continue
            if action in ("failed", "") or status.startswith("5."):
                if action != "delayed" and action != "delivered":
                    if addr not in failed:
                        failed.append(addr)
    return failed


def detect_bounce(msg: email.message.Message, body_text: str = "") -> dict[str, Any]:
    """Detect delivery status notifications (DSN) and return failed recipients."""
    content_type = (msg.get_content_type() or "").lower()
    report_type = str(msg.get("Report-Type", "") or "").lower()
    from_addrs = parse_addresses(str(msg.get("From", "")))
    from_emails = [a["email"] for a in from_addrs]
    local_parts = [e.split("@", 1)[0] for e in from_emails]
    subject_low = str(msg.get("Subject", "") or "").lower()
    is_dsn = (content_type == "multipart/report" and report_type == "delivery-status")
    sender_bounce = any(any(s in lp for s in ("mailer-daemon", "postmaster", "mail-daemon", "bounce")) for lp in local_parts)
    subj_bounce = any(s in subject_low for s in BOUNCE_SUBJECTS)
    auto = str(msg.get("Auto-Submitted", "") or "").lower()
    failed = _delivery_status_failures(msg)
    # DSN-like parts can exist even when Content-Type parameters are stripped.
    if not failed and body_text:
        for m in re.finditer(r"(?im)^(?:final|original)-recipient:\s*(?:rfc822;)?\s*([^\s<>]+@[^\s<>]+)", body_text):
            addr = m.group(1).strip().lower().strip(";,")
            if addr not in failed:
                failed.append(addr)
    if is_dsn or (failed and (sender_bounce or subj_bounce or ("delivery" in subject_low) or auto.startswith("auto-replied"))) or (sender_bounce and subj_bounce):
        detail = body_text or subject_low
        status = ""
        m = re.search(r"(?im)^Status:\s*([245]\.\d+\.\d+)", body_text or "")
        if m:
            status = m.group(1)
        if not status:
            # Status codes live in the message/delivery-status part, which is not part of the text body.
            for part in msg.walk():
                if part.get_content_type() != "message/delivery-status":
                    continue
                for block in (part.get_payload() if isinstance(part.get_payload(), list) else []):
                    st = str(block.get("Status", "") or "").strip() if isinstance(block, email.message.Message) else ""
                    diag = str(block.get("Diagnostic-Code", "") or "") if isinstance(block, email.message.Message) else ""
                    if st and not status:
                        status = st
                    if diag:
                        detail = f"{detail}\n{diag}"
        if not status and body_text:
            m2 = re.search(r"\b([245]\.\d{1,3}\.\d{1,3})\b", body_text)
            if m2:
                status = m2.group(1)
        if not status and body_text:
            m3 = re.search(r"\b(4\d\d|5\d\d)\b[\s\-]", body_text)
            if m3:
                status = m3.group(1)
        permanent = status.startswith("5") or not status
        return {"is_bounce": True, "failed_recipients": failed, "status": status, "permanent": permanent, "reason": _bounce_reason(detail)}
    return {"is_bounce": False, "failed_recipients": [], "status": "", "permanent": False, "reason": ""}


def _bounce_reason(text: str) -> str:
    low = (text or "").lower()
    for needle, reason in (
        ("user unknown", "mailbox does not exist"), ("no such user", "mailbox does not exist"), ("does not exist", "mailbox does not exist"),
        ("mailbox full", "mailbox full"), ("over quota", "mailbox full"), ("quota exceeded", "mailbox full"),
        ("domain not found", "domain not found"), ("host not found", "domain not found"), ("nxdomain", "domain not found"),
        ("blocked", "blocked by recipient server"), ("spam", "blocked as spam"), ("rejected", "rejected by recipient server"),
        ("temporarily", "temporary failure"), ("timed out", "delivery timed out"),
    ):
        if needle in low:
            return reason
    return "delivery failed"


def detect_ooo(msg: email.message.Message, body_text: str = "", subject: str | None = None) -> bool:
    headers = {k.lower(): str(v) for k, v in msg.items()}
    auto = headers.get("auto-submitted", "").lower()
    if auto and auto not in ("no",):
        return True
    for h in ("x-autoreply", "x-autorespond", "x-auto-response-suppress", "x-vacation", "x-autoresponder"):
        val = headers.get(h, "").lower()
        if val in ("yes", "auto-replied", "all", "ooo") or (h == "x-auto-response-suppress" and val == "all"):
            return True
    prec = headers.get("precedence", "").lower()
    if prec in ("auto_reply", "junk", "bulk") and ("auto" in str(msg.get("Subject", "")).lower() or "out of office" in str(msg.get("Subject", "")).lower()):
        return True
    subj = (subject if subject is not None else str(msg.get("Subject", ""))).lower()
    if any(s in subj for s in OOO_SUBJECTS):
        return True
    low = (body_text or "").lower()
    body_markers = ("i am currently out of the office", "i'm currently out of the office", "i am out of the office", "i'm out of the office",
                    "currently away from the office", "on annual leave", "on vacation with limited access", "will have limited access to email",
                    "i will be out of the office", "i am on leave", "i'm on leave", "this is an automated reply", "this is an automatic reply")
    return any(m in low for m in body_markers)


def detect_unsubscribe(msg: email.message.Message, body_text: str = "", subject: str | None = None) -> bool:
    headers = {k.lower(): str(v) for k, v in msg.items()}
    if headers.get("list-unsubscribe") and headers.get("list-unsubscribe-post"):
        # One-click unsubscribe header alone isn't necessarily a request; a human reply is.
        pass
    subj = (subject if subject is not None else str(msg.get("Subject", ""))).lower()
    text = (body_text or "").lower()
    # A reply that is short and contains unsubscribe language counts; so does an explicit subject.
    for pat in UNSUB_PATTERNS:
        if re.search(pat, subj):
            # "Unsubscribe" in a marketing subject line is not a request unless it's a direct reply/command.
            if re.fullmatch(r"\s*(?:re\s*:\s*)?(?:unsubscribe|remove me|opt[\s-]?out|stop emailing(?: me)?)\s*[.!]?\s*", subj):
                return True
            if not re.search(r"\b(?:offer|discount|sale|newsletter|digest|webinar|deal|bonus|free|last chance)\b", subj):
                return True
    if len(text) <= 1200:
        # Strip quoted history and footer-like boilerplate before testing.
        lines = []
        for ln in text.splitlines():
            l = ln.strip().lower()
            if l.startswith(">"):
                continue
            if re.match(r"^(?:to\s+)?unsubscribe\b.*(?:by|here|now|link|click|visit|reply stop|replying)", l) or "click here to unsubscribe" in l:
                continue
            if l in ("unsubscribe", "unsubscribe.", "unsubscribe!") and len(text.split()) > 25:
                continue
            if "reply 'unsubscribe'" in l or 'reply "unsubscribe"' in l:
                continue
            lines.append(ln)
        cleaned = "\n".join(lines).lower()
        return any(re.search(pat, cleaned) for pat in UNSUB_PATTERNS)
    return False


def detect_complaint(msg: email.message.Message, body_text: str = "") -> bool:
    ctype = (msg.get_content_type() or "").lower()
    if ctype == "message/feedback-report":
        return True
    headers = {k.lower(): str(v) for k, v in msg.items()}
    subj = str(msg.get("Subject", "")).lower()
    if "feedback-report" in headers.get("content-type", "").lower() or "abuse report" in subj or "spam complaint" in subj or "feedback loop" in subj:
        return True
    low = (body_text or "").lower()
    return "this is a complaint about" in low or "abuse report" in subj or "reported your message as spam" in low


def extract_body(msg: email.message.Message) -> tuple[str, str]:
    """Choose body alternatives, skipping attachments and their complete subtrees."""
    def visit(part: email.message.Message) -> tuple[str, str]:
        if part.get_content_disposition() == "attachment" or part.get_content_maintype() == "message":
            return "", ""
        kind = part.get_content_type()
        if part.is_multipart():
            children = part.get_payload()
            if kind == "multipart/related":
                start = part.get_param("start")
                root = next((p for p in children if start and p.get("Content-ID") == start), None)
                if root is not None:
                    return visit(root)
                for child in children:
                    result = visit(child)
                    if any(result):
                        return result
                return "", ""
            pairs = [visit(child) for child in children]
            if kind == "multipart/alternative":
                # MIME alternatives are ordered from least to most faithful.
                return (next((text for text, _ in reversed(pairs) if text), ""),
                        next((rich for _, rich in reversed(pairs) if rich), ""))
            parts = [(text, rich) for text, rich in pairs if text or rich]
            if len(parts) == 1:
                return parts[0]
            if not parts:
                return "", ""
            # Mixed messages may interleave HTML and plain text around attachments.
            from html import escape
            plain = "\n\n".join(text or _html_to_text(rich) for text, rich in parts)
            rich = "\n".join(rich or "<pre>" + escape(text) + "</pre>" for text, rich in parts) if any(h for _, h in parts) else ""
            return plain, rich
        if kind not in ("text/plain", "text/html") or (part.get_filename() and part.get_content_disposition() != "inline"):
            return "", ""
        text = _part_text(part).replace("\r\n", "\n").replace("\r", "\n").strip()
        return ("", text) if kind == "text/html" or _MARKUP.match(text) else (text, "")

    plain, rich = visit(msg)
    return plain or (_html_to_text(rich) if rich else ""), rich


def parse_raw_email(raw: bytes | str, *, include_body: bool = True) -> dict[str, Any]:
    """Parse raw RFC 822 bytes into a normalized dict used across the backend."""
    if isinstance(raw, str):
        raw_bytes = raw.encode("utf-8", errors="replace")
    else:
        raw_bytes = raw
    msg: email.message.Message = BytesParser(policy=email.policy.default).parsebytes(raw_bytes)
    body_text, body_html = extract_body(msg) if include_body else ("", "")
    from_list = parse_addresses(str(msg.get("From", "")))
    to_list = parse_addresses(str(msg.get("To", "")))
    cc_list = parse_addresses(str(msg.get("Cc", "")))
    reply_to = parse_addresses(str(msg.get("Reply-To", "")))
    message_id = normalize_message_id(str(msg.get("Message-ID", "") or "")) or None
    in_reply_to = normalize_message_id(str(msg.get("In-Reply-To", "") or "")) or None
    references = parse_message_ids(str(msg.get("References", "") or ""))
    subject = _clean_header(msg.get("Subject", ""))
    date_raw = str(msg.get("Date", "") or "")
    try:
        dt = email.utils.parsedate_to_datetime(date_raw) if date_raw else None
        if dt is not None and dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
    except (TypeError, ValueError, IndexError):
        dt = None
    attachments = []
    for part in msg.walk() if msg.is_multipart() else []:
        try:
            fname = part.get_filename()
        except Exception:
            fname = None
        if fname:
            payload = part.get_payload(decode=True) or b""
            attachments.append({"filename": _clean_header(fname), "content_type": part.get_content_type(), "size": len(payload)})
    bounce = detect_bounce(msg, body_text)
    ooo = False if bounce["is_bounce"] else detect_ooo(msg, body_text, subject)
    unsub = False if (bounce["is_bounce"] or ooo) else detect_unsubscribe(msg, body_text, subject)
    complaint = detect_complaint(msg, body_text)
    snippet = re.sub(r"\s+", " ", body_text).strip()[:280]
    result = {
        "message_id": message_id, "in_reply_to": in_reply_to, "references": references,
        "thread_key": thread_key(message_id, in_reply_to, references),
        "from": from_list[0] if from_list else {"name": "", "email": ""}, "from_list": from_list,
        "to": to_list, "cc": cc_list, "reply_to": reply_to,
        "subject": subject, "base_subject": base_subject(subject),
        "date": dt.isoformat() if dt else date_raw, "date_ts": dt.timestamp() if dt else None,
        "body_text": body_text, "body_html": body_html, "snippet": snippet,
        "attachments": attachments, "headers": {k: _clean_header(v) for k, v in msg.items()},
        "bounce": bounce, "ooo": bool(ooo), "unsubscribe": bool(unsub), "complaint": bool(complaint),
        "list_unsubscribe": str(msg.get("List-Unsubscribe", "") or ""),
    }
    return result


# ---------------------------------------------------------------------------
# Building messages
# ---------------------------------------------------------------------------
def sanitize_header(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", str(value or "")).strip()


def build_message(*, from_name: str, from_email: str, to_email: str, subject: str, body_text: str,
                  reply_to: str | None = None, message_id: str | None = None, in_reply_to: str | None = None,
                  references: list[str] | None = None, attachments: list[tuple[str, bytes, str, str]] | None = None,
                  date: _dt.datetime | None = None) -> bytes:
    """Build a plain-text email (optionally with file attachments)."""
    from email.utils import format_datetime, make_msgid

    if not EMAIL_RE.match(from_email or ""):
        raise ValueError("Invalid sender email address")
    to_list = [a.strip() for a in re.split(r"[,;]", to_email or "") if a.strip()]
    if not to_list or any(not EMAIL_RE.match(a) for a in to_list):
        raise ValueError("Invalid recipient email address")
    msg = EmailMessage(policy=email.policy.SMTP)
    msg["From"] = f"{sanitize_header(from_name)} <{from_email}>" if from_name else from_email
    msg["To"] = ", ".join(to_list)
    msg["Subject"] = sanitize_header(subject)
    if reply_to and EMAIL_RE.match(reply_to):
        msg["Reply-To"] = reply_to
    domain = from_email.split("@", 1)[1]
    msg["Message-ID"] = message_id or make_msgid(domain=domain)
    msg["Date"] = format_datetime(date or _dt.datetime.now(_dt.timezone.utc))
    if in_reply_to:
        msg["In-Reply-To"] = normalize_message_id(in_reply_to) or in_reply_to
    if references:
        msg["References"] = " ".join(normalize_message_id(r) or r for r in references)
    msg["MIME-Version"] = "1.0"
    msg["Auto-Submitted"] = "no"
    # Plain text only.  No HTML part, no tracking pixels, no read receipts.
    msg.set_content(body_text, subtype="plain", charset="utf-8", cte="quoted-printable")
    for filename, data, maintype, subtype in attachments or []:
        msg.add_attachment(data, maintype=maintype or "application", subtype=subtype or "octet-stream", filename=sanitize_header(filename))
    return msg.as_bytes()


def choose_attachment_mime(filename: str) -> tuple[str, str]:
    import mimetypes

    mt, _ = mimetypes.guess_type(filename)
    if mt and "/" in mt:
        a, b = mt.split("/", 1)
        return a, b
    return "application", "octet-stream"


def attachment_preview(raw: bytes) -> str | None:
    """Unused helper kept for tests of base64 payload extraction."""
    try:
        return base64.b64decode(raw).decode("utf-8", errors="replace")
    except Exception:
        return None
