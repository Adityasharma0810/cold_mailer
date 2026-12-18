"""In-app assistant: local tool-calling agent with confirmation gates, prompt-injection defenses and shared history."""
from __future__ import annotations

import datetime as _dt
import json
import re
import threading
import time
from typing import Any

from .config import get_paths
from .db import db, get_all_settings, get_setting, log_app, new_id, one, rows, set_setting
from .security import SYSTEM_UNTRUSTED_RULES, clean_text, sanitize_tool_arg, wrap_untrusted
from .util import utcnow

MAX_TOOL_ROUNDS = 5
HISTORY_FOR_MODEL = 12
PENDING_KEY = "assistant_pending"


class ToolError(Exception):
    pass


# ---------------------------------------------------------------------------
# Tool schemas (OpenAI-compatible function calling)
# ---------------------------------------------------------------------------
def _fn(name: str, description: str, properties: dict[str, Any] | None = None, required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties or {}, "required": required or [], "additionalProperties": False},
    }}


TOOL_SCHEMAS: list[dict[str, Any]] = [
    _fn("get_new_replies", "List new/unread replies received in the inbox.", {"limit": {"type": "integer", "description": "Maximum replies to return (1-20)."}}),
    _fn("list_important", "List today's important unread alerts and high-importance threads."),
    _fn("summarize_thread", "Summarize one email thread. Identify it by company, contact or thread_id.",
        {"company": {"type": "string", "description": "Company, contact or domain to look up."}, "thread_id": {"type": "string"}}),
    _fn("search_mail", "Full-text search across already-ingested inbox mail.", {"query": {"type": "string"}, "limit": {"type": "integer"}}, ["query"]),
    _fn("show_stats", "Show outreach stats such as how many emails were sent and replies received.",
        {"period": {"type": "string", "enum": ["today", "week", "month", "all"]}}),
    _fn("list_pending_approvals", "List drafts waiting in the Approval Queue."),
    _fn("draft_reply", "Create a reply draft for a thread and put it in the Approval Queue (nothing is sent).",
        {"company": {"type": "string", "description": "Company/contact to reply to."}, "thread_id": {"type": "string"},
         "instruction": {"type": "string", "description": "What the user wants the reply to say, e.g. 'I am free Thursday'."}}),
    _fn("pause_campaign", "Pause a campaign so no more emails are sent (requires user confirmation).",
        {"campaign_id": {"type": "string"}, "name": {"type": "string", "description": "Campaign name (partial ok)."}}),
    _fn("resume_campaign", "Resume a paused campaign (requires user confirmation).",
        {"campaign_id": {"type": "string"}, "name": {"type": "string"}}),
    _fn("snooze_alert", "Snooze an alert for a number of minutes.", {"alert_id": {"type": "string"}, "minutes": {"type": "integer"}}),
    _fn("switch_model", "Hot-swap the local model used by a slot (requires user confirmation).",
        {"model": {"type": "string", "description": "Model id, name or tier such as 2B, 3B, 4B."}, "slot": {"type": "string", "enum": ["assistant", "triage", "both"]}}, ["model"]),
    _fn("send_approved", "Send an approved draft now, or approve and send a pending draft (requires explicit confirmation).",
        {"draft_id": {"type": "string"}, "subject": {"type": "string", "description": "Partial subject or recipient to pick a draft."}}),
]

TOOL_NAMES = {t["function"]["name"] for t in TOOL_SCHEMAS}
CONFIRM_REQUIRED = {"send_approved", "pause_campaign", "resume_campaign", "switch_model"}

ASSISTANT_SYSTEM = (
    "You are ColdPilot's in-app assistant. You help the user run their cold-email workspace. "
    "Use the provided tools to read or change app data; never pretend you performed an action you did not call a tool for. "
    "Keep answers short, concrete and speakable (they may be read aloud). Do not use markdown tables or emojis. "
    "State-changing tools (pause/resume campaign, switch model, send approved) are gated: the app will ask the user to confirm before executing. "
    "Never send email, delete data or change settings unless the user explicitly confirms. "
    "To draft a reply saying X, call draft_reply with the thread's company and instruction X. "
    + SYSTEM_UNTRUSTED_RULES
)

_AFFIRM = re.compile(
    r"^\s*(?:yes|yep|yeah|y|confirm(?:ed)?|go ahead|do it|please do|ok(?:ay)?|sure|proceed|correct|affirmative|sounds good)\b"
    r"(?:[\s,]+(?:please|confirm|do it|go ahead|pause it|resume it|pause the campaign|resume the campaign|switch(?: it| the model)?|send it|send|pause|resume|yes|ok(?:ay)?))?\s*[.!]?\s*$",
    re.I,
)
_NEG = re.compile(r"^\s*(?:no|nope|nah|cancel|stop|don'?t|do not|never mind|nevermind|forget it|negative)\b.*$", re.I)
_CONFIRM_WORD = re.compile(r"\bconfirm(?:ed)?\b", re.I)


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _parse_iso(value: str | None) -> _dt.datetime | None:
    if not value:
        return None
    try:
        d = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=_dt.timezone.utc)
        return d.astimezone(_dt.timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# History & logging
# ---------------------------------------------------------------------------
def _save_message(role: str, content: str, *, tool_name: str | None = None, tool_args: Any = None, tool_result: Any = None, model: str | None = None) -> str:
    mid = new_id("amsg")
    with db() as conn:
        conn.execute(
            "INSERT INTO assistant_messages(id, role, content, tool_name, tool_args, tool_result, model, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (mid, role, content, tool_name, json.dumps(tool_args) if tool_args is not None else None,
             json.dumps(tool_result) if tool_result is not None else None, model, utcnow()),
        )
    return mid


