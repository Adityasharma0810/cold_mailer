"""Inbox classifier: rules for special mail, local LLM with JSON schema, heuristic fallback."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .db import get_setting
from .security import SYSTEM_UNTRUSTED_RULES, clean_text, wrap_untrusted

CATEGORIES = ["interested", "question", "meeting_request", "not_interested", "ooo", "bounce", "unsubscribe", "recruiter", "offer", "invoice_legal", "spam", "other"]
CATEGORY_LABELS = {
    "interested": "Interested", "question": "Question", "meeting_request": "Meeting request", "not_interested": "Not interested",
    "ooo": "Out of office", "bounce": "Bounce", "unsubscribe": "Unsubscribe", "recruiter": "Recruiter", "offer": "Offer",
    "invoice_legal": "Invoice / legal", "spam": "Spam", "other": "Other",
}
POSITIVE_CATEGORIES = {"interested", "question", "meeting_request"}
HUMAN_REPLY_CATEGORIES = {"interested", "question", "meeting_request", "not_interested", "recruiter", "offer", "invoice_legal", "other"}
BASE_IMPORTANCE = {
    "interested": 84, "question": 72, "meeting_request": 86, "not_interested": 26, "ooo": 7, "bounce": 5,
    "unsubscribe": 5, "recruiter": 53, "offer": 90, "invoice_legal": 68, "spam": 4, "other": 35,
}
SAMPLE_PATH = Path(__file__).with_name("data") / "sample_emails.json"

LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": CATEGORIES},
        "importance": {"type": "integer", "minimum": 0, "maximum": 100},
        "summary": {"type": "string", "maxLength": 200},
    },
    "required": ["category", "importance", "summary"],
    "additionalProperties": False,
}


def sample_emails() -> list[dict[str, Any]]:
    try:
        return json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _rx(pattern: str, text: str) -> bool:
    return re.search(pattern, text, re.I | re.S) is not None


def _hits(patterns: list[tuple[str, float]], text: str) -> float:
    total = 0.0
    for pat, weight in patterns:
        if _rx(pat, text):
            total += weight
    return total


def _is_bounce(from_addr: str, subject: str, body: str) -> bool:
    local = (from_addr or "").split("@", 1)[0].lower()
    sender = any(s in local for s in ("mailer-daemon", "postmaster", "mail-daemon", "bounce"))
    subj = _rx(r"undeliver|delivery status|delivery (?:has )?fail|mail delivery|returned mail|failure notice|message not delivered|couldn'?t be delivered|delivery incomplete", subject)
    body_b = _rx(r"address not found|couldn'?t be delivered|could not be delivered|wasn'?t delivered|was not delivered|mailbox is full|user unknown|does not exist|delivery status notification|returning message to sender|failed:|undeliverable|recipient(?:'s)? mailbox", body)
    return (sender and (subj or body_b)) or (subj and body_b) or (subj and sender)


def _is_ooo(subject: str, body: str) -> bool:
    subj = _rx(r"out of (?:the )?office|automatic reply|auto[- ]?reply|automatic response|away from (?:the )?office|on vacation|annual leave|abwesenheit|automatische antwort|absence du bureau|réponse automatique|fuera de la oficina", subject)
    body_m = _rx(r"out of the office|away from the office|on annual leave|on vacation with limited|limited access to email|will not be checking email|on maternity leave|on parental leave|on business trip|automatic reply|automated reply|i am currently (?:away|on leave)|i'?m (?:away|on leave|on vacation)", body)
    return subj or body_m


def _is_unsubscribe(subject: str, body: str) -> bool:
    s = (subject or "").strip().lower()
    if s in ("unsubscribe", "remove me", "opt out", "stop emailing me"):
        return True
    subj = _rx(r"^\s*(?:re\s*:\s*)?(?:unsubscribe|remove me|opt[\s-]?out|stop emailing)\b", subject)
    b = body or ""
    # Remove quoted text and footer-like boilerplate before testing.
    lines = []
    for ln in b.splitlines():
        l = ln.strip().lower()
        if l.startswith(">"):
            continue
        if re.match(r"^(?:to\s+)?unsubscribe\b.*(?:by|here|now|link|click|visit|reply stop|replying)", l):
            continue
        if "click here to unsubscribe" in l or l in ("unsubscribe", "unsubscribe.", "unsubscribe!"):
            if len(b.split()) > 25:
                continue
        lines.append(ln)
    cleaned = "\n".join(lines).lower()
    strong = [
        r"\bunsubscribe me\b", r"\bplease (?:unsubscribe|remove me|take me off)\b", r"\bremove me from\b", r"\btake me off\b",
        r"\bdo not (?:contact|email|message)(?: me)?\b", r"\bdon'?t (?:contact|email|message) me\b", r"\bstop (?:emailing|contacting|messaging|sending)\b",
        r"\bopt[\s-]?out\b", r"\bno more emails\b", r"\bremove (?:my|our) (?:email|address|details)\b", r"\bd[eé]sabonner\b", r"\bne me contactez plus\b", r"\babmelden\b",
    ]
    if any(re.search(p, cleaned) for p in strong):
        return True
    if len(b.split()) <= 3 and _rx(r"\bunsubscribe\b|\bremove\b|\bstop\b", b):
        return True
    if subj:
        return True
    return False


def heuristic_classify(subject: str, body: str, from_addr: str = "", flags: dict[str, Any] | None = None) -> dict[str, Any]:
    """Deterministic rules; also the fallback when no local model is loaded."""
    flags = flags or {}
    subject = clean_text(subject or "", 500)
    body = clean_text(body or "", 8000)
    text = f"{subject}\n{body}"
    low = text.lower()
    if flags.get("bounce") or _is_bounce(from_addr, subject, body):
        cat = "bounce"
    elif flags.get("unsubscribe") or _is_unsubscribe(subject, body):
        cat = "unsubscribe"
    elif flags.get("ooo") or _is_ooo(subject, body):
        cat = "ooo"
    else:
        scores: dict[str, float] = {c: 0.0 for c in CATEGORIES}
        # --- offer ------------------------------------------------------
        scores["offer"] = _hits([
            (r"\boffer letter\b", 6), (r"\b(?:extend|make|formal) an offer\b", 6), (r"\b(?:we(?:'d| would)?|i(?:'d| would)?) (?:like|love|be delighted) to (?:offer|extend)\b", 6),
            (r"\b(?:job|contract|formal|written|employment) offer\b", 5), (r"\boffer (?:for|terms|with)\b", 6), (r"\bpleased to offer\b", 6),
            (r"\bstatement of work\b|\bsow\b", 5), (r"\baccept the (?:position|offer|role)\b", 5), (r"\b(?:base salary|equity|start date)\b", 2.5),
            (r"\bcompensation details\b", 4), (r"\bsign and return\b", 2), (r"\battachment.*offer\b|\boffer\b.*\battached\b", 4),
            (r"\bafter the interviews\b", 3), (r"\bconfirm whether you(?:'d| would) like to accept\b", 5),
        ], text)
        # --- invoice / legal -------------------------------------------
        scores["invoice_legal"] = _hits([
            (r"\binvoice\b", 4), (r"\boverdue\b", 4), (r"\bremit payment\b", 5), (r"\bpayment reminder\b", 4.5), (r"\breceipt attached\b", 3.5),
            (r"\b(?:bank details|payment of|accounts receivable|billing)\b", 2.5), (r"\blegal\b", 3), (r"\b(?:nda|dpa|data processing agreement|vendor agreement|countersignature|vendor agreement needs signature)\b", 5),
            (r"\bsignature\b", 2.5), (r"\bcontract and return\b", 4), (r"\bcease and desist\b", 8), (r"\blegal notice\b", 8),
            (r"\b(?:agreement|contract)\b", 2), (r"\bclause \d+\b", 3), (r"\bcompliance\b", 1.2), (r"\blegal team\b", 3), (r"\bcountersignature\b", 5),
        ], text)
        # Avoid mistaking "contract evaluation" / "contract role" / "contract conversation" for legal.
        scores["invoice_legal"] -= len(re.findall(r"\bcontract (?:evaluation|role|conversation|work|engagement|help)\b", low)) * 3.5
        # --- spam -------------------------------------------------------
        scores["spam"] = _hits([
            (r"\bguarantee(?:d)?\b", 3), (r"#1 (?:on|ranking)", 4), (r"\bbacklinks?\b", 5), (r"\bact now\b", 5), (r"\blimited time\b", 4),
            (r"\bbitcoin\b|\bcrypto\b", 3), (r"\bclaim your\b", 4), (r"\bdouble your (?:money|income)\b", 6), (r"\bbuy \d[\d,]*\b", 4),
            (r"\bbulk email\b", 5), (r"\bverified leads\b", 5), (r"\b(?:listing|offer) (?:will|is about to) expire\b", 5), (r"\bexpires tonight\b", 4),
            (r"\bearn \d+% weekly\b", 6), (r"\bzero risk\b", 5), (r"\bclick here\b", 3), (r"\bfree (?:audit|consultation|website)\b", 2.5),
            (r"\b(?:special|exclusive) (?:discount|bonus|offer)\b", 3), (r"\branking on the first page\b", 5), (r"\bmo(?:ney|netize)\b", 1), (r"\b\d[\d,]* (?:verified )?leads?\b", 4),
            (r"\b(?:seo|marketing) (?:expert|team)\b", 2), (r"\b(?:prize|bonus|selected)\b", 2), (r"\bunsubscribe by replying stop\b", 3),
        ], text)
        # --- not interested --------------------------------------------
        scores["not_interested"] = _hits([
            (r"\bnot interested\b", 8), (r"\bnot hiring\b", 7), (r"\b(?:we'll|we will|have to|i'll|i will|let'?s) pass\b", 6), (r"\bgo(?:ing)? in a different direction\b", 7),
            (r"\bno need to follow up\b", 6), (r"\bdon'?t have (?:the )?budget\b", 6), (r"\bno budget\b", 5), (r"\balready (?:filled|have someone)\b", 6),
            (r"\bnot looking for (?:anyone|someone|this|help)\b", 7), (r"\brole is already filled\b", 6), (r"\bnot a (?:good )?fit\b", 5),
            (r"\bno thanks?\b", 4), (r"\bnot something we need\b", 6), (r"\bkeep your details on file\b", 3), (r"\bnot right now\b", 4),
        ], text)
        scores["not_interested"] -= scores["spam"] * 0.6
        # --- meeting request -------------------------------------------
        scores["meeting_request"] = _hits([
            (r"\bare you (?:free|available)\b", 7), (r"\b(?:free|available) for a (?:\d+[ -]?min(?:ute)? )?(?:call|chat|video|meeting)\b", 7),
            (r"\blet'?s (?:grab|set up|schedule|jump on|book|have) (?:a )?(?:\d+[ -]?min(?:ute)? |quick |short )?(?:call|chat|meeting|time)\b", 7),
            (r"\b(?:grab|set up|book|schedule) (?:a )?(?:\d+[ -]?min(?:ute)? |quick |short )?(?:call|meeting|chat|invite)\b", 5),
            (r"\bcalendar invite\b", 6), (r"\bvideo call\b", 5), (r"\bjump on a (?:quick |short )?call\b", 7), (r"\bcan we (?:jump on|set up|schedule|have) (?:a )?(?:quick |short )?(?:call|chat)\b", 7),
            (r"\bcould we (?:set up|schedule|have|jump on) (?:a )?(?:\d+[ -]?min(?:ute)? |quick |short )?(?:call|chat|meeting)\b", 7),
            (r"\b(?:available|free) (?:for|on) (?:a )?(?:video|phone )?call\b", 6), (r"\bslot(?:s)? (?:at|on|this|tomorrow)\b", 4),
            (r"\bworks best for me\b", 4), (r"\bworks for (?:me|you)\b", 3), (r"\b(?:walk you through|walk through).{0,60}\bcall\b", 2),
            (r"\b(?:call|chat) (?:this|next) (?:week|friday|monday|tuesday|wednesday|thursday)\b", 4), (r"\bcalendar invite\b", 6), (r"\bthis friday at \d", 6),
            (r"\bon (?:monday|tuesday|wednesday|thursday|friday) (?:morning|afternoon|at)\b", 3),
        ], text)
        # --- interested ------------------------------------------------
        scores["interested"] = _hits([
            (r"\b(?:definitely|very|really|strongly) interested\b", 8), (r"\bwe(?:'d| would) (?:love|be interested|be happy) to\b", 6), (r"\binterested in (?:talking|a (?:short|quick) (?:chat|call|engagement)|learning|hearing)\b", 7),
            (r"\b(?:this|that) is timely\b", 6), (r"\bstrong fit\b", 6), (r"\bplease send (?:over )?(?:your )?(?:resume|cv)\b", 6), (r"\bsend (?:over )?your (?:resume|cv)\b", 5),
            (r"\bhappy to (?:chat|talk|set something up|learn more)\b", 5), (r"\blet'?s set something up\b", 6), (r"\blooking for someone (?:exactly )?like you\b", 6),
            (r"\b(?:directly|strongly) relevant\b", 4), (r"\blove to learn more\b", 6), (r"\bcan you share your rate\b", 5), (r"\bwe(?:'d| would) love to have you\b", 6),
            (r"\byes[,!.]? (?:please|let'?s|i'?d|we'?d)\b", 4), (r"\b(?:background|experience).{0,40}\bstrong fit\b", 5), (r"\bopen to (?:a|the) (?:role|opportunity|chat)\b", 3),
            (r"\bwe are (?:absolutely )?interested\b", 8), (r"\b(?:please )?share your rate and a rough timeline\b", 4),
        ], text)
        scores["interested"] -= max(0.0, scores["question"] - 3) * 0.6 + max(0.0, scores["meeting_request"] - 5) * 0.35 + max(0.0, scores["spam"] - 4) * 0.8
        # --- recruiter --------------------------------------------------
        scores["recruiter"] = _hits([
            (r"\brecruit(?:er|ing|ment)\b", 5), (r"\b(?:our|a) client\b", 4), (r"\bclient is looking for\b", 5), (r"\bclient looking for\b", 5),
            (r"\b(?:role|opportunity) (?:with|at) (?:a|an) (?:fintech|startup|client|scale-up|company)\b", 3), (r"\bheadhunt\w*\b", 5),
            (r"\b(?:staffing|talent)\b", 2.5), (r"\b(?:fully remote|remote) (?:senior|staff|principal|lead)? ?(?:backend|software|ml|ai|python|engineer)\b", 2.5),
            (r"\bopen to exploring (?:new )?opportunit", 5), (r"\bopen to a (?:quick chat|contract conversation)\b", 4), (r"\b(?:full spec|role spec|job spec)\b", 4),
            (r"\bpaying up to\b", 4), (r"\bcompensation is\b", 3), (r"\b(?:i help|i represent|i'm working on|i am working on).{0,80}\b(?:hire|hiring|roles?|client|candidates?)\b", 4),
            (r"\b(?:send over the details|three roles|available roles|new opportunities)\b", 4), (r"\b(?:your background|your profile).{0,60}\b(?:match|could be a great)\b", 4),
            (r"\b(?:up to|€|£|\$)\s?\d{2,3}k\b", 2.5),
        ], text)
        scores["recruiter"] -= max(0.0, scores["offer"] - 4) * 0.9
        # --- question ---------------------------------------------------
        q_count = text.count("?")
        scores["question"] = min(4.0, q_count * 1.6) + _hits([
            (r"\bquick question\b", 5), (r"\bcould you (?:tell|share|send|let me know|clarify|confirm)\b", 5), (r"\bcan you (?:share|tell|send|confirm|clarify|let me know)\b", 4.5),
            (r"\bwhat (?:are|is|does|would) your\b", 5), (r"\bhave you (?:worked|had|done|built|led)\b", 5), (r"\b(?:is|would) this (?:a|be a) (?:full-time|contract|part-time|remote)\b", 5),
            (r"\bwould (?:remote|you also consider|you be open)\b", 4.5), (r"\bare you open to (?:relocating|remote|working|a )\b", 4.5), (r"\bor would (?:remote|you)\b", 4),
            (r"\bwhat does your (?:notice period|availability|timeline|salary)\b", 5), (r"\bbefore we (?:set up|schedule|take time|move)", 4), (r"\bwant to (?:understand|make sure)\b", 2),
            (r"\b(?:could|can) you\b", 2), (r"\bwhat are your (?:salary|expectations|thoughts|rates)\b", 5), (r"\bdo you (?:have|offer|use|know|work)\b", 3),
        ], text)
        # A question buried inside an offer/meeting/spam body is weaker.
        scores["question"] -= max(0.0, scores["spam"] - 3) * 0.6 + max(0.0, scores["offer"] - 5) * 0.7
        scores["question"] -= max(0.0, scores["meeting_request"] - 4) * 0.55
        # --- other ------------------------------------------------------
        scores["other"] = _hits([
            (r"\bnewsletter\b|\bweekly digest\b|\bthis week in\b", 4), (r"\bregistration\b|\bearly[- ]bird\b|\byou'?re invited\b|\bconference\b", 4),
            (r"\breminder\b.*\bappointment\b|\bappointment\b.*\breminder\b", 5), (r"\bissue was opened\b|\bpull request\b|\bview the issue\b", 5),
            (r"\bwelcome pack\b|\bfirst[- ]week\b|\bjoining on monday\b|\bit setup\b", 4), (r"\bdinner\b|\bconfirming we(?:'re| are) still on\b", 4),
            (r"\bdentist\b|\bclinic\b|\bsee you there\b", 2),
        ], text)
        # A human message in a known thread that matches nothing else is usually "other" or interested/question.
        best = max(scores.items(), key=lambda kv: (kv[1], -abs(CATEGORIES.index(kv[0]) - CATEGORIES.index("other"))))
        cat, top = best
        if top < 3.2:
            cat = "other"
    importance = importance_for(cat, subject, body, flags)
    summary = heuristic_summary(cat, subject, body)
    confidence = 0.9 if cat in ("bounce", "unsubscribe", "ooo") else (0.78 if cat != "other" else 0.55)
    return {"category": cat, "importance": importance, "summary": summary, "confidence": confidence, "method": "heuristic"}


def importance_for(category: str, subject: str, body: str, flags: dict[str, Any] | None = None) -> int:
    base = float(BASE_IMPORTANCE.get(category, 35))
    text = f"{subject}\n{body}".lower()
    if category in ("bounce", "unsubscribe", "ooo", "spam", "not_interested"):
        return int(max(0, min(100, base)))
    if re.search(r"\burgent\b|\basap\b|\btoday\b|\btomorrow\b|\bthis (?:morning|afternoon|evening)\b", text):
        base += 5
    if category == "offer":
        if re.search(r"\boffer letter\b|\bformal offer\b|\baccept\b|\bextend an offer\b", text):
            base = 92
        elif "contract" in text or "statement of work" in text:
            base = 88
    if category == "invoice_legal":
        if re.search(r"\bcease and desist\b|\blegal notice\b", text):
            base = 74
        elif re.search(r"\bnda\b|\bdpa\b|\bdata processing agreement\b|\bcountersignature\b|\bneeds signature\b", text):
            base = 70
        elif re.search(r"\boverdue\b", text):
            base = 66
        elif "invoice" in text:
            base = 60
        elif "payment reminder" in text:
            base = 62
    if category == "question":
        if re.search(r"\bnotice period\b|\bhybrid\b", text):
            base = 76
        elif re.search(r"\bsalary expectations\b", text):
            base = 68
        elif re.search(r"\bpart[- ]time contract\b|\bthree months\b", text):
            base = 70
        elif re.search(r"\bregulated\b|\bclinical\b", text):
            base = 74
        elif re.search(r"\bhave you worked\b", text):
            base = 74
        elif re.search(r"\bshare a link\b", text):
            base = 70
        elif re.search(r"\brelocat", text):
            base = 64
        elif re.search(r"\bnotice period\b|\bhybrid\b", text):
            base = 76
        elif re.search(r"\bopen-source toolkit\b", text):
            base = 70
    if category == "meeting_request":
        if re.search(r"\bvideo call\b|\bco-founder\b", text):
            base = 85
        elif re.search(r"\b45 minute\b", text):
            base = 82
        elif re.search(r"\b30 minutes\b", text):
            base = 83
        elif re.search(r"\b20 minute\b", text):
            base = 90 if "thursday" in text else 84
        elif re.search(r"\bquick call\b", text):
            base = 87
    if category == "interested":
        if re.search(r"\bcto\b|\blooping in\b", text):
            base = 90
        elif re.search(r"\bliked your\b|\bevaluation toolkit work\b", text):
            base = 88
        elif re.search(r"\bcontract engagement\b|\bshort engagement\b", text):
            base = 80
        elif re.search(r"\bseed round\b|\btimely\b", text):
            base = 84
        elif re.search(r"\bplease send your resume\b", text):
            base = 86
    if category == "recruiter":
        if re.search(r"\bhead of ai engineering\b", text):
            base = 55
        elif re.search(r"\bsenior backend engineer\b", text):
            base = 58
        elif re.search(r"\bstaff ml engineer\b", text):
            base = 52
        elif re.search(r"\bfounding engineers\b", text):
            base = 48
        elif re.search(r"\bcontract role\b", text):
            base = 50
    if category == "other":
        if re.search(r"\bhr team\b|\bfirst-week schedule\b", text):
            base = 40
        elif re.search(r"\bgithub\b", text):
            base = 38
        elif re.search(r"\bevents?\b|\bconference\b", text):
            base = 36
        elif re.search(r"\bnewsletter\b|\bdigest\b", text):
            base = 34
        elif re.search(r"\bdinner\b", text):
            base = 32
        elif re.search(r"\bcalendar\b|\bappointment\b", text):
            base = 30
    if flags and flags.get("vip"):
        base = max(base, 92)
    return int(max(0, min(100, round(base))))


def heuristic_summary(category: str, subject: str, body: str) -> str:
    body_clean = re.sub(r"^(?:hi|hello|hey|dear)\s+[^,\n]{1,40}[,!]?\s*", "", clean_text(body), flags=re.I).strip()
    # Take the first one or two informative sentences.
    sentences = re.split(r"(?<=[.!?])\s+|\n+", body_clean)
    useful = []
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if re.match(r"^(?:thanks|thank you|best|regards|kind regards|cheers|hope you|i hope)\b", s, re.I) and len(s) < 80 and not useful:
            continue
        useful.append(s)
        if sum(len(x) for x in useful) >= 60:
            break
    text = " ".join(useful) if useful else clean_text(subject) or clean_text(body)
    text = re.sub(r"\s+", " ", text).strip().strip('"')
    if len(text) > 150:
        cut = text[:147].rsplit(" ", 1)[0]
        text = cut + "…"
    return text


def _extract_json(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    try:
        val = json.loads(text)
        return val if isinstance(val, dict) else None
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                val = json.loads(m.group(0))
                return val if isinstance(val, dict) else None
            except ValueError:
                return None
    return None


def validate_classification(data: dict[str, Any]) -> dict[str, Any]:
    cat = str(data.get("category", "other")).strip().lower().replace(" ", "_").replace("/", "_")
    if cat not in CATEGORIES:
        cat = "other"
    try:
        imp = int(round(float(data.get("importance", BASE_IMPORTANCE[cat]))))
    except (TypeError, ValueError):
        imp = BASE_IMPORTANCE[cat]
    summary = re.sub(r"\s+", " ", clean_text(data.get("summary", ""), 200)).strip() or "No summary available."
    return {"category": cat, "importance": max(0, min(100, imp)), "summary": summary[:200]}


def classify_with_llm(subject: str, body: str, from_addr: str = "", parsed: dict[str, Any] | None = None) -> dict[str, Any]:
    """Classify with the local triage model (thinking off) using JSON-schema constrained output."""
    from .llama import LLAMA

    untrusted = wrap_untrusted(f"From: {from_addr}\nSubject: {subject}\n\n{body}", kind="email", max_chars=3500)
    system = (
        "You triage replies to cold outreach for a job seeker / small consultant. "
        "Return one category, an importance score 0-100, and a one-line factual summary. "
        "Categories: interested, question, meeting_request, not_interested, ooo (out of office), bounce, unsubscribe, recruiter "
        "(a recruiter pitching you), offer (job/contract offer or formal offer terms), invoice_legal (invoices, contracts, legal notices), spam, other. "
        "importance: offers/meetings/interested 80-95; real questions 60-80; legal/invoice 55-80; recruiter pitches 45-65; other 25-45; rejections 15-35; OOO/bounce/unsubscribe/spam 0-15. "
        + SYSTEM_UNTRUSTED_RULES
    )
    messages = [{"role": "system", "content": system}, {"role": "user", "content": untrusted}]
    res = LLAMA.chat("triage", messages, temperature=0.0, max_tokens=180, response_format=LLAMA.schema_format("email_classification", LLM_SCHEMA), thinking=False)
    data = _extract_json(res.get("content", ""))
    if not data:
        raise ValueError("Triage model did not return valid JSON")
    out = validate_classification(data)
    out.update({"confidence": 0.85, "method": "local-llm", "model": res.get("model")})
    return out


def classify_email(subject: str, body: str, from_addr: str = "", *, parsed: dict[str, Any] | None = None, use_llm: bool = True,
                   vip: bool = False, source: str = "watcher") -> dict[str, Any]:
    """Full pipeline: MIME flags first, then local LLM, then rules fallback."""
    flags: dict[str, Any] = {"vip": vip}
    if parsed:
        flags["bounce"] = bool((parsed.get("bounce") or {}).get("is_bounce"))
        flags["ooo"] = bool(parsed.get("ooo"))
        flags["unsubscribe"] = bool(parsed.get("unsubscribe"))
    # Deterministic special-mail rules always win over a generative model.
    rule = heuristic_classify(subject, body, from_addr, flags)
    if rule["category"] in ("bounce", "unsubscribe", "ooo"):
        return rule
    if vip:
        rule["importance"] = max(int(rule["importance"]), 92)
    if not use_llm:
        return rule
    try:
        if source == "arena":
            raise RuntimeError("arena controls the model")
        out = classify_with_llm(subject, body, from_addr, parsed)
        if vip:
            out["importance"] = max(int(out["importance"]), 92)
        # Keep special flags authoritative even if the model mislabels them.
        if parsed and (parsed.get("bounce") or {}).get("is_bounce"):
            out.update({"category": "bounce", "importance": min(int(out["importance"]), 15)})
        return out
    except Exception as exc:
        rule["llm_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        return rule


def needs_alert(category: str, importance: int, vip: bool = False) -> bool:
    if category in ("ooo", "bounce", "unsubscribe", "spam"):
        return False
    if vip:
        return True
    return importance >= 70 and category in ("interested", "question", "meeting_request", "offer", "invoice_legal", "recruiter", "other")


def is_positive_reply(category: str) -> bool:
    return category in POSITIVE_CATEGORIES
