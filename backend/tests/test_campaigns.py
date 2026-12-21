"""Campaigns: persona, fact-check, spam-risk, 3 cloud variants, approval queue, auto-send gates, sequences, auto-pause, A/B stats."""
from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest
from conftest import install_fake_model


def _uid() -> str:
    return uuid.uuid4().hex[:8]


class FakeSMTP:
    def __init__(self):
        self.sent: list[tuple[str, list[str], bytes]] = []
        self.logged_in = None

    def ehlo(self):
        return (250, b"ok")

    def has_extn(self, name):
        return name.lower() == "starttls"

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        self.logged_in = (user, password)
        return (235, b"ok")

    def sendmail(self, from_addr, to_addrs, msg):
        self.sent.append((from_addr, list(to_addrs), msg))
        return {}

    def quit(self):
        pass


def _make_account(tag: str = "camp") -> dict:
    from coldpilot import accounts as acct
    email_addr = f"{tag}-{_uid()}@acme-mail.example"
    created = acct.create_imap_account({"name": f"Camp {tag}", "email": email_addr, "password": "app-password-123", "imap_host": "imap.example.test",
                                        "imap_port": 993, "imap_ssl": 1, "smtp_host": "smtp.example.test", "smtp_port": 587, "smtp_ssl": 0,
                                        "daily_cap": 30, "warmup_enabled": 0})
    return acct.get_account(created["id"])