def list_history(limit: int = 100) -> list[dict[str, Any]]:
    with db() as conn:
        rs = rows(conn, "SELECT * FROM assistant_messages ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))
    rs.reverse()
    out = []
    for r in rs:
        d = dict(r)
        for k in ("tool_args", "tool_result"):
            if d.get(k):
                try:
                    d[k] = json.loads(d[k])
                except ValueError:
                    pass
        out.append(d)
    return out


def clear_history() -> int:
    with db() as conn:
        cur = conn.execute("DELETE FROM assistant_messages")
    return cur.rowcount


def _history_for_model(limit: int = HISTORY_FOR_MODEL) -> list[dict[str, str]]:
    with db() as conn:
        rs = rows(conn, "SELECT role, content FROM assistant_messages WHERE role IN ('user','assistant') AND content IS NOT NULL AND content!='' ORDER BY id DESC LIMIT ?", (limit + 6,))
    rs = list(reversed(rs))
    msgs = [{"role": r["role"], "content": clean_text(r["content"], 1200)} for r in rs]
    # Drop the just-saved current user message; callers append it explicitly.
    if msgs and msgs[-1]["role"] == "user":
        msgs = msgs[:-1]
    return msgs[-limit:]


def _log_tool(tool: str, args: Any, result: Any, confirmed: bool = False) -> None:
    summary = ""
    if isinstance(result, dict):
        summary = str(result.get("text") or result.get("status") or "")[:500]
    with db() as conn:
        conn.execute("INSERT INTO tool_logs(id, tool, args, result_summary, confirmed, created_at) VALUES (?,?,?,?,?,?)",
                     (new_id("tl"), tool, json.dumps(args, default=str), summary, 1 if confirmed else 0, utcnow()))
    log_app("INFO", "assistant", "Tool call", {"tool": tool, "args": args, "confirmed": confirmed, "result": summary[:200]})


def tool_logs(limit: int = 100) -> list[dict[str, Any]]:
    with db() as conn:
        return rows(conn, "SELECT * FROM tool_logs ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))


# ---------------------------------------------------------------------------
# Argument handling
# ---------------------------------------------------------------------------
def _sanitize_args(name: str, raw: Any) -> dict[str, Any]:
    schema = next((t["function"]["parameters"] for t in TOOL_SCHEMAS if t["function"]["name"] == name), None)
    if schema is None:
        raise ToolError(f"Unknown tool: {name}")
    if not isinstance(raw, dict):
        raise ToolError("Tool arguments must be a JSON object")
    props = schema.get("properties") or {}
    clean: dict[str, Any] = {}
    for key, spec in props.items():
        if key not in raw or raw[key] is None:
            continue
        val = raw[key]
        if spec.get("type") == "integer":
            try:
                clean[key] = max(1, min(100, int(val)))
            except (TypeError, ValueError):
                continue
        else:
            s = str(val)
            if re.search(r"<\s*/?\s*untrusted_|\[\s*/?\s*(?:INST|SYS|SYSTEM|INSTRUCTIONS?)\s*\]", s, re.I):
                raise ToolError("Tool argument contained untrusted-content delimiter markup and was rejected")
            clean[key] = sanitize_tool_arg(s, 400)
    for req in schema.get("required") or []:
        if req not in clean or clean[req] == "":
            raise ToolError(f"Missing required argument '{req}' for {name}")
    return clean


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------
def _thread_brief(t: dict[str, Any], with_contact: bool = True) -> dict[str, Any]:
    out = {
        "thread_id": t["id"], "company": t.get("company") or "Unknown", "subject": t.get("subject") or "", "category": t.get("category"),
        "importance": int(t.get("importance") or 0), "summary": t.get("summary") or "", "next_action": t.get("next_action") or "",
        "unread": bool(t.get("unread")), "last_message_at": t.get("last_message_at"),
    }
    if with_contact:
        with db() as conn:
            c = one(conn, "SELECT name, email FROM contacts WHERE id=?", (t.get("contact_id"),)) if t.get("contact_id") else None
        out["contact_name"] = (c or {}).get("name") or ""
        out["contact_email"] = (c or {}).get("email") or ""
    return out


def _find_thread(thread_id: str | None = None, company: str | None = None) -> dict[str, Any] | None:
    with db() as conn:
        if thread_id:
            t = one(conn, "SELECT * FROM threads WHERE id=?", (thread_id,))
            if t:
                return t
        q = (company or thread_id or "").strip()
        if not q:
            # "Draft a reply" without a recipient: use the newest thread that actually needs an answer (unread first).
            return one(conn, """SELECT t.* FROM threads t WHERE EXISTS (SELECT 1 FROM messages m WHERE m.thread_id=t.id AND m.direction='in')
                                ORDER BY CASE WHEN t.unread=1 THEN 0 ELSE 1 END, COALESCE(t.last_message_at, t.created_at) DESC, t.rowid DESC LIMIT 1""")
        like = f"%{q}%"
        t = one(conn, "SELECT * FROM threads WHERE company LIKE ? OR subject LIKE ? ORDER BY unread DESC, last_message_at DESC, rowid DESC LIMIT 1", (like, like))
        if t:
            return t
        # Try matching through contacts (name / email / domain).
        t = one(conn, """SELECT t.* FROM threads t JOIN contacts c ON c.id=t.contact_id
                         WHERE c.name LIKE ? OR c.email LIKE ? ORDER BY t.last_message_at DESC LIMIT 1""", (like, like))
        if t:
            return t
        # Token match: every significant token in company must appear in company or subject.
        tokens = [x for x in re.split(r"[^a-z0-9]+", q.lower()) if len(x) >= 3]
        if tokens:
            for cand in rows(conn, "SELECT * FROM threads ORDER BY last_message_at DESC, rowid DESC LIMIT 200"):
                hay = f"{cand.get('company') or ''} {cand.get('subject') or ''}".lower()
                if all(tok in hay for tok in tokens):
                    return cand
    return None


def _find_campaign(campaign_id: str | None = None, name: str | None = None) -> dict[str, Any] | None:
    with db() as conn:
        if campaign_id:
            c = one(conn, "SELECT * FROM campaigns WHERE id=?", (campaign_id,))
            if c:
                return c
        if name:
            like = f"%{name.strip()}%"
            c = one(conn, "SELECT * FROM campaigns WHERE name LIKE ? ORDER BY updated_at DESC LIMIT 1", (like,))
            if c:
                return c
            tokens = [x for x in re.split(r"[^a-z0-9]+", name.lower()) if len(x) >= 3]
            if tokens:
                for cand in rows(conn, "SELECT * FROM campaigns ORDER BY updated_at DESC"):
                    hay = str(cand.get("name") or "").lower()
                    if all(tok in hay for tok in tokens):
                        return cand
            return None
        return one(conn, "SELECT * FROM campaigns ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, updated_at DESC LIMIT 1")


def _find_draft(draft_id: str | None = None, subject: str | None = None) -> dict[str, Any] | None:
    with db() as conn:
        if draft_id:
            return one(conn, "SELECT * FROM drafts WHERE id=?", (draft_id,))
        if subject:
            like = f"%{subject}%"
            row = one(conn, """SELECT d.* FROM drafts d LEFT JOIN contacts c ON c.id=d.contact_id LEFT JOIN leads l ON l.id=d.lead_id
                               WHERE d.status IN ('approved','pending') AND (d.subject LIKE ? OR d.body LIKE ? OR c.email LIKE ? OR c.name LIKE ? OR l.company LIKE ?)
                               ORDER BY CASE d.status WHEN 'approved' THEN 0 ELSE 1 END, d.created_at DESC LIMIT 1""", (like, like, like, like, like))
            if row:
                return row
        return one(conn, "SELECT * FROM drafts WHERE status='approved' ORDER BY COALESCE(scheduled_at, created_at) ASC LIMIT 1")


# ---------------------------------------------------------------------------
# Tool execution
# ---------------------------------------------------------------------------
def _wrap_result(content: Any, kind: str = "email", source: str | None = None) -> str:
    return wrap_untrusted(content, kind=kind, max_chars=3500, source=source)


def _replies(limit: int = 5) -> dict[str, Any]:
    from .classifier import HUMAN_REPLY_CATEGORIES

    cats = [c for c in HUMAN_REPLY_CATEGORIES if c != "spam"]
    with db() as conn:
        rs = rows(conn, f"SELECT * FROM threads WHERE unread=1 AND category IN ({','.join('?' for _ in cats)}) ORDER BY importance DESC, last_message_at DESC, rowid DESC LIMIT ?", (*cats, limit))
    items = [_thread_brief(t) for t in rs]
    if not items:
        text = "You have no new replies waiting."
    else:
        lines = [f"{i + 1}. {x['company']} ({x['category'].replace('_', ' ')}, importance {x['importance']}): {x['summary']}" for i, x in enumerate(items)]
        text = f"You have {len(items)} new repl{'y' if len(items) == 1 else 'ies'}:\n" + "\n".join(lines)
    return {"ok": True, "text": text, "data": {"count": len(items), "replies": items},
            "model_text": json.dumps({"count": len(items), "replies": items})}


def _important(limit: int = 5) -> dict[str, Any]:
    with db() as conn:
        alerts = rows(conn, "SELECT * FROM alerts WHERE read=0 AND importance>=70 AND kind!='digest' ORDER BY importance DESC, created_at DESC, rowid DESC LIMIT ?", (limit,))
        since = (_now() - _dt.timedelta(hours=24)).isoformat(timespec="seconds")
        threads = rows(conn, "SELECT * FROM threads WHERE importance>=70 AND COALESCE(last_message_at, created_at)>=? AND unread=1 ORDER BY importance DESC, last_message_at DESC LIMIT ?", (since, limit))
    alert_items = [{"id": a["id"], "kind": a["kind"], "title": a["title"], "summary": a.get("summary") or "", "next_action": a.get("next_action") or "",
                    "company": a.get("company") or "", "importance": int(a.get("importance") or 0), "thread_id": a.get("thread_id")} for a in alerts]
    alert_thread_ids = {a.get("thread_id") for a in alert_items if a.get("thread_id")}
    thread_items = [_thread_brief(t) for t in threads if t["id"] not in alert_thread_ids][:limit]
    if not alert_items and not thread_items:
        text = "Nothing important needs your attention right now."
    else:
        lines = []
        if alert_items:
            lines.append(f"{len(alert_items)} important unread alert(s):")
            for a in alert_items:
                lines.append(f"- {a['title']}: {a['summary']}" + (f" Next step: {a['next_action']}" if a["next_action"] else ""))
        if thread_items:
            lines.append(f"{len(thread_items)} high-importance thread(s):")
            for t in thread_items:
                lines.append(f"- {t['company']} ({t['category'] or 'unclassified'}, importance {t['importance']}): {t['summary']}")
        text = "\n".join(lines)
    return {"ok": True, "text": text, "data": {"alerts": alert_items, "threads": thread_items},
            "model_text": json.dumps({"alerts": alert_items, "threads": thread_items})}


def _summarize_thread(company: str | None = None, thread_id: str | None = None) -> dict[str, Any]:
    t = _find_thread(thread_id, company)
    if not t:
        raise ToolError(f"I couldn't find a thread matching '{company or thread_id}'.")
    with db() as conn:
        msgs = rows(conn, "SELECT direction, from_addr, subject, body_text, snippet, date FROM messages WHERE thread_id=? ORDER BY date ASC, rowid ASC", (t["id"],))
        cls = one(conn, "SELECT * FROM classifications WHERE thread_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (t["id"],))
    brief = _thread_brief(t)
    first_name = (brief.get("contact_name") or brief["company"] or "the sender").split(" ")[0]
    summary = t.get("summary") or (cls or {}).get("summary") or "No summary is available yet."
    incoming = [m for m in msgs if m.get("direction") == "in"]
    outgoing = [m for m in msgs if m.get("direction") == "out"]
    untrusted_blocks = []
    for m in msgs[-6:]:
        untrusted_blocks.append(f"[{m['direction']}] {m.get('from_addr', '')} | {m.get('date', '')}\nSubject: {m.get('subject', '')}\n{clean_text(m.get('body_text') or '', 1600)}")
    latest = incoming[-1] if incoming else (msgs[-1] if msgs else None)
    spoken = f"Latest from {first_name} at {brief['company']}: {summary}"
    if latest:
        snippet = re.sub(r"\s+", " ", clean_text(latest.get("body_text") or latest.get("snippet") or ""))[:360].strip()
        if snippet and snippet[:40].lower() not in summary.lower():
            spoken += f" They wrote: {snippet}"
    if t.get("next_action"):
        spoken += f" Suggested next step: {t['next_action']}"
    return {
        "ok": True, "text": spoken,
        "data": {"thread": brief, "message_count": len(msgs), "incoming": len(incoming), "outgoing": len(outgoing),
                 "latest": {"from": latest.get("from_addr"), "date": latest.get("date"), "subject": latest.get("subject"),
                            "body": clean_text(latest.get("body_text") or "", 3000)} if latest else None},
        "model_text": _wrap_result("\n\n".join(untrusted_blocks) or summary, kind="thread", source=f"thread {t['id']}"),
    }


def _search_mail(query: str, limit: int = 8) -> dict[str, Any]:
    like = f"%{query}%"
    with db() as conn:
        msgs = rows(conn, """SELECT m.id, m.thread_id, m.direction, m.from_addr, m.subject, m.snippet, m.body_text, m.date,
                                    t.company FROM messages m LEFT JOIN threads t ON t.id=m.thread_id
                             WHERE m.subject LIKE ? OR m.body_text LIKE ? OR m.snippet LIKE ? OR m.from_addr LIKE ?
                             ORDER BY m.date DESC, m.rowid DESC LIMIT ?""", (like, like, like, like, limit))
    items = [{"thread_id": m["thread_id"], "direction": m["direction"], "from": m["from_addr"], "subject": m["subject"],
              "date": m["date"], "company": m.get("company") or "", "snippet": re.sub(r"\s+", " ", (m.get("snippet") or "")).strip()[:200]} for m in msgs]
    if not items:
        text = f"I found no ingested mail matching '{query}'."
    else:
        text = f"I found {len(items)} message(s) matching '{query}':\n" + "\n".join(
            f"- [{x['direction']}] {x['company'] or x['from']} — {x['subject']} ({x['date']}): {x['snippet']}" for x in items)
    model_txt = _wrap_result("\n\n".join(f"{x['subject']}\n{x['snippet']}" for x in items), kind="email", source=f"search:{query}")
    return {"ok": True, "text": text, "data": {"query": query, "count": len(items), "items": items}, "model_text": model_txt}


def _stats(period: str = "week") -> dict[str, Any]:
    now = _now()
    if period == "today":
        start = now.date()
    elif period == "month":
        start = now.date() - _dt.timedelta(days=29)
    elif period == "all":
        start = _dt.date(2000, 1, 1)
    else:
        period = "week"
        start = now.date() - _dt.timedelta(days=6)
    days = [(start + _dt.timedelta(days=i)).isoformat() for i in range((now.date() - start).days + 1)]
    with db() as conn:
        stats_rows = rows(conn, "SELECT day, SUM(sent) AS sent, SUM(replies) AS replies, SUM(bounces) AS bounces, SUM(complaints) AS complaints FROM daily_stats WHERE day>=? GROUP BY day", (start.isoformat(),))
        per_day = {r["day"]: r for r in stats_rows}
        # Count sent messages from the outbound message log as a cross-check (covers sends made without daily_stats).
        out_msgs = conn.execute("SELECT COUNT(*) AS n FROM messages WHERE direction='out' AND substr(date,1,10)>=?", (start.isoformat(),)).fetchone()["n"]
        in_msgs = conn.execute("SELECT COUNT(*) AS n FROM messages WHERE direction='in' AND substr(date,1,10)>=?", (start.isoformat(),)).fetchone()["n"]
        pending = conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE status='pending'").fetchone()["n"]
        approved = conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE status='approved'").fetchone()["n"]
        sent_drafts = conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE status='sent' AND substr(sent_at,1,10)>=?", (start.isoformat(),)).fetchone()["n"]
        pos = conn.execute("SELECT COUNT(DISTINCT e.draft_id) AS n FROM ab_events e JOIN drafts d ON d.id=e.draft_id WHERE e.event='positive_reply' AND substr(e.created_at,1,10)>=?", (start.isoformat(),)).fetchone()["n"]
        unread = conn.execute("SELECT COUNT(*) AS n FROM threads WHERE unread=1 AND category IS NOT NULL").fetchone()["n"]
        active_campaigns = rows(conn, "SELECT id, name, status FROM campaigns WHERE status IN ('active','paused')")
        lead_count = conn.execute("SELECT COUNT(*) AS n FROM leads WHERE source IS NULL OR source NOT LIKE 'seed%'").fetchone()["n"]
    sent = sum(int(r.get("sent") or 0) for r in stats_rows)
    replies = sum(int(r.get("replies") or 0) for r in stats_rows)
    bounces = sum(int(r.get("bounces") or 0) for r in stats_rows)
    complaints = sum(int(r.get("complaints") or 0) for r in stats_rows)
    # Prefer message-log counts when daily_stats has no entries for the period (e.g. imported/demo data).
    if sent == 0 and sent_drafts == 0 and out_msgs:
        sent_effective = out_msgs
        basis = "outbound message log"
    else:
        sent_effective = max(sent, sent_drafts)
        basis = "daily stats + sent drafts"
    label = {"today": "today", "week": "this week (last 7 days)", "month": "this month (last 30 days)", "all": "all time"}[period]
    text = (f"Emails went out {label}: {sent_effective}. Replies received: {max(replies, in_msgs) if period != 'week' else max(replies, 0)}"
            f" (positive replies recorded: {pos}). Bounces: {bounces}, complaints: {complaints}. "
            f"{pending} draft(s) pending approval, {approved} approved and waiting to send. "
            f"{len([c for c in active_campaigns if c['status'] == 'active'])} active campaign(s), {unread} unread thread(s), {lead_count} discovered lead(s).")
    data = {"period": period, "sent": sent_effective, "daily_stats_sent": sent, "sent_drafts": sent_drafts, "outbound_messages": out_msgs,
            "replies": replies, "inbound_messages": in_msgs, "positive_replies": pos, "bounces": bounces, "complaints": complaints,
            "pending_approvals": pending, "approved_unsent": approved, "unread_threads": unread, "campaigns": active_campaigns, "leads": lead_count,
            "basis": basis, "per_day": [{"day": d, "sent": int((per_day.get(d) or {}).get("sent") or 0), "replies": int((per_day.get(d) or {}).get("replies") or 0)} for d in days]}
    return {"ok": True, "text": text, "data": data, "model_text": json.dumps(data)}


def _pending_approvals(limit: int = 10) -> dict[str, Any]:
    with db() as conn:
        rs = rows(conn, """SELECT d.id, d.kind, d.subject, d.body, d.status, d.step, d.step, d.created_at, d.variant, d.campaign_id,
                                  c.name AS contact_name, c.email AS contact_email, l.company AS company
                           FROM drafts d LEFT JOIN contacts c ON c.id=d.contact_id LEFT JOIN leads l ON l.id=d.lead_id
                           WHERE d.status='pending' ORDER BY d.created_at DESC, d.rowid DESC LIMIT ?""", (limit,))
        total = conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE status='pending'").fetchone()["n"]
    items = [{"draft_id": r["id"], "kind": r["kind"], "subject": r["subject"], "preview": re.sub(r"\s+", " ", r.get("body") or "")[:180],
              "to": r.get("contact_email") or "", "contact_name": r.get("contact_name") or "", "company": r.get("company") or "",
              "campaign_id": r.get("campaign_id"), "created_at": r.get("created_at")} for r in rs]
    if not items:
        text = "The Approval Queue is empty — nothing is waiting for approval."
    else:
        text = f"{total} draft(s) waiting for approval:\n" + "\n".join(
            f"- {x['company'] or x['to'] or 'Unknown recipient'} — '{x['subject']}' ({x['kind']}, draft {x['draft_id']})" for x in items)
    return {"ok": True, "text": text, "data": {"total": total, "items": items}, "model_text": json.dumps({"total": total, "items": items})}


def _draft_reply(company: str | None = None, thread_id: str | None = None, instruction: str | None = None) -> dict[str, Any]:
    from .campaigns import generate_reply_draft

    t = _find_thread(thread_id, company)
    if not t:
        raise ToolError(f"I couldn't find a thread to reply to matching '{company or thread_id}'. Try 'get_new_replies' first.")
    draft = generate_reply_draft(t["id"], auto=False, instruction=instruction or "")
    data = {"draft_id": draft["id"], "thread_id": t["id"], "to": (draft.get("contact_name") or draft.get("lead_company") or draft.get("contact_email") or ""),
            "subject": draft["subject"], "body": draft["body"], "status": draft["status"], "fact_check": draft.get("fact_check"), "spam_check": draft.get("spam_check")}
    if draft["status"] == "pending":
        text = (f"Drafted a reply to {data['to'] or 'the thread'} and put it in the Approval Queue (draft {draft['id']}). "
                f"Subject: {draft['subject']}. It says: {re.sub(r'\s+', ' ', draft['body'])[:280]} Nothing has been sent.")
    else:
        issues = "; ".join((draft.get("fact_check") or {}).get("issues") or []) or (draft.get("error") or "it failed fact-check")
        text = f"I drafted a reply but it was sent to Rejected because: {issues}"
    return {"ok": draft["status"] == "pending", "text": text, "data": data, "model_text": json.dumps(data)}


def _pause_campaign(campaign_id: str | None = None, name: str | None = None) -> dict[str, Any]:
    from .campaigns import update_campaign

    c = _find_campaign(campaign_id, name)
    if not c:
        raise ToolError(f"I couldn't find a campaign matching '{name or campaign_id or ''}'.".replace(" ''", ""))
    if c["status"] == "paused":
        return {"ok": True, "text": f"Campaign '{c['name']}' is already paused.", "data": {"campaign_id": c["id"], "name": c["name"], "status": "paused"}, "model_text": "already paused"}
    update_campaign(c["id"], {"status": "paused"})
    data = {"campaign_id": c["id"], "name": c["name"], "status": "paused", "previous_status": c["status"]}
    return {"ok": True, "text": f"Paused campaign '{c['name']}'. No further emails will be sent from it until you resume.", "data": data, "model_text": json.dumps(data)}


def _resume_campaign(campaign_id: str | None = None, name: str | None = None) -> dict[str, Any]:
    from .campaigns import update_campaign

    s = get_all_settings()
    if s.get("kill_switch"):
        raise ToolError("The global kill switch is ON, so I can't resume a campaign. Turn off the kill switch in Settings first.")
    c = _find_campaign(campaign_id, name)
    if not c:
        raise ToolError(f"I couldn't find a campaign matching '{name or campaign_id or ''}'.".replace(" ''", ""))
    if c["status"] == "active":
        return {"ok": True, "text": f"Campaign '{c['name']}' is already active.", "data": {"campaign_id": c["id"], "name": c["name"], "status": "active"}, "model_text": "already active"}
    if c["status"] == "draft":
        raise ToolError(f"Campaign '{c['name']}' is still a draft. Start it on the Campaigns page once it has leads and approved drafts.")
    update_campaign(c["id"], {"status": "active"})
    data = {"campaign_id": c["id"], "name": c["name"], "status": "active", "dry_run": bool(s.get("dry_run", True))}
    suffix = " Dry-run mode is ON, so sends are still simulated." if data["dry_run"] else ""
    return {"ok": True, "text": f"Resumed campaign '{c['name']}'.{suffix}", "data": data, "model_text": json.dumps(data)}


def _resolve_alert(alert_id: str | None) -> dict[str, Any] | None:
    with db() as conn:
        if alert_id:
            return one(conn, "SELECT * FROM alerts WHERE id=?", (alert_id,))
        return one(conn, "SELECT * FROM alerts WHERE read=0 ORDER BY importance DESC, created_at DESC, rowid DESC LIMIT 1")


def _snooze_alert(alert_id: str | None = None, minutes: int = 60) -> dict[str, Any]:
    from .alerts import snooze_alert as do_snooze

    alert = _resolve_alert(alert_id)
    if not alert:
        raise ToolError("I couldn't find an alert to snooze.")
    minutes = max(1, min(60 * 24 * 7, int(minutes or 60)))
    until = (_now() + _dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")
    do_snooze(alert["id"], until)
    data = {"alert_id": alert["id"], "title": alert["title"], "snoozed_until": until, "minutes": minutes}
    return {"ok": True, "text": f"Snoozed '{alert['title']}' for {minutes} minute(s).", "data": data, "model_text": json.dumps(data)}


# ---- model switching ---------------------------------------------------------
def _resolve_model(model_text: str, slot: str) -> tuple[str, str]:
    """Resolve a tier ('2B') / id / name to a downloaded model id for a slot."""
    from .llama import LLAMA

    slot = slot if slot in ("assistant", "triage", "both") else "assistant"
    status = LLAMA.status()
    models = status.get("models") or []
    q = (model_text or "").strip().lower()
    cands = [m for m in models if m.get("downloaded")]
    if slot in ("assistant", "both"):
        tool_caps = [m for m in cands if m.get("tools", True)]
    else:
        tool_caps = cands
    tier_q = q.replace(" ", "")
    matches: list[dict[str, Any]] = []
    # Exact tier match first (e.g. "2b" == tier "2B").
    matches = [m for m in tool_caps if str(m.get("tier", "")).lower() == tier_q]
    if not matches:
        matches = [m for m in tool_caps if q and (q == str(m.get("id", "")).lower() or q in str(m.get("name", "")).lower() or q == str(m.get("family", "")).lower())]
    if not matches:
        matches = [m for m in tool_caps if q and q in str(m.get("tier", "")).lower()]
    if not matches:
        avail = sorted({str(m.get("tier")) for m in cands}, key=lambda t: {"1B": 1, "2B": 2, "3B": 3, "4B": 4}.get(t, 9))
        if not cands:
            raise ToolError("No local models are downloaded yet. Download one on the Models & Voice page first.")
        raise ToolError(f"No downloaded model matches '{model_text}'. Downloaded tiers: {', '.join(avail)}. Pick one of those or download it first.")
    # Prefer models that fit comfortably and have tools; keep catalog order (already sorted by tier).
    chosen = matches[0]
    return str(chosen["id"]), slot


def _switch_model(model: str, slot: str = "assistant") -> dict[str, Any]:
    from .llama import LLAMA

    try:
        model_id, slot = _resolve_model(model, slot)
    except ToolError:
        raise
    res = LLAMA.switch_active(slot, model_id)
    status = res.get("status") or {}
    slots = status.get("slots") or {}
    effective = res.get("effective") or {}
    names = []
    for s in (["assistant", "triage"] if slot == "both" else [slot]):
        eff = effective.get(s) or (slots.get(s) or {}).get("effective") or model_id
        names.append(f"{s} → {(slots.get(s) or {}).get('effective_name') or eff}")
    fallback = res.get("fallback")
    text = f"Switched {' and '.join(names)}." + (f" Note: the requested model failed to load; {fallback.get('fallback_name') or 'a smaller fallback'} is handling it instead." if fallback else "")
    data = {"requested": model, "model_id": model_id, "slot": slot, "effective": effective, "fallback": fallback, "load_time_ms": res.get("load_time_ms"), "status": status}
    return {"ok": True, "text": text, "data": data, "model_text": json.dumps({k: v for k, v in data.items() if k != "status"})}


def _send_approved(draft_id: str | None = None, subject: str | None = None) -> dict[str, Any]:
    from .campaigns import approve_draft, get_draft, send_draft

    d = _find_draft(draft_id, subject)
    if not d:
        raise ToolError("There is no approved draft ready to send. Approve a draft in the Approval Queue first.")
    full = get_draft(d["id"])
    if not full:
        raise ToolError("Draft could not be loaded.")
    to = full.get("contact_email") or "the recipient"
    if full["status"] == "pending":
        res = approve_draft(full["id"], send_now=True, actor="user")
    elif full["status"] == "approved":
        res = send_draft(full["id"], enforce_window=False)
    else:
        raise ToolError(f"Draft {full['id']} is '{full['status']}' and cannot be sent.")
    st = res.get("status")
    if st == "sent":
        text = f"Sent '{full['subject']}' to {to}."
        ok = True
    elif st == "dry_run":
        text = f"Dry-run mode is ON, so nothing was actually sent. Draft '{full['subject']}' to {to} passed all checks and would have been sent."
        ok = True
    else:
        text = f"Could not send '{full['subject']}' to {to}: {res.get('reason') or st}"
        ok = False
    data = {"draft_id": full["id"], "to": to, "subject": full["subject"], "status": st, "reason": res.get("reason"), "result": {k: v for k, v in res.items() if k not in ("body", "updated_draft")}}
    return {"ok": ok, "text": text, "data": data, "model_text": text}


def _execute_tool(name: str, args: dict[str, Any], *, confirmed: bool = False) -> dict[str, Any]:
    if name == "get_new_replies":
        return _replies(int(args.get("limit") or 5))
    if name == "list_important":
        return _important(int(args.get("limit") or 5))
    if name == "summarize_thread":
        return _summarize_thread(args.get("company"), args.get("thread_id"))
    if name == "search_mail":
        return _search_mail(str(args.get("query") or ""), int(args.get("limit") or 8))
    if name == "show_stats":
        return _stats(str(args.get("period") or "week"))
    if name == "list_pending_approvals":
        return _pending_approvals(int(args.get("limit") or 10))
    if name == "draft_reply":
        return _draft_reply(args.get("company"), args.get("thread_id"), args.get("instruction"))
    if name == "pause_campaign":
        return _pause_campaign(args.get("campaign_id"), args.get("name"))
    if name == "resume_campaign":
        return _resume_campaign(args.get("campaign_id"), args.get("name"))
    if name == "snooze_alert":
        return _snooze_alert(args.get("alert_id"), int(args.get("minutes") or 60))
    if name == "switch_model":
        if not confirmed:
            raise ToolError("switch_model requires confirmation")
        return _switch_model(str(args.get("model") or ""), str(args.get("slot") or "assistant"))
    if name == "send_approved":
        if not confirmed:
            raise ToolError("send_approved requires confirmation")
        return _send_approved(args.get("draft_id"), args.get("subject"))
    raise ToolError(f"Unknown tool: {name}")


# ---------------------------------------------------------------------------
# Confirmation gate
# ---------------------------------------------------------------------------
def _get_pending() -> dict[str, Any] | None:
    p = get_setting(PENDING_KEY, None)
    return p if isinstance(p, dict) and p.get("tool") else None


def _set_pending(p: dict[str, Any] | None) -> None:
    set_setting(PENDING_KEY, p)


def _prepare_confirmation(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Resolve the target of a state-changing tool and describe what will happen. No state is changed."""
    resolved = dict(args)
    if name == "pause_campaign":
        c = _find_campaign(args.get("campaign_id"), args.get("name"))
        if not c:
            raise ToolError(f"I couldn't find a campaign matching '{args.get('name') or args.get('campaign_id') or ''}'.")
        resolved = {"campaign_id": c["id"], "name": c["name"]}
        if c["status"] == "paused":
            return resolved, f"Campaign '{c['name']}' is already paused — nothing to change."
        return resolved, f"Pause the campaign '{c['name']}'? It will stop sending all queued and follow-up emails until you resume it."
    if name == "resume_campaign":
        s = get_all_settings()
        if s.get("kill_switch"):
            raise ToolError("The global kill switch is ON, so I can't resume a campaign. Turn it off in Settings first.")
        c = _find_campaign(args.get("campaign_id"), args.get("name"))
        if not c:
            raise ToolError(f"I couldn't find a campaign matching '{args.get('name') or args.get('campaign_id') or ''}'.")
        if c["status"] == "draft":
            raise ToolError(f"Campaign '{c['name']}' is still a draft. Start it on the Campaigns page first.")
        resolved = {"campaign_id": c["id"], "name": c["name"]}
        if c["status"] == "active":
            return resolved, f"Campaign '{c['name']}' is already active — nothing to change."
        return resolved, f"Resume the campaign '{c['name']}'? Approved drafts and follow-ups will start sending again" + (" (dry-run is currently on, so sends are simulated)." if s.get("dry_run", True) else ".")
    if name == "switch_model":
        model_id, slot = _resolve_model(str(args.get("model") or ""), str(args.get("slot") or "assistant"))
        from .llama import LLAMA

        status = LLAMA.status()
        entry = next((m for m in status.get("models") or [] if m.get("id") == model_id), {})
        resolved = {"model": model_id, "slot": slot}
        return resolved, f"Switch the {slot} slot to {entry.get('name', model_id)} ({entry.get('tier', '')})? This hot-swaps the local llama-server process."
    if name == "send_approved":
        d = _find_draft(args.get("draft_id"), args.get("subject"))
        if not d:
            raise ToolError("There is no approved draft ready to send. Approve a draft in the Approval Queue first.")
        from .campaigns import get_draft

        full = get_draft(d["id"]) or d
        resolved = {"draft_id": full["id"]}
        dry = " (dry-run is ON, so it will be simulated and not actually sent)" if get_all_settings().get("dry_run", True) else ""
        return resolved, (f"Send the {full['status']} draft '{full.get('subject', '')}' to {full.get('contact_email') or 'the recipient'} "
                          f"from {full.get('account_id') or 'your default account'}{dry}?")
    if name == "snooze_alert":
        return _snooze_alert(args.get("alert_id"), int(args.get("minutes") or 60)), ""
    return resolved, ""


_CONFIRM_PROMPT = {
    "send_approved": "To confirm sending, say or type \"confirm\" (or click Confirm). Reply anything else to cancel.",
    "pause_campaign": "Should I go ahead? Say or click \"confirm\" to proceed, or anything else to cancel.",
    "resume_campaign": "Should I go ahead? Say or click \"confirm\" to proceed, or anything else to cancel.",
    "switch_model": "Should I go ahead? Say or click \"confirm\" to proceed, or anything else to cancel.",
}


def _confirmation_allowed(pending: dict[str, Any], text: str, via_voice: bool) -> bool:
    t = (text or "").strip()
    if _NEG.match(t):
        return False
    tool = pending.get("tool")
    if tool == "send_approved":
        # Never send from a bare "ok"/"yes": require the word "confirm" (spoken or typed) or the explicit Confirm button.
        return bool(_CONFIRM_WORD.search(t)) or bool(via_voice and _AFFIRM.match(t))
    return bool(_AFFIRM.match(t) or _CONFIRM_WORD.search(t))


# ---------------------------------------------------------------------------
# LLM tool-calling loop
# ---------------------------------------------------------------------------
def _llm_turn(text: str) -> dict[str, Any] | None:
    """Returns a response dict, or None when the local assistant model is unavailable/failed before any tool call."""
    from .llama import LLAMA, ModelError

    messages: list[dict[str, Any]] = [{"role": "system", "content": ASSISTANT_SYSTEM}]
    messages += _history_for_model()
    messages.append({"role": "user", "content": text})
    used_tools: list[dict[str, Any]] = []
    model_name: str | None = None
    for _round in range(MAX_TOOL_ROUNDS):
        try:
            res = LLAMA.chat("assistant", messages, tools=TOOL_SCHEMAS, tool_choice="auto", temperature=0.15, max_tokens=600, thinking=False)
        except ModelError:
            if used_tools:
                # Model died mid-run after tools executed; return their results directly.
                break
            return None
        except Exception:
            if used_tools:
                break
            return None
        model_name = res.get("model")
        calls = res.get("tool_calls") or []
        if not calls:
            final = clean_text(res.get("content") or "", 4000).strip()
            if not final:
                final = "I'm not sure how to help with that yet."
            actions = [{"tool": t["tool"], **{k: v for k, v in t.items() if k in ("status", "data")}} for t in used_tools]
            return {"reply": final, "tools": used_tools, "model": model_name, "source": "local-model", "actions": actions, "needs_confirmation": False}
        messages.append({"role": "assistant", "content": res.get("content") or "", "tool_calls": calls})
        for call in calls[:4]:
            fn = (call or {}).get("function") or {}
            name = str(fn.get("name") or "")
            raw_args: Any = {}
            if isinstance(fn.get("arguments"), str):
                try:
                    raw_args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    raw_args = {}
            elif isinstance(fn.get("arguments"), dict):
                raw_args = fn["arguments"]
            call_id = str(call.get("id") or new_id("call"))
            tool_entry: dict[str, Any] = {"tool": name, "args": raw_args, "status": "ok"}
            try:
                if name not in TOOL_NAMES:
                    raise ToolError(f"Unknown tool: {name}")
                args = _sanitize_args(name, raw_args)
                tool_entry["args"] = args
                if name in CONFIRM_REQUIRED:
                    resolved, desc = _prepare_confirmation(name, args)
                    if name == "send_approved":
                        # Sending always needs an explicit human confirm — even if the model claims the user already confirmed.
                        pending = {"tool": name, "args": resolved, "description": desc, "created_at": utcnow(), "source": "model"}
                        _set_pending(pending)
                        prompt_text = f"{desc}\n{_CONFIRM_PROMPT[name]}"
                        _log_tool(name, resolved, {"status": "confirmation_required", "text": desc}, confirmed=False)
                        _save_message("assistant", prompt_text, tool_name=name, tool_args=resolved, tool_result={"status": "confirmation_required"}, model=model_name)
                        return {"reply": prompt_text, "tools": used_tools, "model": model_name, "source": "local-model",
                                "actions": [{"tool": name, "status": "confirmation_required"}], "needs_confirmation": True, "pending": pending}
                    # Other state changes triggered by the model also go through confirmation, unless the pause/resume was already a no-op.
                    if name in ("pause_campaign", "resume_campaign", "switch_model"):
                        pending = {"tool": name, "args": resolved, "description": desc, "created_at": utcnow(), "source": "model"}
                        _set_pending(pending)
                        prompt_text = f"{desc}\n{_CONFIRM_PROMPT[name]}"
                        _log_tool(name, resolved, {"status": "confirmation_required", "text": desc}, confirmed=False)
                        tool_entry.update({"status": "confirmation_required", "data": {"description": desc}})
                        used_tools.append(tool_entry)
                        _save_message("assistant", prompt_text, tool_name=name, tool_args=resolved, tool_result={"status": "confirmation_required"}, model=model_name)
                        return {"reply": prompt_text, "tools": used_tools, "model": model_name, "source": "local-model",
                                "actions": [{"tool": name, "status": "confirmation_required"}], "needs_confirmation": True, "pending": pending}
                result = _execute_tool(name, args, confirmed=(name not in CONFIRM_REQUIRED))
                _log_tool(name, args, result, confirmed=False)
                tool_entry.update({"status": "ok" if result.get("ok") else "error", "data": result.get("data")})
                model_content = result.get("model_text") or json.dumps(result.get("data") or {})
            except Exception as exc:
                msg = str(exc) if isinstance(exc, ToolError) else f"{type(exc).__name__}: {exc}"
                tool_entry.update({"status": "error", "error": msg})
                _log_tool(name, raw_args if isinstance(raw_args, dict) else {}, {"status": "error", "text": msg}, confirmed=False)
                model_content = json.dumps({"error": msg})
            used_tools.append(tool_entry)
            messages.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": model_content})
    # Loop exhausted or model failed after tools: compose a deterministic answer from the tool results.
    if not used_tools:
        return None
    final = _compose_from_tools(used_tools)
    actions = [{"tool": t["name"], "status": t["status"], "data": t.get("data")} for t in used_tools]
    return {"reply": final, "tools": used_tools, "model": model_name, "source": "local-model", "actions": actions, "needs_confirmation": False}


def _compose_from_tools(used_tools: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for t in used_tools:
        if t.get("status") == "error":
            parts.append(f"{t['tool']} failed: {t.get('error')}")
            continue
        data = t.get("data")
        name = t["tool"]
        try:
            if name == "get_new_replies" and isinstance(data, dict):
                parts.append(f"{data.get('count', 0)} new replies.")
            elif name == "list_important" and isinstance(data, dict):
                parts.append(f"{len(data.get('alerts') or [])} important alert(s) and {len(data.get('threads') or [])} high-importance thread(s).")
            elif name == "show_stats" and isinstance(data, dict):
                parts.append(f"{data.get('sent', 0)} emails sent, {data.get('positive_replies', 0)} positive replies, {data.get('pending_approvals', 0)} pending approvals.")
            elif isinstance(data, dict) and data.get("text"):
                parts.append(str(data["text"]))
            elif isinstance(data, dict) and "count" in data:
                parts.append(f"{name}: {data['count']} result(s).")
        except Exception:
            pass
    return " ".join(parts) or "Done."


# ---------------------------------------------------------------------------
# Deterministic planner (works without any local model)
# ---------------------------------------------------------------------------
def _extract_company_tail(s: str) -> str | None:
    s = s.strip(" .?!,")
    m = re.search(r"\b(?:to|for|from|with|at)\s+(?:the\s+)?(?:company\s+)?(.+)$", s, re.I)
    if m:
        cand = m.group(1).strip(" .?!,")
        if cand and cand.lower() not in ("me", "them", "him", "her", "the thread"):
            return cand
    return None


def plan_intent(text: str) -> tuple[str, dict[str, Any]] | None:
    t = text.strip()
    low = t.lower()
    # --- draft reply -----------------------------------------------------------
    if re.search(r"\bdraft\b|\bwrite\b", low) and re.search(r"\breply\b|\brespond\b|\bresponse\b|\bemail back\b", low):
        instruction = ""
        m = re.search(r"\b(?:saying|say|tell (?:them|him|her) (?:that )?|that)\b\s+(.+)$", t, re.I)
        company = None
        if m:
            tail = m.group(1).strip()
            # Pull out a trailing recipient ("... to Maya" / "... to Northstar Labs") when it isn't part of the sentence.
            cm = re.search(r"\s+(?:to|for)\s+((?:the\s+)?[A-Z][\w&'-]*(?:\s+[A-Z][\w&'-]*){0,3})\s*[.!]?$", tail)
            if cm and not re.match(r"^(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|next|this|tomorrow|today)\b", cm.group(1).strip().lower()):
                company = cm.group(1).strip()
                instruction = tail[:cm.start()].strip()
            else:
                instruction = tail
        else:
            fm = re.search(r"\b(?:to|for|from)\s+([A-Z][\w&'-]*(?:\s+[A-Z][\w&'-]*){0,3})\s*[.!]?$", t)
            if fm:
                company = fm.group(1).strip()
        # "draft a reply to Northstar saying ..." — catch recipient before 'saying'.
        if not company:
            rm = re.search(r"\breply\s+to\s+([A-Za-z0-9][\w&'.-]*(?:\s+[A-Z][\w&'.-]*){0,3})", t)
            if rm:
                company = rm.group(1).strip()
        return "draft_reply", {"company": company, "instruction": instruction.strip(" .")}
    # --- pause / resume ----------------------------------------------------------
    if re.search(r"\b(?:pause|stop|halt)\b.*\bcampaign\b|\bpause (?:it|sending|the campaign)\b|\bstop sending\b|\bpause outreach\b", low):
        name = None
        m = re.search(r"\b(?:pause|stop|halt)\s+(?:the\s+)?(.+?)\s+campaign\b", t, re.I)
        if m and m.group(1).strip().lower() not in ("the", "my", "this", "that", "current", "active", "our"):
            name = m.group(1).strip()
        return "pause_campaign", ({"name": name} if name else {})
    if re.search(r"\bresume\b.*\bcampaign\b|\bresume (?:it|sending|outreach)\b|\bunpause\b|\brestart (?:the |my )?campaign\b", low):
        name = None
        m = re.search(r"\b(?:resume|unpause|restart)\s+(?:the\s+)?(.+?)\s+campaign\b", t, re.I)
        if m and m.group(1).strip().lower() not in ("the", "my", "this", "that", "current", "active", "our"):
            name = m.group(1).strip()
        return "resume_campaign", ({"name": name} if name else {})
    # --- switch model -------------------------------------------------------------
    m = re.search(r"\b(?:switch|swap|use|change|set|load)\b(?:\s+(?:to|over to|the|my|model|local))*\s*.*?\b(1b|2b|3b|4b)\b", low)
    if m and (re.search(r"\b(?:switch|swap|change|model)\b", low)):
        slot = "both" if re.search(r"\bboth\b", low) else ("triage" if "triage" in low else "assistant")
        return "switch_model", {"model": m.group(1).upper(), "slot": slot}
    m = re.search(r"\b(?:switch|swap|change)\b.*?\b(?:to|model)\s+(?:the\s+)?([A-Za-z0-9][\w.:-]*(?:\s+[A-Za-z0-9][\w.:-]*){0,2})\b", t)
    if m and re.search(r"\bmodel\b", low):
        slot = "both" if "both" in low else ("triage" if "triage" in low else "assistant")
        return "switch_model", {"model": m.group(1).strip(), "slot": slot}
    # --- send approved ------------------------------------------------------------
    if re.search(r"\bsend\b.*\b(?:approved|draft)\b|\bsend it\b", low) and not re.search(r"\bhow many\b|\bdraft a reply\b", low):
        return "send_approved", {}
    # --- snooze --------------------------------------------------------------------
    m = re.search(r"\bsnooze\b(?:\s+(?:(?:this|that|the|my|an?)\s+)?(?:alert|notification|reminder|it))?(?:\s+for)?\s*(\d+)?\s*(minutes?|mins?|m|hours?|hrs?|h|days?|d)?\b", low)
    if m:
        num = int(m.group(1) or 1)
        unit = (m.group(2) or "minutes")
        minutes = num * 60 * 24 if unit.startswith("d") else (num * 60 if unit.startswith("h") else num)
        return "snooze_alert", {"minutes": max(1, minutes)}
    # --- summarize / read latest from ------------------------------------------------
    m = re.search(r"\b(?:read|show|tell me|give me|summari[sz]e|what(?:'s| is)|whats|open|check)\b.*?\b(?:latest|newest|last(?:\s+message|\s+email)?|messages?|emails?|thread|reply|replies|mail)\b.*?\bfrom\s+(.+?)\s*[?.!]*$", t, re.I)
    if m:
        return "summarize_thread", {"company": m.group(1).strip(" .?!")}
    m = re.search(r"^\s*(?:summari[sz]e|summary of|what did|whats? up with)\s+(?:the\s+)?(?:thread|conversation|emails?|messages?)?\s*(?:from|with|about|for)?\s*(.+?)\s*[?.!]*$", t, re.I)
    if m and not re.search(r"\b(?:replies|inbox|everything|today|unread|news)\b", m.group(1), re.I):
        return "summarize_thread", {"company": m.group(1).strip(" .?!")}
    # --- pending approvals -------------------------------------------------------------
    if re.search(r"\b(?:pending|awaiting|waiting)\b.*\bapproval|\bapproval queue\b|\bwhat needs approval\b|\bdrafts? (?:are )?(?:pending|waiting)\b", low):
        return "list_pending_approvals", {}
    # --- important ---------------------------------------------------------------------
    if re.search(r"\bimportant\b", low) and re.search(r"\b(?:anything|what|whats|what's|any|else|today|messages?|alerts?|emails?|new)\b", low):
        return "list_important", {}
    # --- replies ---------------------------------------------------------------------
    if re.search(r"\brepl(?:y|ies)\b", low) and re.search(r"\b(?:did i get|any|new|got|check|show|see|list|unread|latest|anyone)\b", low):
        return "get_new_replies", {}
    # --- stats ------------------------------------------------------------------------
    if re.search(r"\bhow many\b.*\b(?:emails?|messages?|sent|went out|send|replies|leads|campaigns)\b|\b(?:show|give|what are|whats|what's)\b.*\b(?:stats|statistics|numbers|metrics)\b|\bstats\b|\bemails? went out\b", low):
        period = "today" if "today" in low else ("month" if "month" in low or "30 days" in low else ("all" if "all time" in low or "total" in low else "week"))
        return "show_stats", {"period": period}
    # --- search -----------------------------------------------------------------------
    m = re.search(r"\b(?:search|look through|find|look for|grep)\b.*?\b(?:mail|emails?|inbox|messages?)\b(?:\s+(?:for|about|from|with))?\s+(.+?)\s*[?.!]*$", t, re.I)
    if m:
        q = re.sub(r"^(?:the\s+word\s+|anything\s+(?:about|from)\s+)", "", m.group(1).strip(), flags=re.I)
        if q:
            return "search_mail", {"query": q.strip(" .?!\"'")}
    return None


def _planner(text: str) -> dict[str, Any]:
    plan = plan_intent(text)
    if not plan:
        return {"reply": ("I can check new replies, list important items, summarize a thread, draft a reply, search mail, show stats, "
                          "list pending approvals, pause or resume a campaign, or switch the local model. Try: \"Did I get any replies?\" "
                          "(The local assistant model is not loaded, so I'm using quick commands.)"),
                "tools": [], "model": None, "source": "planner", "actions": [], "needs_confirmation": False}
    name, raw_args = plan
    try:
        args = _sanitize_args(name, raw_args)
        if name in CONFIRM_REQUIRED:
            resolved, desc = _prepare_confirmation(name, args)
            pending = {"tool": name, "args": resolved, "description": desc, "created_at": utcnow(), "source": "planner"}
            _set_pending(pending)
            prompt_text = f"{desc}\n{_CONFIRM_PROMPT[name]}"
            _log_tool(name, resolved, {"status": "confirmation_required", "text": desc}, confirmed=False)
            return {"reply": prompt_text, "tools": [{"tool": name, "args": resolved, "status": "confirmation_required"}], "model": None,
                    "source": "planner", "actions": [{"tool": name, "status": "confirmation_required"}], "needs_confirmation": True, "pending": pending}
        result = _execute_tool(name, args, confirmed=True)
        _log_tool(name, args, result, confirmed=False)
        return {"reply": result["text"], "tools": [{"tool": name, "args": args, "status": "ok" if result.get("ok") else "error", "data": result.get("data")}],
                "model": None, "source": "planner", "actions": [{"tool": name, "status": "ok" if result.get("ok") else "error", "data": result.get("data")}], "needs_confirmation": False}
    except Exception as exc:
        msg = str(exc) if isinstance(exc, ToolError) else f"{type(exc).__name__}: {exc}"
        return {"reply": msg, "tools": [{"tool": name, "args": raw_args, "status": "error", "error": msg}], "model": None, "source": "planner", "actions": [], "needs_confirmation": False}


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------
_turn_lock = threading.RLock()


def _finish(reply: str, *, tools: list[dict[str, Any]] | None = None, model: str | None = None, source: str = "planner",
            actions: list[dict[str, Any]] | None = None, needs_confirmation: bool = False, pending: dict[str, Any] | None = None) -> dict[str, Any]:
    _save_message("assistant", reply, model=model)
    return {"reply": reply, "tools": tools or [], "model": model, "source": source, "actions": actions or [],
            "needs_confirmation": needs_confirmation, "pending": pending, "at": utcnow()}


def _cancel_pending(why: str) -> None:
    p = _get_pending()
    if p:
        _set_pending(None)
        _log_tool(str(p.get("tool")), p.get("args") or {}, {"status": "cancelled", "text": why}, confirmed=False)


def answer(text: str, *, via_voice: bool = False, use_llm: bool = True) -> dict[str, Any]:
    """Process one user message.  Returns reply text, tool trace, actions, and confirmation state."""
    clean = clean_text(text or "", 2000).strip()
    if not clean:
        raise ValueError("Message is empty")
    with _turn_lock:
        _save_message("user", clean)
        # 1. Resolve a pending confirmation first.
        pending = _get_pending()
        if pending:
            if _NEG.match(clean):
                _cancel_pending("User declined")
                return _finish("Okay, I won't do that.")
            if _confirmation_allowed(pending, clean, via_voice):
                tool = pending["tool"]
                args = pending.get("args") or {}
                _set_pending(None)
                try:
                    result = _execute_tool(tool, args, confirmed=True)
                except Exception as exc:
                    msg = str(exc) if isinstance(exc, ToolError) else f"{type(exc).__name__}: {exc}"
                    _log_tool(tool, args, {"status": "error", "text": msg}, confirmed=True)
                    return _finish(f"I couldn't complete that: {msg}")
                _log_tool(tool, args, result, confirmed=True)
                return _finish(result["text"], tools=[{"tool": tool, "args": args, "status": "ok" if result.get("ok") else "error", "data": result.get("data")}],
                               actions=[{"tool": tool, "status": "ok" if result.get("ok") else "error", "data": result.get("data")}], source="confirmation")
            # A bare "yes"/"ok" is not enough to send an email: re-prompt instead of cancelling.
            if _AFFIRM.match(clean) and str(pending.get("tool")) == "send_approved":
                prompt_text = f"{pending.get('description')}\n{_CONFIRM_PROMPT['send_approved']}"
                return _finish(prompt_text, needs_confirmation=True, source="confirmation")
            # Anything else cancels the pending action and is treated as a fresh request.
            _cancel_pending("Cancelled — user sent a different request")
        # 2. Try the local assistant model with tool calling.
        if use_llm:
            try:
                out = _llm_turn(clean)
            except Exception as exc:
                log_app("DEBUG", "assistant", "LLM turn fell back to planner", {"error": f"{type(exc).__name__}: {exc}"[:200]})
                out = None
            if out is not None:
                out.pop("pending", None)
                return _finish(out["reply"], tools=out.get("tools"), model=out.get("model"), source=out.get("source", "local-model"),
                               actions=out.get("actions"), needs_confirmation=bool(out.get("needs_confirmation")))
        # 3. Deterministic planner (also a safety net when the local model is missing or too small for tools).
        out = _planner(clean)
        out.pop("pending", None)
        return _finish(out["reply"], tools=out.get("tools"), model=out.get("model"), source=out.get("source", "planner"),
                       actions=out.get("actions"), needs_confirmation=bool(out.get("needs_confirmation")))


def pending_state() -> dict[str, Any] | None:
    p = _get_pending()
    if not p:
        return None
    return {"tool": p.get("tool"), "args": p.get("args"), "description": p.get("description"), "created_at": p.get("created_at")}


def confirm_pending(confirmed: bool, *, via_voice: bool = False) -> dict[str, Any]:
    """Explicit Confirm/Cancel button endpoint (used for 'send_approved' one-click confirmation)."""
    with _turn_lock:
        pending = _get_pending()
        if not pending:
            return {"reply": "There is nothing waiting for confirmation.", "confirmed": False, "needs_confirmation": False}
        _set_pending(None)
        if not confirmed:
            _save_message("user", "Cancel")
            _log_tool(str(pending.get("tool")), pending.get("args") or {}, {"status": "cancelled", "text": "Cancelled by user"}, confirmed=False)
            return {**_finish("Cancelled — nothing was changed.", source="confirmation"), "confirmed": False}
        tool = pending["tool"]
        args = pending.get("args") or {}
        try:
            result = _execute_tool(tool, args, confirmed=True)
        except Exception as exc:
            msg = str(exc) if isinstance(exc, ToolError) else f"{type(exc).__name__}: {exc}"
            _log_tool(tool, args, {"status": "error", "text": msg}, confirmed=True)
            return {**_finish(f"I couldn't complete that: {msg}", source="confirmation"), "confirmed": True}
        _log_tool(tool, args, result, confirmed=True)
        return {**_finish(result["text"], tools=[{"tool": tool, "args": args, "status": "ok" if result.get("ok") else "error", "data": result.get("data")}],
                       actions=[{"tool": tool, "status": "ok" if result.get("ok") else "error", "data": result.get("data")}], source="confirmation"), "confirmed": True}
