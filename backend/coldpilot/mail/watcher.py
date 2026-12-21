"""Inbox ingestion: dedupe, threading, classification, bounce/complaint/unsubscribe handling, alerts and watching."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any

from ..accounts import get_account, increment_stat, list_accounts
from ..alerts import create_alert, in_quiet_hours, is_vip
from ..classifier import BASE_IMPORTANCE, CATEGORIES, HUMAN_REPLY_CATEGORIES, POSITIVE_CATEGORIES, classify_email, heuristic_classify, is_positive_reply, needs_alert
from ..config import get_paths
from ..db import db, get_all_settings, log_app, new_id, one, rows
from ..mail.mime import parse_raw_email
from ..util import utcnow
from .client import MailClient, MailClientError

NEXT_ACTIONS = {
    "interested": "Send your resume and propose two specific times to talk.",
    "question": "Answer the question directly and suggest a short call.",
    "meeting_request": "Confirm a time that works and send a calendar invite.",
    "not_interested": "No reply needed. Respect their decision and stop follow-ups.",
    "offer": "Review the offer terms carefully — offers are never auto-sent.",
    "invoice_legal": "Review carefully — legal, contract and pricing items are never auto-sent.",
    "recruiter": "Decide whether the role is worth exploring; no auto-reply.",
    "ooo": "No action — the auto-reply is paused until they return.",
    "bounce": "Address removed from future outreach.",
    "unsubscribe": "Contact suppressed. No further emails will be sent.",
    "spam": "No action needed.",
    "other": "Review the thread and decide if a reply is needed.",
}


def _find_contact(email: str) -> dict[str, Any] | None:
    if not email:
        return None
    with db() as conn:
        row = one(conn, "SELECT * FROM contacts WHERE LOWER(email)=?", (email.lower(),))
        if row:
            return row
        # Gmail plus-addressing: strip +tag for a softer match.
        if "+" in email.split("@")[0]:
            base = email.split("@")[0].split("+")[0] + "@" + email.split("@")[1]
            return one(conn, "SELECT * FROM contacts WHERE LOWER(email)=?", (base.lower(),))
    return None


def _lead_for_contact(contact: dict[str, Any] | None) -> dict[str, Any] | None:
    if not contact or not contact.get("lead_id"):
        return None
    with db() as conn:
        return one(conn, "SELECT * FROM leads WHERE id=?", (contact["lead_id"],))


def _find_thread_for_incoming(parsed: dict[str, Any], contact: dict[str, Any] | None, lead: dict[str, Any] | None) -> dict[str, Any] | None:
    refs = [parsed.get("in_reply_to")] + list(parsed.get("references") or [])
    mids = [r for r in refs if r and r != parsed.get("message_id")]
    with db() as conn:
        for mid in mids:
            row = one(conn, "SELECT t.* FROM threads t JOIN messages m ON m.thread_id=t.id WHERE m.message_id=? ORDER BY m.date DESC LIMIT 1", (mid,))
            if row:
                return row
        # Fallback: same contact + same base subject.
        base = parsed.get("base_subject") or ""
        if contact:
            candidates = rows(conn, "SELECT * FROM threads WHERE contact_id=? ORDER BY last_message_at DESC LIMIT 20", (contact["id"],))
        elif lead:
            candidates = rows(conn, "SELECT * FROM threads WHERE lead_id=? ORDER BY last_message_at DESC LIMIT 20", (lead["id"],))
        else:
            candidates = rows(conn, "SELECT * FROM threads WHERE LOWER(company)=? ORDER BY last_message_at DESC LIMIT 10", ((parsed.get("from") or {}).get("email", "").split("@")[-1].lower(),))
        for t in candidates:
            from ..mail.mime import base_subject

            if base_subject(t.get("subject", "")) == base:
                return t
    return None


def _company_for(parsed: dict[str, Any], contact: dict[str, Any] | None, lead: dict[str, Any] | None) -> str:
    if lead and lead.get("company"):
        return str(lead["company"])
    if contact and contact.get("lead_id"):
        ld = _lead_for_contact(contact)
        if ld and ld.get("company"):
            return str(ld["company"])
    frm = parsed.get("from") or {}
    if frm.get("name"):
        return str(frm["name"])
    dom = str(frm.get("email", "")).split("@")[-1]
    return dom or "Unknown sender"


def _record_ab_event(campaign_id: str | None, draft: dict[str, Any] | None, event: str) -> None:
    if not draft:
        return
    with db() as conn:
        conn.execute(
            "INSERT INTO ab_events(id, campaign_id, draft_id, ab_group, subject, event, created_at) VALUES (?,?,?,?,?,?,?)",
            (new_id("abe"), campaign_id or draft.get("campaign_id"), draft.get("id"), draft.get("ab_group"), draft.get("subject"), event, utcnow()),
        )


def _latest_sent_draft_for_email(email: str) -> dict[str, Any] | None:
    with db() as conn:
        row = one(conn, """
            SELECT d.* FROM drafts d JOIN contacts c ON c.id=d.contact_id
            WHERE LOWER(c.email)=? AND d.status='sent' ORDER BY d.sent_at DESC LIMIT 1
        """, (email.lower(),))
    return row


def _insert_message(parsed: dict[str, Any], account: dict[str, Any] | None, thread_id: str, direction: str, message_id: str, raw_path: str | None = None) -> str:
    mid = new_id("msg")
    with db() as conn:
        conn.execute(
            "INSERT INTO messages(id, thread_id, account_id, direction, message_id, in_reply_to, refs, from_addr, to_addrs, cc_addrs, subject, body_text, body_html, snippet, date, folder, raw_path, is_read, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, thread_id, account["id"] if account else None, direction, message_id, parsed.get("in_reply_to"), json.dumps(parsed.get("references") or []),
             f"{parsed['from'].get('name', '')} <{parsed['from'].get('email', '')}>".strip(), json.dumps(parsed.get("to") or []), json.dumps(parsed.get("cc") or []),
             parsed.get("subject") or "", parsed.get("body_text") or "", parsed.get("body_html") or "", parsed.get("snippet") or "", parsed.get("date") or utcnow(),
             "INBOX" if direction == "in" else "Sent", raw_path, 0 if direction == "in" else 1, utcnow()),
        )
    return mid


def _store_raw(parsed: dict[str, Any], raw: bytes | None) -> str | None:
    if raw is None:
        return None
    try:
        d = get_paths().attachments / "raw"
        d.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha1((parsed.get("message_id") or "") .encode("utf-8", "replace")).hexdigest()[:16] or new_id()
        path = d / f"{key}.eml"
        if not path.exists():
            path.write_bytes(raw)
        return str(path)
    except OSError:
        return None


def ensure_outbound_thread(account: dict[str, Any], contact: dict[str, Any] | None, lead: dict[str, Any] | None, subject: str, message_id: str, to_email: str,
                           body_text: str = "", draft_id: str | None = None, campaign_id: str | None = None) -> str:
    """Create or reuse a thread and store an outbound sent message so replies thread correctly."""
    with db() as conn:
        existing = one(conn, "SELECT * FROM threads WHERE id=(SELECT thread_id FROM drafts WHERE id=?)", (draft_id,)) if draft_id else None
        if not existing and contact:
            existing = one(conn, "SELECT * FROM threads WHERE contact_id=? ORDER BY last_message_at DESC LIMIT 1", (contact["id"],))
        if existing:
            thread_id = existing["id"]
            conn.execute("UPDATE threads SET last_message_at=?, status='open' WHERE id=?", (utcnow(), thread_id))
        else:
            thread_id = new_id("thr")
            conn.execute(
                "INSERT INTO threads(id, account_id, subject, company, lead_id, contact_id, last_message_at, unread, status, category, importance, summary, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (thread_id, account["id"], subject or "(no subject)", _company_for({"from": {"email": to_email}}, contact, lead), contact.get("lead_id") if contact else (lead.get("id") if lead else None),
                 contact["id"] if contact else None, utcnow(), 0, "open", None, 0, "", utcnow()),
            )
        conn.execute(
            "INSERT INTO messages(id, thread_id, account_id, direction, message_id, in_reply_to, refs, from_addr, to_addrs, cc_addrs, subject, body_text, snippet, date, folder, is_read, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_id("msg"), thread_id, account["id"], "out", message_id, None, "[]", f"{account.get('name', '')} <{account['email']}>", json.dumps([to_email]), "[]",
             subject, body_text, body_text[:280], utcnow(), "Sent", 1, utcnow()),
        )
    return thread_id


def _pause_campaign_if_needed(campaign_id: str, trigger: str) -> None:
    threshold = float(get_all_settings().get("bounce_pause_threshold", 0.05))
    with db() as conn:
        camp = one(conn, "SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        if not camp:
            return
        total_sent = conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_leads WHERE campaign_id=? AND (current_step>0 OR status IN ('active','replied','bounced','unsubscribed','completed'))",
            (campaign_id,),
        ).fetchone()["n"]
        bounces = conn.execute("SELECT COUNT(*) AS n FROM campaign_leads WHERE campaign_id=? AND status='bounced'", (campaign_id,)).fetchone()["n"]
        rate = (bounces / total_sent) if total_sent else 0.0
        should_pause = False
        reason = ""
        if trigger == "complaint":
            should_pause, reason = True, "a spam complaint was received"
        elif total_sent > 0 and rate > threshold:
            should_pause, reason = True, f"bounce rate {rate:.1%} exceeded the {threshold:.0%} threshold ({bounces}/{total_sent})"
        if should_pause and camp["status"] != "paused":
            conn.execute("UPDATE campaigns SET status='paused', updated_at=? WHERE id=?", (utcnow(), campaign_id))
            paused = True
        else:
            paused = False
    if paused:
        log_app("WARNING", "campaigns", "Campaign auto-paused", {"campaign_id": campaign_id, "reason": reason})
        create_alert(
            kind="campaign_paused", title=f"Campaign auto-paused: {camp['name']}",
            body=f"'{camp['name']}' was paused because {reason}. Review the list and deliverability before resuming.",
            summary=f"Auto-paused: {reason}", next_action="Open Campaigns, review bounces/complaints, then resume when ready.",
            company="ColdPilot", importance=90, force_deliver=(trigger == "complaint"),
        )


def _add_suppression(email: str, reason: str, source: str) -> bool:
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return False
    with db() as conn:
        cur = conn.execute("INSERT OR IGNORE INTO suppression(email, reason, source, created_at) VALUES (?,?,?,?)", (email, reason, source, utcnow()))
        return cur.rowcount > 0


def _mark_campaign_lead_status(email: str, status: str, only_open: bool = True) -> list[str]:
    """Update matching campaign_leads and return affected campaign ids."""
    camp_ids: list[str] = []
    with db() as conn:
        matches = rows(conn, "SELECT cl.*, c.email AS cemail FROM campaign_leads cl JOIN contacts c ON c.id=cl.contact_id WHERE LOWER(c.email)=?", (email.lower(),))
        for m in matches:
            if only_open and m["status"] in ("replied", "bounced", "unsubscribed", "completed") and status not in ("replied",):
                continue
            conn.execute("UPDATE campaign_leads SET status=?, updated_at=? WHERE id=?", (status, utcnow(), m["id"]))
            if m["campaign_id"] not in camp_ids:
                camp_ids.append(m["campaign_id"])
    return camp_ids


def handle_bounce(parsed: dict[str, Any], account: dict[str, Any] | None, message_id: str) -> list[str]:
    failed = list((parsed.get("bounce") or {}).get("failed_recipients") or [])
    reason = (parsed.get("bounce") or {}).get("reason") or "bounce"
    affected_campaigns: list[str] = []
    for email in failed:
        _add_suppression(email, f"bounce: {reason}", message_id)
        if account:
            increment_stat(account["id"], "bounces", 1)
        draft = _latest_sent_draft_for_email(email)
        if draft:
            _record_ab_event(draft.get("campaign_id"), draft, "bounce")
        for cid in _mark_campaign_lead_status(email, "bounced"):
            if cid not in affected_campaigns:
                affected_campaigns.append(cid)
    if account and not failed:
        increment_stat(account["id"], "bounces", 1)
    for cid in affected_campaigns:
        _pause_campaign_if_needed(cid, "bounce")
    log_app("INFO", "watcher", "Processed bounce", {"message_id": message_id, "failed": failed, "affected_campaigns": affected_campaigns})
    return affected_campaigns


def handle_complaint(parsed: dict[str, Any], account: dict[str, Any] | None, message_id: str) -> None:
    # The complained-about recipient is often in the attached message/rfc822 part or the feedback body.
    emails = [parsed["from"]["email"]] if parsed.get("from", {}).get("email") else []
    for to in parsed.get("to") or []:
        emails.append(to["email"])
    target = None
    if parsed.get("bounce", {}).get("failed_recipients"):
        target = parsed["bounce"]["failed_recipients"][0]
    if not target:
        import re

        m = re.search(r"(?:original-recipient|recipient|user):\s*(?:rfc822;)?\s*([^\s<>]+@[^\s<>]+)", parsed.get("body_text", ""), re.I)
        if m:
            target = m.group(1).strip(";,.")
    if target:
        _add_suppression(target, "spam complaint", message_id)
    if account:
        increment_stat(account["id"], "complaints", 1)
    with db() as conn:
        camps = rows(conn, "SELECT id FROM campaigns WHERE status IN ('active','running','scheduled') AND (account_id=? OR account_id IS NULL)", (account["id"] if account else "",))
    for c in camps:
        _pause_campaign_if_needed(c["id"], "complaint")
    log_app("WARNING", "watcher", "Processed spam complaint", {"message_id": message_id, "target": target})


def _thread_action_update(thread_id: str, parsed: dict[str, Any], category: str, importance: int, summary: str) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE threads SET last_message_at=?, unread=1, category=?, importance=?, summary=?, next_action=?, status=CASE WHEN status='closed' THEN 'open' ELSE status END WHERE id=?",
            (parsed.get("date") or utcnow(), category, importance, summary, NEXT_ACTIONS.get(category, ""), thread_id),
        )


def process_incoming(raw: bytes, account: dict[str, Any] | None, *, use_llm: bool = True, generate_draft: bool = False, auto_send: bool = False) -> dict[str, Any]:
    """Process one raw incoming email idempotently.  This is the heart of the inbox autopilot."""
    parsed = parse_raw_email(raw)
    message_id = parsed.get("message_id") or f"<{hashlib.sha1(raw).hexdigest()[:24]}@coldpilot.local>"
    parsed["message_id"] = message_id
    with db() as conn:
        exists = one(conn, "SELECT id, thread_id FROM messages WHERE message_id=?", (message_id,))
    if exists:
        return {"duplicate": True, "message_id": message_id, "thread_id": exists["thread_id"]}
    sender = (parsed.get("from") or {}).get("email", "")
    if account and sender.lower() == str(account.get("email", "")).lower():
        return {"duplicate": False, "skipped": "own message", "message_id": message_id}
    contact = _find_contact(sender)
    lead = _lead_for_contact(contact)
    company = _company_for(parsed, contact, lead)
    settings = get_all_settings()
    vip = is_vip(sender, company, settings)
    raw_path = _store_raw(parsed, raw)
    thread = _find_thread_for_incoming(parsed, contact, lead)
    now = utcnow()
    if thread is None:
        thread_id = new_id("thr")
        with db() as conn:
            conn.execute(
                "INSERT INTO threads(id, account_id, subject, company, lead_id, contact_id, last_message_at, unread, status, category, importance, summary, next_action, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (thread_id, account["id"] if account else None, parsed.get("base_subject") or parsed.get("subject") or "(no subject)", company,
                 lead["id"] if lead else (contact.get("lead_id") if contact else None), contact["id"] if contact else None, parsed.get("date") or now, 1, "open", None, 0, "", "", now),
            )
    else:
        thread_id = thread["id"]

    # --- special mail (deterministic, never delegated to a generative model) ------------
    is_bounce = bool((parsed.get("bounce") or {}).get("is_bounce"))
    is_complaint = bool(parsed.get("complaint"))
    is_unsub = bool(parsed.get("unsubscribe")) and not is_bounce
    is_ooo = bool(parsed.get("ooo")) and not is_bounce and not is_unsub
    llm_result = None
    if is_bounce or is_complaint:
        category, importance = "bounce", 5
        failed = (parsed.get("bounce") or {}).get("failed_recipients") or []
        summary = f"Delivery failed for {', '.join(failed[:2]) or 'a recipient'}" if is_bounce else "Spam complaint / abuse report received"
        method, confidence = "rules", 0.98
    elif is_unsub:
        category, importance = "unsubscribe", 5
        summary = "Recipient asked to unsubscribe / be removed from future emails."
        method, confidence = "rules", 0.95
    elif is_ooo:
        category, importance = "ooo", 8
        summary = heuristic_classify(parsed.get("subject", ""), parsed.get("body_text", ""), sender, {"ooo": True})["summary"]
        method, confidence = "rules", 0.95
    else:
        res = classify_email(parsed.get("subject", ""), parsed.get("body_text", ""), sender, parsed=parsed, use_llm=use_llm, vip=vip, source="watcher")
        llm_result = res
        category, importance, summary = res["category"], int(res["importance"]), res["summary"]
        method, confidence = res.get("method", "heuristic"), float(res.get("confidence", 0.7))
    msg_pk = _insert_message(parsed, account, thread_id, "in", message_id, raw_path)
    with db() as conn:
        # A high-importance inbox alert alone is not evidence of a reply.
        # Match a real outbound conversation in the same sending account.
        if (thread and account and category in HUMAN_REPLY_CATEGORIES and not parsed.get("list_unsubscribe")
                and one(conn, "SELECT 1 FROM messages WHERE thread_id=? AND account_id=? AND direction='out' LIMIT 1",
                        (thread_id, account["id"]))):
            fresh = parsed.get("date_ts") is None or time.time() - parsed["date_ts"] <= max(900, 2 * int(settings.get("poll_interval_s", 180)))
            enabled = fresh and settings.get("alerts_spoken") and not in_quiet_hours(settings=settings)
            conn.execute("UPDATE messages SET reply_notice=? WHERE id=?", (int(bool(enabled)), msg_pk))
        conn.execute(
            "INSERT INTO classifications(id, message_id, thread_id, category, importance, summary, confidence, source, corrected_from, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (new_id("cls"), msg_pk, thread_id, category, importance, summary, confidence, method, None, utcnow()),
        )
    _thread_action_update(thread_id, parsed, category, importance, summary)
    affected_campaigns: list[str] = []
    if is_bounce or is_complaint:
        if is_bounce:
            affected_campaigns = handle_bounce(parsed, account, message_id)
            for cid in affected_campaigns:
                pass
        if is_complaint:
            handle_complaint(parsed, account, message_id)
    elif is_unsub:
        _add_suppression(sender, "unsubscribe request", message_id)
        affected_campaigns = _mark_campaign_lead_status(sender, "unsubscribed")
        draft = _latest_sent_draft_for_email(sender)
        _record_ab_event(draft.get("campaign_id") if draft else None, draft, "unsubscribe")
    elif not is_ooo:
        if category in HUMAN_REPLY_CATEGORIES or category == "spam":
            if account:
                increment_stat(account["id"], "replies", 1)
            camp_ids = _mark_campaign_lead_status(sender, "replied")
            affected_campaigns = camp_ids
            draft = _latest_sent_draft_for_email(sender)
            if draft:
                event = "positive_reply" if is_positive_reply(category) else "reply"
                _record_ab_event(draft.get("campaign_id"), draft, event)
        # Spam complaints that arrive as ordinary replies (rare) still count.
        if category == "spam" and is_complaint:
            handle_complaint(parsed, account, message_id)
    alert = None
    if needs_alert(category, importance, vip) and not is_complaint:
        alert = create_alert(
            kind="reply", title=f"New reply from {company}", body=summary,
            summary=summary[:300], next_action=NEXT_ACTIONS.get(category, ""), company=company,
            thread_id=thread_id, importance=importance, vip=vip,
        )
    result: dict[str, Any] = {
        "duplicate": False, "message_id": message_id, "thread_id": thread_id, "classification": {"category": category, "importance": importance, "summary": summary, "method": method, "confidence": confidence},
        "company": company, "alert": alert, "affected_campaigns": affected_campaigns, "vip": vip,
    }
    log_app("INFO", "watcher", "Ingested incoming email", {"message_id": message_id, "thread_id": thread_id, "category": category, "importance": importance, "method": method})
    if generate_draft and category in ("interested", "question", "meeting_request", "offer", "invoice_legal"):
        try:
            from ..campaigns import generate_reply_draft

            draft = generate_reply_draft(thread_id)
            result["draft"] = draft
        except Exception as exc:
            result["draft_error"] = f"{type(exc).__name__}: {exc}"
    return result


def check_account_once(account_id: str, *, use_llm: bool = True, generate_draft: bool = False, limit: int = 25, mark_seen: bool = True) -> dict[str, Any]:
    account = get_account(account_id)
    if not account:
        raise KeyError("Account not found")
    results: list[dict[str, Any]] = []
    error = None
    try:
        with MailClient(account) as client:
            for item in client.fetch_unseen(limit=limit, mark_seen=mark_seen):
                try:
                    results.append(process_incoming(item["raw"], account, use_llm=use_llm, generate_draft=generate_draft))
                except Exception as exc:
                    log_app("ERROR", "watcher", "Failed to process message", {"account_id": account_id, "error": str(exc)})
                    results.append({"error": str(exc)})
    except (MailClientError, Exception) as exc:
        error = f"{type(exc).__name__}: {exc}"
        log_app("WARNING", "watcher", "Mailbox check failed", {"account_id": account_id, "error": error})
    return {"account_id": account_id, "processed": len([r for r in results if not r.get("duplicate") and not r.get("error")]), "results": results, "error": error}


def _primary_email(parsed_from: dict[str, str]) -> str:
    return (parsed_from or {}).get("email", "")


def apply_label_correction(message_id: str, category: str, importance: int | None = None) -> dict[str, Any]:
    """User fixes a label in the Inbox; the correction becomes labeled test data for the Model Arena."""
    if category not in CATEGORIES:
        raise ValueError(f"Unknown category '{category}'")
    with db() as conn:
        msg = one(conn, "SELECT * FROM messages WHERE id=? OR message_id=?", (message_id, message_id))
        if not msg:
            raise KeyError("Message not found")
        prev = one(conn, "SELECT * FROM classifications WHERE message_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (msg["id"],))
        old_cat = prev["category"] if prev else None
        new_imp = int(importance) if importance is not None else (int(prev["importance"]) if prev else BASE_IMPORTANCE[category])
        new_imp = max(0, min(100, new_imp))
        summary = prev["summary"] if prev else (msg.get("snippet") or "")
        conn.execute(
            "INSERT INTO classifications(id, message_id, thread_id, category, importance, summary, confidence, source, corrected_from, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (new_id("cls"), msg["id"], msg["thread_id"], category, new_imp, summary, 1.0, "user", old_cat, utcnow()),
        )
        conn.execute("UPDATE threads SET category=?, importance=?, unread=1 WHERE id=?", (category, new_imp, msg["thread_id"]))
        conn.execute(
            "INSERT INTO label_corrections(id, message_id, text, subject, from_addr, correct_category, correct_importance, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (new_id("lab"), msg["id"], msg.get("body_text") or "", msg.get("subject") or "", msg.get("from_addr") or "", category, new_imp, utcnow()),
        )
        # Keep A/B labels consistent if this was a positive/negative reply.
        sent = _latest_sent_draft_for_email(parse_addr(msg.get("from_addr") or ""))
        if sent:
            event = "positive_reply" if category in POSITIVE_CATEGORIES else "reply"
            conn.execute("INSERT INTO ab_events(id, campaign_id, draft_id, ab_group, subject, event, created_at) VALUES (?,?,?,?,?,?,?)",
                         (new_id("abe"), sent.get("campaign_id"), sent["id"], sent.get("ab_group"), sent.get("subject"), event, utcnow()))
    log_app("INFO", "inbox", "Label corrected", {"message_pk": msg["id"], "from": old_cat, "to": category, "importance": new_imp})
    return {"message_pk": msg["id"], "thread_id": msg["thread_id"], "previous": old_cat, "category": category, "importance": new_imp}


def parse_addr(from_header: str) -> str:
    from ..mail.mime import parse_addresses

    addrs = parse_addresses(from_header)
    return addrs[0]["email"] if addrs else ""


# ---------------------------------------------------------------------------
# Background watcher
# ---------------------------------------------------------------------------
class InboxWatcher:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._supervisor: threading.Thread | None = None
        self._threads: dict[str, threading.Thread] = {}
        self._states: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._running = False

    @property
    def running(self) -> bool:
        return bool(self._running)

    def start(self) -> None:
        with self._lock:
            if self._supervisor and self._supervisor.is_alive():
                return
            self._stop.clear()
            self._running = True
            self._supervisor = threading.Thread(target=self._supervise, name="inbox-supervisor", daemon=True)
            self._supervisor.start()
            log_app("INFO", "watcher", "Inbox watcher started")

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._supervisor:
            self._supervisor.join(timeout=5)
        with self._lock:
            for t in self._threads.values():
                t.join(timeout=1)
            self._running = False
        log_app("INFO", "watcher", "Inbox watcher stopped")

    def wake(self) -> None:
        self._wake.set()

    def _supervise(self) -> None:
        while not self._stop.is_set():
            try:
                accounts = {a["id"]: a for a in list_accounts() if a.get("status") != "disabled"}
                with self._lock:
                    for aid, a in accounts.items():
                        t = self._threads.get(aid)
                        if t is None or not t.is_alive():
                            st = self._states.setdefault(aid, {"state": "starting", "last_poll": None, "last_message": None, "last_error": None, "processed": 0, "email": a.get("email"), "idle_supported": None})
                            t = threading.Thread(target=self._account_loop, args=(aid,), name=f"inbox-{aid}", daemon=True)
                            self._threads[aid] = t
                            t.start()
                    for aid in list(self._threads):
                        if aid not in accounts:
                            # Thread will exit on its own; clean up tracking once finished.
                            if not self._threads[aid].is_alive():
                                self._threads.pop(aid, None)
                                self._states.pop(aid, None)
            except Exception as exc:
                log_app("ERROR", "watcher", "Supervisor error", {"error": str(exc)})
            self._stop.wait(5)

    def _account_loop(self, account_id: str) -> None:
        while not self._stop.is_set():
            account = get_account(account_id)
            if not account or account.get("status") == "disabled":
                self._stop.wait(2)
                continue
            st = self._states.setdefault(account_id, {"state": "idle", "last_poll": None, "last_message": None, "last_error": None, "processed": 0})
            st["state"] = "checking"
            idle_supported = False
            try:
                client = MailClient(account)
                client.connect()
                try:
                    items = client.fetch_unseen(limit=25, mark_seen=True)
                    caps = client.capabilities()
                    idle_supported = any("IDLE" in c for c in caps)
                    st["idle_supported"] = idle_supported
                finally:
                    client.close()
                st["last_poll"] = utcnow()
                st["last_error"] = None
                for item in items:
                    try:
                        res = process_incoming(item["raw"], account, use_llm=True, generate_draft=True)
                        if not res.get("duplicate") and not res.get("error"):
                            st["processed"] = int(st.get("processed") or 0) + 1
                            st["last_message"] = {"category": (res.get("classification") or {}).get("category"), "company": res.get("company"), "at": utcnow()}
                    except Exception as exc:
                        log_app("ERROR", "watcher", "Failed to process incoming mail", {"account_id": account_id, "error": str(exc)})
                if items:
                    continue
                st["state"] = "idle"
                poll_s = max(2, int(get_all_settings().get("poll_interval_s", 180)))
                if idle_supported and not self._stop.is_set():
                    st["state"] = "idling"
                    changed = MailClient(account).wait_for_change(timeout=min(poll_s, 290))
                    if changed:
                        st["state"] = "woken"
                        continue
                    if not self._stop.is_set() and poll_s <= 300:
                        # IDLE ended without a change; loop to poll again, which also refreshes the connection.
                        pass
                else:
                    self._wake.wait(min(poll_s, 300))
                    self._wake.clear()
            except Exception as exc:
                st["state"] = "error"
                st["last_error"] = f"{type(exc).__name__}: {exc}"
                log_app("WARNING", "watcher", "Mailbox watcher error", {"account_id": account_id, "error": st["last_error"]})
                self._stop.wait(15)

    def status(self) -> dict[str, Any]:
        with self._lock:
            accts = [a for a in list_accounts()]
            return {
                "running": self.running,
                "accounts": {a["id"]: {**self._states.get(a["id"], {"state": "stopped" if not self.running else "pending"}), "email": a.get("email")} for a in accts},
                "poll_interval_s": get_all_settings().get("poll_interval_s", 180),
                "idle_enabled": True,
            }


WATCHER = InboxWatcher()