def _make_lead_contact(company: str, email_addr: str, *, score: float = 80.0, country: str = "United States") -> tuple[str, str]:
    from coldpilot.db import db, new_id, utcnow
    lid, cid = new_id("lead"), new_id("ct")
    now = utcnow()
    with db() as conn:
        conn.execute("INSERT INTO leads(id, company, domain, country, sector, source, description, score, stage, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (lid, company, email_addr.split("@")[1], country, "AI", "test", f"{company} builds evaluation tools for AI teams.", score, "new", now, now))
        conn.execute("INSERT INTO contacts(id, lead_id, name, title, role, email, email_label, confidence, mx_valid, is_role, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (cid, lid, "Maya Rao", "Head of Engineering", "engineering", email_addr, "found", 0.9, 1, 0, now))
    return lid, cid


def _make_persona() -> dict:
    from coldpilot.campaigns import create_persona
    return create_persona({
        "name": f"Alex Persona {_uid()}", "full_name": "Alex Doe", "email": "alex@acme-mail.example", "location": "Austin, TX",
        "pitch": "I build evaluation toolkits for LLM apps and have shipped 3 research demos used by 2 university labs.",
        "resume_text": "Alex Doe - CS senior at State University. Research assistant in the NLP lab. Built an evaluation toolkit for retrieval pipelines.",
        "skills": ["Python", "PyTorch", "LLM evaluation", "FastAPI"], "do_not_say": ["guaranteed results", "world-class"],
        "tone_samples": "Short, direct, friendly. No hype.", "is_default": True,
    })


def _clean_variants(company: str = "Northstar Labs"):
    return [
        {"subject": "Evaluation toolkit for your RAG pipeline", "angle": "demo", "body": "Hi Maya,\n\nI'm a CS senior at State University. I built an evaluation toolkit for retrieval pipelines and would love to show it to your team.\n\nWould you be open to a short chat?\n\nAlex"},
        {"subject": "Quick question about evaluation at your team", "angle": "question", "body": "Hi Maya,\n\nI'm Alex, a CS senior at State University working on an evaluation toolkit for retrieval pipelines. Is evaluation something your team is thinking about right now?\n\nAlex"},
        {"subject": "Research demo for your team", "angle": "research", "body": "Hi Maya,\n\nI'm a research assistant in the NLP lab at State University and built an evaluation toolkit for retrieval pipelines. Could I send a short demo to your team?\n\nAlex"},
    ]


@pytest.mark.usefixtures("unlocked")
def test_fact_check_rules_catch_invented_claims_and_pass_grounded_drafts(monkeypatch):
    from coldpilot.llama import LLAMA
    def unavailable(*args, **kwargs):
        raise RuntimeError("Offline rules test")
    monkeypatch.setattr(LLAMA, "chat", unavailable)
    from coldpilot.campaigns import fact_check_draft, spam_risk
    from coldpilot.db import db, one

    persona = _make_persona()
    with db() as conn:
        lead = one(conn, "SELECT * FROM leads ORDER BY created_at ASC LIMIT 1")
    good = ("Hi Maya,\n\nI'm a CS senior at State University. I built an evaluation toolkit for retrieval pipelines and would love to show it to the team at "
            f"{lead['company']}.\n\nWould you be open to a short chat?\n\nAlex")
    r = fact_check_draft(good, persona, lead)
    assert r["passed"] is True and r["issues"] == [], r
    assert r["method"] == "rules"

    bad_num = fact_check_draft("Hi Maya,\n\nMy toolkit improved accuracy by 472% at State University.\n\nAlex", persona, lead)
    assert bad_num["passed"] is False and any("472" in i for i in bad_num["issues"]), bad_num

    for text, needle in [
        ("I loved your podcast on evaluation at State University.", "admiration"),
        ("Congratulations on your recent launch, from your friends at State University.", "news"),
        ("I can guarantee a perfect rollout from State University.", "Guarantee"),
        ("I graduated from Stanford and now study at State University.", "Employer"),
    ]:
        res = fact_check_draft(text, persona, lead)
        assert res["passed"] is False, (text, res)
        assert any(needle in i for i in res["issues"]), (text, res)

    # Spam-risk: clean plain text is low risk; hype/links/caps/free offer stack up.
    clean = spam_risk(good)
    assert clean["risk"] == "low" and clean["passed"] is True and clean["score"] < 20
    spammy = spam_risk("ACT NOW!!! GUARANTEED RESULTS - 100% FREE consultation, click here: http://a.example http://b.example $$$ limited time offer, work from home")
    assert spammy["risk"] == "high" and spammy["passed"] is False and spammy["score"] >= 55
    assert any("too many exclamation" in f for f in spammy["flags"]) and any("links" in f for f in spammy["flags"])


@pytest.mark.usefixtures("unlocked")
def test_generate_three_variants_queues_for_approval_and_rejects_unsafe_variant(monkeypatch):
    from coldpilot import campaigns as C
    from coldpilot.db import db, one, set_setting

    set_setting("dry_run", True)
    persona = _make_persona()
    account = _make_account("gen")
    company = f"Variant Labs {_uid()}"
    lid, cid = _make_lead_contact(company, f"maya-{_uid()}@variantlabs.example", score=95.0)
    camp = C.create_campaign({"name": f"Variants {_uid()}", "mode": "job", "goal": "Intro chat", "persona_id": persona["id"], "account_id": account["id"], "auto_send": False})
    C.update_campaign(camp["id"], {"status": "active"})
    added = C.add_leads_to_campaign(camp["id"], lead_ids=[lid], limit=5)
    assert added["added"] == 1

    seen = {}

    def fake_generate(task, messages, **kwargs):
        seen["task"] = task
        seen["schema"] = json.dumps(kwargs.get("schema") or {})
        seen["messages"] = messages
        seen["max_tokens"] = kwargs.get("max_tokens")
        variants = _clean_variants(company)
        # Variant B fabricates a metric -> must be rejected by the local fact-check.
        variants[1]["body"] = "Hi Maya,\n\nI'm a CS senior at State University and my toolkit improved accuracy by 994% at " + company + ".\n\nAlex"
        return {"text": json.dumps({"variants": variants}), "provider": "groq", "model": "test-writer", "usage_tokens": 123}

    monkeypatch.setattr(C.ROUTER, "generate", fake_generate)
    drafts = C.generate_variants(camp["id"], cid)
    assert len(drafts) == 3, drafts
    assert [d["variant"] for d in drafts] == ["A", "B", "C"]
    assert [d["ab_group"] for d in drafts] == ["A", "B", "C"]
    assert [d["status"] for d in drafts] == ["pending", "rejected", "pending"]
    assert [d["kind"] for d in drafts] == ["initial"] * 3
    assert drafts[1]["error"] and "Fact-check rejected" in drafts[1]["error"]
    assert drafts[0]["fact_check"]["passed"] is True and drafts[0]["spam_check"]["risk"] != "high"
    assert drafts[0]["provider"] == "groq" and drafts[0]["model"] == "test-writer"
    assert drafts[0]["subject"] == "Evaluation toolkit for your RAG pipeline"
    assert "State University" in drafts[0]["body"]
    assert seen["task"] == "cold_email" and "variants" in seen["schema"]
    joined = json.dumps(seen["messages"])
    assert "evaluation toolkit" in joined and company in joined and "State University" in joined

    # Even though the lead score is 95, approval is the default (auto_send is off): nothing is approved or sent.
    with db() as conn:
        n_approved = conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE campaign_id=? AND status='approved'", (camp["id"],)).fetchone()["n"]
        n_sent = conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE campaign_id=? AND status='sent'", (camp["id"],)).fetchone()["n"]
    assert n_approved == 0 and n_sent == 0
    # Calling generate_variants again is idempotent while pending variants exist.
    again = C.generate_variants(camp["id"], cid)
    assert {d["id"] for d in again} == {drafts[0]["id"], drafts[2]["id"]}

    # A human approval turns the chosen variant into "approved" and rejects its siblings.
    res = C.approve_draft(drafts[0]["id"], send_now=False)
    assert res["ok"] is True and res["draft"]["status"] == "approved"
    assert C.get_draft(drafts[2]["id"])["status"] == "rejected"
    assert "Another variant was approved" in C.get_draft(drafts[2]["id"])["error"]
    for recheck in (True, False):
        changed = C.update_draft(drafts[0]["id"], body="Thanks for your time." if recheck else "Thank you for your time.",
                                 include_files=False, recheck=recheck, run_llm=False)
        assert changed["status"] == "pending" and not changed["include_files"]
        assert not any(changed[k] for k in ("approved_at", "approved_by", "approved_email", "scheduled_at"))
        with pytest.raises(ValueError, match="Only approved"):
            C.send_draft(changed["id"], dry_run=True)
        C.approve_draft(changed["id"])


@pytest.mark.usefixtures("unlocked")
def test_auto_send_requires_threshold_and_blocks_negotiation_or_blocked_categories(monkeypatch):
    from coldpilot import campaigns as C
    from coldpilot.db import db, one, set_setting

    set_setting("dry_run", True)
    set_setting("random_delay_min_s", 0)
    set_setting("random_delay_max_s", 0)
    persona = _make_persona()
    account = _make_account("auto")
    company = f"Auto Labs {_uid()}"
    hi_lid, hi_cid = _make_lead_contact(company, f"maya-{_uid()}@autolabs.example", score=95.0)
    camp = C.create_campaign({"name": f"Auto {_uid()}", "mode": "job", "goal": "Intro chat", "persona_id": persona["id"], "account_id": account["id"],
                              "auto_send": True, "auto_send_threshold": 85})
    C.update_campaign(camp["id"], {"status": "active"})
    C.add_leads_to_campaign(camp["id"], lead_ids=[hi_lid], limit=5)

    monkeypatch.setattr(C.ROUTER, "generate", lambda task, messages, **kw: {"text": json.dumps({"variants": _clean_variants(company)}), "provider": "groq", "model": "w"})
    drafts = C.generate_variants(camp["id"], hi_cid)
    by_id = {d["id"]: C.get_draft(d["id"]) for d in drafts}
    approved = [d for d in by_id.values() if d["status"] == "approved"]
    assert len(approved) == 1 and approved[0]["variant"] == "A", [(d["variant"], d["status"], d.get("error")) for d in by_id.values()]
    assert sum(1 for d in by_id.values() if d["status"] == "rejected") == 2
    # approval is scheduled in the future, never sent synchronously
    assert approved[0]["scheduled_at"] is not None

    # Below the score threshold: stays pending even with auto_send on.
    lo_lid, lo_cid = _make_lead_contact(f"Low Labs {_uid()}", f"sam-{_uid()}@lowlabs.example", score=60.0)
    C.add_leads_to_campaign(camp["id"], lead_ids=[lo_lid], limit=5)
    drafts_lo = C.generate_variants(camp["id"], lo_cid)
    assert all(d["status"] == "pending" for d in drafts_lo), [(d["variant"], d["status"], d.get("error"), d.get("fact_check"), d.get("spam_check")) for d in drafts_lo]

    # Negotiation / pricing wording can never be auto-approved.
    neg = C._insert_draft({"campaign_id": camp["id"], "lead_id": hi_lid, "contact_id": hi_cid, "account_id": account["id"], "kind": "initial", "step": 0,
                           "variant": "A", "ab_group": "A", "subject": "Commercial proposal", "body": "My pricing is flexible and happy to discuss options with your team.", "status": "pending",
                           "fact_check": {"passed": True, "issues": []}, "spam_check": {"risk": "low", "passed": True}})
    with pytest.raises(ValueError, match="negotiation"):
        C.approve_draft(neg, send_now=False, actor="auto")
    assert C.get_draft(neg)["status"] == "pending"

    # Auto-replies are never allowed for blocked categories such as offers/legal.
    for bad_cat in ("offer", "invoice_legal", "not_interested"):
        tid = f"thr_{_uid()}"
        now = "2026-12-18T00:00:00+00:00"
        with db() as conn:
            conn.execute("INSERT INTO threads(id, account_id, subject, company, lead_id, contact_id, last_message_at, unread, status, category, importance, summary, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (tid, account["id"], "Re: Your note", company, hi_lid, hi_cid, now, 1, "open", bad_cat, 80, "x", now))
        rd = C._insert_draft({"campaign_id": None, "lead_id": hi_lid, "contact_id": hi_cid, "thread_id": tid, "account_id": account["id"], "kind": "reply", "step": 0,
                              "variant": "A", "ab_group": "R", "subject": "Re: Your note", "body": "Thanks for the note, happy to chat.", "status": "pending",
                              "fact_check": {"passed": True, "issues": []}, "spam_check": {"risk": "low", "passed": True}})
        with pytest.raises(ValueError, match="Auto-reply is not allowed"):
            C.approve_draft(rd, send_now=False, actor="auto")

    # auto_reply_categories switched ON still never auto-approves a blocked category like offer; allowed ones (meeting_request) pass the category gate.
    from coldpilot.db import set_setting as _ss
    _ss("auto_reply_categories", ["offer", "meeting_request"])
    with pytest.raises(ValueError, match="Auto-reply is not allowed"):
        C.approve_draft(rd, send_now=False, actor="auto")


def _iso(delta_days: float = 0) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=delta_days)).isoformat(timespec="seconds")


@pytest.mark.usefixtures("unlocked")
def test_sequence_advances_on_send_and_stops_on_reply(monkeypatch):
    from coldpilot import campaigns as C
    from coldpilot.accounts import account_public
    from coldpilot.db import db, one, set_setting

    set_setting("dry_run", False)
    persona = _make_persona()
    account = _make_account("seq")
    company = f"Sequence Labs {_uid()}"
    contact_email = f"maya-{_uid()}@seqlabs.example"
    lid, cid = _make_lead_contact(company, contact_email, score=88.0)
    camp = C.create_campaign({"name": f"Sequence {_uid()}", "mode": "job", "goal": "Intro chat", "persona_id": persona["id"], "account_id": account["id"], "auto_send": False})
    assert camp["sequence_days"] == [0, 3, 7]
    C.update_campaign(camp["id"], {"status": "active"})
    C.add_leads_to_campaign(camp["id"], lead_ids=[lid], limit=5)

    def fake_generate(task, messages, **kw):
        if "reply_draft" == task:
            return {"text": json.dumps({"subject": "Re: Your note", "body": "Hi Maya,\n\nThanks for getting back to me. I'm free Thursday afternoon if that works.\n\nAlex"}),
                    "provider": "groq", "model": "w"}
        body = ("Hi Maya,\n\nI'm a CS senior at State University following up on my note about evaluation tooling for your team.\n\nAlex")
        return {"text": json.dumps({"variants": [{"subject": "Quick follow-up", "angle": "followup", "body": body},
                                                 {"subject": "x", "angle": "x", "body": body}, {"subject": "y", "angle": "y", "body": body}]}),
                "provider": "groq", "model": "w"}

    monkeypatch.setattr(C.ROUTER, "generate", fake_generate)

    def send_next(kind: str, step: int, smtp: FakeSMTP, now: dt.datetime | None = None):
        gen = C.generate_for_campaign(camp["id"], limit=3)
        new = [C.get_draft(x) for x in gen["created"]]
        new = [d for d in new if d["kind"] == kind and d["step"] == step]
        assert new, (kind, step, gen)
        d = new[0]
        assert d["status"] == "pending"
        C.approve_draft(d["id"], send_now=False, now=now)
        res = C.send_draft(d["id"], enforce_window=False, dry_run=False, smtp_client=smtp, now=now)
        assert res["status"] == "sent", res
        return res

    smtp = FakeSMTP()
    t0 = dt.datetime.now(dt.timezone.utc)
    r0 = send_next("initial", 0, smtp, now=t0)
    assert len(smtp.sent) == 1
    raw = smtp.sent[0][2]
    assert smtp.sent[0][1] == [contact_email]
    from coldpilot.mail.mime import parse_raw_email
    parsed = parse_raw_email(raw)
    assert "unsubscribe" in parsed["body_text"].lower(), "compliance footer must be appended at send time"
    assert "acme-mail.example" in parsed["body_text"].lower() or "alex" in parsed["body_text"].lower()
    assert parsed["headers"].get("List-Unsubscribe") is None
    assert not any(k.lower() == "bcc" for k in parsed["headers"])
    with db() as conn:
        cl = one(conn, "SELECT * FROM campaign_leads WHERE campaign_id=? AND contact_id=?", (camp["id"], cid))
    assert cl["current_step"] == 1 and cl["status"] == "active" and cl["next_send_at"] is not None
    due = dt.datetime.fromisoformat(cl["next_send_at"])
    assert abs((due - (t0 + dt.timedelta(days=3))).total_seconds()) < 120, (due, t0)
    initial_draft = C.get_draft(r0["draft_id"])
    assert initial_draft["status"] == "sent" and initial_draft["thread_id"]
    assert one_lead_stage(lid) == "contacted"

    # Not due yet: no follow-up is generated.
    gen_not_due = C.generate_for_campaign(camp["id"], limit=3)
    assert [C.get_draft(x)["kind"] for x in gen_not_due["created"]] == []

    # Day 3: make it due, generate and send the follow-up (Re: thread subject).
    with db() as conn:
        conn.execute("UPDATE campaign_leads SET next_send_at=? WHERE id=?", ((t0 - dt.timedelta(seconds=5)).isoformat(timespec="seconds"), cl["id"]))
    t1 = t0 + dt.timedelta(days=3)
    r1 = send_next("followup", 1, smtp, now=t1)
    d1 = C.get_draft(r1["draft_id"])
    assert d1["subject"].lower().startswith("re:")
    # Follow-up replies in the same thread with proper threading headers.
    parsed1 = parse_raw_email(smtp.sent[-1][2])
    assert parsed1["in_reply_to"] == parsed["message_id"]
    assert parsed["message_id"] in parsed1["references"]
    with db() as conn:
        cl = one(conn, "SELECT * FROM campaign_leads WHERE campaign_id=? AND contact_id=?", (camp["id"], cid))
        msgs = conn.execute("SELECT COUNT(*) AS n FROM messages WHERE thread_id=? AND direction='out'", (initial_draft["thread_id"],)).fetchone()["n"]
    assert cl["current_step"] == 2 and msgs == 2
    due2 = dt.datetime.fromisoformat(cl["next_send_at"])
    assert abs((due2 - (t1 + dt.timedelta(days=4))).total_seconds()) < 120, (due2, t1)

    # Day 7: last step completes the sequence.
    with db() as conn:
        conn.execute("UPDATE campaign_leads SET next_send_at=? WHERE id=?", ((t0 - dt.timedelta(seconds=5)).isoformat(timespec="seconds"), cl["id"]))
    send_next("followup", 2, smtp, now=t1 + dt.timedelta(days=4))
    with db() as conn:
        cl = one(conn, "SELECT * FROM campaign_leads WHERE campaign_id=? AND contact_id=?", (camp["id"], cid))
    assert cl["current_step"] == 3 and cl["status"] == "completed" and cl["next_send_at"] is None
    assert len(smtp.sent) == 3

    # ---- second lead: a reply on day 0 stops the sequence and is recorded for A/B stats
    company2 = f"Reply Labs {_uid()}"
    email2 = f"lee-{_uid()}@replylabs.example"
    lid2, cid2 = _make_lead_contact(company2, email2, score=80.0)
    C.add_leads_to_campaign(camp["id"], lead_ids=[lid2], limit=5)
    gen = C.generate_for_campaign(camp["id"], limit=1)
    assert gen["created"]
    new_drafts = [C.get_draft(x) for x in gen["created"]]
    assert new_drafts[0]["contact_id"] == cid2
    C.approve_draft(new_drafts[0]["id"], send_now=False)
    sent2 = C.send_draft(new_drafts[0]["id"], enforce_window=False, dry_run=False, smtp_client=smtp, now=t1 + dt.timedelta(days=4))
    assert sent2["status"] == "sent"
    out_parsed = parse_raw_email(smtp.sent[-1][2])
    # The reply arrives in the inbox (In-Reply-To the sent Message-ID).
    from coldpilot.mail.mime import build_message
    from coldpilot.mail.watcher import process_incoming
    reply_raw = build_message(from_name="Lee", from_email=email2, to_email=account["email"], subject="Re: " + out_parsed["subject"],
                              body_text="Hi Alex, thanks for reaching out. Yes, I'm interested - are you free for a call on Thursday?",
                              message_id=f"<reply-{_uid()}@replylabs.example>", in_reply_to=out_parsed["message_id"], references=[out_parsed["message_id"]])
    res = process_incoming(reply_raw, account, use_llm=False)
    assert res["duplicate"] is False and res["classification"]["category"] in ("interested", "meeting_request")
    assert camp["id"] in res["affected_campaigns"]
    with db() as conn:
        cl2 = one(conn, "SELECT * FROM campaign_leads WHERE campaign_id=? AND contact_id=?", (camp["id"], cid2))
    assert cl2["status"] == "replied"
    # Even if its next_send_at were due, no follow-up is generated for a replied lead.
    with db() as conn:
        conn.execute("UPDATE campaign_leads SET next_send_at=? WHERE id=?", ((t0 - dt.timedelta(days=1)).isoformat(timespec="seconds"), cl2["id"]))
    gen2 = C.generate_for_campaign(camp["id"], limit=3)
    assert [C.get_draft(x)["contact_id"] for x in gen2["created"] if C.get_draft(x)["contact_id"] == cid2] == []
    # A/B stats: one sent draft for the replied lead, with a positive reply event; no open tracking anywhere.
    stats = C.campaign_stats(camp["id"])
    assert stats["sent"] == 4
    assert stats["replies"] >= 1 and stats["positive_replies"] >= 1
    assert stats["groups"]["A"]["sent"] >= 1 and 0.0 <= stats["groups"]["A"]["positive_rate"] <= 1.0


def one_lead_stage(lead_id: str) -> str:
    from coldpilot.db import db, one
    with db() as conn:
        return one(conn, "SELECT stage FROM leads WHERE id=?", (lead_id,))["stage"]


@pytest.mark.usefixtures("unlocked")
def test_reply_draft_generation_with_instruction_and_template_fallback(monkeypatch):
    from coldpilot import campaigns as C
    from coldpilot.db import db, one

    # A fresh inbound thread that needs an answer.
    tid = f"thr_{_uid()}"
    company = f"Thread Co {_uid()}"
    email_addr = f"maya-{_uid()}@threadco.example"
    lid, cid = _make_lead_contact(company, email_addr)
    now = _iso()
    with db() as conn:
        conn.execute("INSERT INTO threads(id, account_id, subject, company, lead_id, contact_id, last_message_at, unread, status, category, importance, summary, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (tid, None, "Re: Founding engineer role", company, lid, cid, now, 1, "open", "meeting_request", 86, "Maya asked for a call Thursday.", now))
        conn.execute("INSERT INTO messages(id, thread_id, direction, message_id, from_addr, to_addrs, subject, body_text, snippet, date, is_read, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (f"msg_{_uid()}", tid, "in", f"<in-{_uid()}@threadco.example>", f"Maya Rao <{email_addr}>", "[]", "Re: Founding engineer role",
                      "Hi Alex, could we set up a call on Thursday? Also, what's your pricing?", "Hi Alex, could we set up a call on Thursday?", now, 1, now))

    # Cloud writing available: returns a structured reply; the user's instruction is included as trusted guidance.
    seen = {}

    def fake_generate(task, messages, **kw):
        seen["task"] = task
        seen["messages"] = messages
        return {"text": json.dumps({"subject": "Re: Founding engineer role", "body": "Hi Maya,\n\nThanks for getting back to me. I'm free Thursday afternoon - would 2pm work?\n\nAlex"}),
                "provider": "gemini", "model": "w"}

    monkeypatch.setattr(C.ROUTER, "generate", fake_generate)
    d = C.generate_reply_draft(tid, auto=False, instruction="I'm free Thursday afternoon, 2pm")
    assert d["kind"] == "reply" and d["status"] == "pending" and d["subject"] == "Re: Founding engineer role"
    assert "Thursday afternoon" in d["body"] and d["thread_id"] == tid
    assert seen["task"] == "reply_draft" and any("I'm free Thursday afternoon, 2pm" in str(m.get("content")) for m in seen["messages"])

    # Older pending reply drafts for the thread are superseded once a new one is queued.
    def fake_generate2(task, messages, **kw):
        return {"text": json.dumps({"subject": "Re: Founding engineer role", "body": "Hi Maya,\n\nThursday works. I'm free after 2pm.\n\nAlex"}), "provider": "groq", "model": "w"}

    monkeypatch.setattr(C.ROUTER, "generate", fake_generate2)
    d2 = C.generate_reply_draft(tid, auto=False, instruction="Free Thursday after 2pm")
    assert d2["status"] == "pending"
    assert C.get_draft(d["id"])["status"] == "rejected" and "Superseded" in C.get_draft(d["id"])["error"]

    # Cloud unavailable: deterministic template fallback still queues an editable reply; no hallucinated claims.
    def cloud_down(*a, **k):
        raise RuntimeError("all providers exhausted")

    monkeypatch.setattr(C.ROUTER, "generate", cloud_down)
    d3 = C.generate_reply_draft(tid, auto=False, instruction="I'm free Thursday afternoon, 2pm")
    assert d3["provider"] == "template-fallback" and d3["status"] == "pending"
    assert "Thursday afternoon, 2pm" in d3["body"]

    # Optional auto-reply: only switched-on categories with sufficient confidence and non-blocked wording get auto-approved.
    from coldpilot.db import set_setting
    set_setting("auto_reply_categories", ["meeting_request"])
    set_setting("random_delay_min_s", 0)
    set_setting("random_delay_max_s", 0)
    with db() as conn:
        mid = one(conn, "SELECT id FROM messages WHERE thread_id=? LIMIT 1", (tid,))["id"]
        conn.execute("INSERT INTO classifications(id, message_id, thread_id, category, importance, summary, confidence, source, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (f"cls_{_uid()}", mid, tid, "meeting_request", 86, "Maya asked for a call Thursday.", 0.9, "heuristic", now))
    monkeypatch.setattr(C.ROUTER, "generate", fake_generate2)
    mixed = C.generate_reply_draft(tid, auto=True, instruction="Free Thursday after 2pm")
    assert mixed["status"] == "pending", "The meeting request also asks for pricing"
    with db() as conn:
        conn.execute("UPDATE messages SET body_text='Can we meet on Thursday?' WHERE id=?", (mid,))
        conn.execute("UPDATE classifications SET confidence=0.55 WHERE message_id=?", (mid,))
    uncertain = C.generate_reply_draft(tid, auto=True, instruction="Free Thursday after 2pm")
    assert uncertain["status"] == "pending"
    with db() as conn:
        conn.execute("UPDATE classifications SET confidence=0.9 WHERE message_id=?", (mid,))
    d4 = C.generate_reply_draft(tid, auto=True, instruction="Free Thursday after 2pm")
    assert d4["status"] == "approved" and d4["approved_by"] == "auto", d4.get("error")
    assert not d4["include_files"] and d4["reply_source_id"] == mid
    set_setting("auto_reply_categories", [])
    assert C.send_draft(d4["id"], dry_run=True)["status"] == "blocked"
    assert C.get_draft(d4["id"])["status"] == "pending"
    set_setting("auto_reply_categories", ["meeting_request"])
    C.approve_draft(d4["id"], actor="auto")
    with db() as conn:
        conn.execute("INSERT INTO messages(id, thread_id, direction, body_text, date) VALUES (?,?,?,?,?)",
                     (f"msg_{_uid()}", tid, "in", "Please wait", now))
    assert "latest" in C.send_draft(d4["id"], dry_run=True)["reason"]
    set_setting("auto_reply_categories", [])
    d5 = C.generate_reply_draft(tid, auto=True, instruction="Free Thursday after 2pm")
    assert d5["status"] == "pending", "with auto-reply categories empty, nothing is auto-approved"


def test_auto_reply_categories_are_explicit():
    from coldpilot.api_core import _validate_setting
    for value in (["offer"], ["question", "invoice_legal"], "interested", True, [1], ["other"]):
        with pytest.raises(ValueError):
            _validate_setting("auto_reply_categories", value)
    assert _validate_setting("auto_reply_categories", ["question", "question"]) == ["question"]


@pytest.mark.usefixtures("unlocked")
def test_standalone_reply_scheduler_and_recipient_change(monkeypatch):
    from coldpilot import campaigns as C
    from coldpilot.db import db, set_setting

    set_setting("kill_switch", False)
    set_setting("dry_run", True)
    lid, cid = _make_lead_contact("Meeting", f"maya-{_uid()}@meeting.example")
    did = C._insert_draft({"kind": "reply", "contact_id": cid, "lead_id": lid, "subject": "Re: Meeting",
                           "body": "Thanks for your note. Thursday works for me."})
    C.approve_draft(did)
    with db() as conn:
        conn.execute("UPDATE contacts SET email=? WHERE id=?", (f"changed-{_uid()}@meeting.example", cid))
    real_send = C.send_draft
    dispatched = []

    def check_reply(draft_id, **kwargs):
        if draft_id == did:
            dispatched.append(draft_id)
            assert kwargs["enforce_window"]
            return real_send(draft_id, dry_run=True, **kwargs)
        return {"status": "blocked"}

    monkeypatch.setattr(C, "send_draft", check_reply)
    C.process_campaigns_once(generate=False, limit=100)
    assert dispatched == [did]
    updated = C.get_draft(did)
    assert updated["status"] == "pending" and "recipient" in updated["error"]


@pytest.mark.usefixtures("unlocked")
def test_bounce_rate_over_5_percent_or_complaint_auto_pauses_campaign(monkeypatch):
    from coldpilot import campaigns as C
    from coldpilot.db import db, one, set_setting
    from coldpilot.mail.mime import build_message
    from coldpilot.mail.watcher import handle_complaint, process_incoming

    set_setting("dry_run", False)
    set_setting("bounce_pause_threshold", 0.05)
    persona = _make_persona()
    account = _make_account("bounce")
    camp = C.create_campaign({"name": f"Bounce {_uid()}", "mode": "job", "goal": "Intro chat", "persona_id": persona["id"], "account_id": account["id"], "auto_send": False})
    C.update_campaign(camp["id"], {"status": "active"})
    emails = []
    for i in range(3):
        addr = f"person{i}-{_uid()}@bouncelabs.example"
        emails.append(addr)
        lid, cid = _make_lead_contact(f"Bounce Co {i} {_uid()}", addr, score=80.0)
        C.add_leads_to_campaign(camp["id"], lead_ids=[lid], limit=5)

    def fake_generate(task, messages, **kw):
        body = "Hi,\n\nI'm a CS senior at State University and would love to share my evaluation toolkit for retrieval pipelines.\n\nAlex"
        return {"text": json.dumps({"variants": [{"subject": "Evaluation toolkit", "angle": "a", "body": body}] * 3}), "provider": "groq", "model": "w"}

    monkeypatch.setattr(C.ROUTER, "generate", fake_generate)
    smtp = FakeSMTP()
    for addr in emails:
        with db() as conn:
            cl = one(conn, "SELECT * FROM campaign_leads WHERE campaign_id=? AND contact_id=(SELECT id FROM contacts WHERE email=?)", (camp["id"], addr))
        ds = C.generate_variants(camp["id"], cl["contact_id"])
        C.approve_draft(ds[0]["id"], send_now=False)
        res = C.send_draft(ds[0]["id"], enforce_window=False, dry_run=False, smtp_client=smtp)
        assert res["status"] == "sent", res

    # One hard bounce out of 3 sends = 33% > 5%: campaign auto-pauses and raises an important alert.
    dsn = (b"From: Mail Delivery Subsystem <MAILER-DAEMON@mx.bouncelabs.example>\r\n"
           b"To: " + account["email"].encode() + b"\r\nSubject: Delivery Status Notification (Failure)\r\n"
           b"Message-ID: <dsn-" + _uid().encode() + b"@mx.bouncelabs.example>\r\nMIME-Version: 1.0\r\n"
           b"Content-Type: multipart/report; report-type=delivery-status; boundary=\"b\"\r\n\r\n"
           b"--b\r\nContent-Type: text/plain\r\n\r\n550 5.1.1 The email account does not exist.\r\n"
           b"--b\r\nContent-Type: message/delivery-status\r\n\r\nFinal-Recipient: rfc822; " + emails[0].encode() + b"\r\nAction: failed\r\nStatus: 5.1.1\r\n--b--\r\n")
    res = process_incoming(dsn, account, use_llm=False)
    assert res["classification"]["category"] == "bounce" and camp["id"] in res["affected_campaigns"]
    assert C.get_campaign(camp["id"])["status"] == "paused"
    with db() as conn:
        cl = one(conn, "SELECT * FROM campaign_leads WHERE campaign_id=? AND contact_id=(SELECT id FROM contacts WHERE email=?)", (camp["id"], emails[0]))
        sup = one(conn, "SELECT * FROM suppression WHERE email=?", (emails[0],))
        alert = one(conn, "SELECT * FROM alerts WHERE kind='campaign_paused' AND title LIKE ? ORDER BY created_at DESC LIMIT 1", (f"%Bounce {camp['name'].split()[-1]}%",))
    assert cl["status"] == "bounced" and sup is not None and alert is not None

    # A spam complaint pauses a second active campaign outright.
    camp2 = C.create_campaign({"name": f"Complaint {_uid()}", "mode": "b2b", "goal": "Intro", "persona_id": persona["id"], "account_id": account["id"]})
    C.update_campaign(camp2["id"], {"status": "active"})
    handle_complaint({"from": {"email": "abuse@isp.example"}, "to": [], "body_text": "This is a complaint about your message.\r\nOriginal-Recipient: rfc822; victim@complaint.example",
                      "bounce": {"failed_recipients": ["victim@complaint.example"]}}, account, f"<fb-{_uid()}@isp.example>")
    assert C.get_campaign(camp2["id"])["status"] == "paused"
    with db() as conn:
        assert one(conn, "SELECT * FROM suppression WHERE email=?", ("victim@complaint.example",)) is not None
    # Paused campaigns are not processed at all.
    assert C.get_campaign(camp["id"])["status"] == "paused"

