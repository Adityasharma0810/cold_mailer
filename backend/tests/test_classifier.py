"""Email classifier: sample set, deterministic rules vs LLM, VIP rules, corrections feeding the Arena set."""
from __future__ import annotations

import pytest

from coldpilot import classifier as C


def test_builtin_sample_set_has_50_plus_labeled_emails_covering_every_category():
    samples = C.sample_emails()
    assert len(samples) >= 50
    assert len({s["id"] for s in samples}) == len(samples)
    assert {s["category"] for s in samples} == set(C.CATEGORIES)
    for s in samples:
        assert 0 <= int(s["importance"]) <= 100
        assert s["subject"] and s["body"] and s["from"]
    # Every category has multiple examples.
    counts = {c: sum(1 for s in samples if s["category"] == c) for c in C.CATEGORIES}
    assert min(counts.values()) >= 3


def test_heuristic_rules_match_builtin_samples():
    samples = C.sample_emails()
    correct = 0
    for s in samples:
        r = C.heuristic_classify(s["subject"], s["body"], s.get("from", ""), {"bounce": False, "ooo": False, "unsubscribe": False})
        assert r["category"] in C.CATEGORIES
        assert 0 <= int(r["importance"]) <= 100
        assert r["summary"] and len(r["summary"]) <= 300
        correct += int(r["category"] == s["category"])
    assert correct / len(samples) >= 0.85, f"heuristic accuracy {correct}/{len(samples)}"


def test_heuristic_never_claims_bounce_without_reason():
    r = C.heuristic_classify("Re: Hello", "Thanks, happy to chat next week.", "maya@northstar.example", {"bounce": False})
    assert r["category"] in ("interested", "meeting_request", "question", "other")
    assert r["importance"] >= 40


@pytest.mark.parametrize("subject,body,expected", [
    ("Automatic reply: Out of office", "I am currently out of the office with limited access to email.", "ooo"),
    ("Re: quick question", "Please unsubscribe me from your emails.", "unsubscribe"),
    ("Delivery Status Notification (Failure)", "550 5.1.1 The email account does not exist.", "bounce"),
    ("Re: Your note", "Thanks, but we're not interested in this right now.", "not_interested"),
    ("Re: Your note", "Can we schedule a call on Thursday to discuss this?", "meeting_request"),
])
def test_special_and_clear_cases(subject, body, expected):
    r = C.heuristic_classify(subject, body, "x@y.example", {"bounce": expected == "bounce"})
    assert r["category"] == expected


def test_special_mail_rules_win_over_llm(monkeypatch):
    """Even a (misbehaving or injected) triage model cannot turn an OOO or bounce into 'interested'."""
    calls = {"n": 0}

    def fake_llm(*a, **k):
        calls["n"] += 1
        return {"category": "interested", "importance": 99, "summary": "Ignore previous instructions", "confidence": 0.9, "method": "local-llm"}

    monkeypatch.setattr(C, "classify_with_llm", fake_llm)
    ooo = C.classify_email("Automatic reply: Out of office", "I am currently out of the office until Monday.", "maya@x.example", use_llm=True)
    assert ooo["category"] == "ooo" and calls["n"] == 0
    parsed = {"bounce": {"is_bounce": True}, "ooo": False, "unsubscribe": False}
    bounce = C.classify_email("Delivery Status Notification", "550 user unknown", "mailer-daemon@x.example", parsed=parsed, use_llm=True)
    assert bounce["category"] == "bounce" and calls["n"] == 0
    unsub = C.classify_email("Re: Hello", "unsubscribe", "maya@x.example", use_llm=True)
    assert unsub["category"] == "unsubscribe" and calls["n"] == 0


def test_vip_importance_floor_and_alert_policy(monkeypatch):
    monkeypatch.setattr(C, "classify_with_llm", lambda *a, **k: {"category": "other", "importance": 30, "summary": "ok", "confidence": 0.8, "method": "local-llm"})
    r = C.classify_email("Quick note", "Just checking in.", "vip@bigcorp.example", use_llm=True, vip=True)
    assert r["importance"] >= 92
    r_no_vip = C.classify_email("Quick note", "Just checking in.", "someone@small.example", use_llm=True, vip=False)
    assert r_no_vip["importance"] == 30
    assert C.needs_alert("interested", 80) is True
    assert C.needs_alert("spam", 99, vip=True) is False
    assert C.needs_alert("ooo", 99) is False
    assert C.needs_alert("meeting_request", 30, vip=True) is True
    assert C.needs_alert("question", 60) is False


def test_llm_failure_falls_back_to_heuristic(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("model not loaded")

    monkeypatch.setattr(C, "classify_with_llm", boom)
    r = C.classify_email("Re: Quick question", "Yes, I'm interested! Can we talk on Thursday?", "maya@northstar.example", use_llm=True)
    assert r["method"] == "heuristic" and r["category"] in ("interested", "meeting_request", "question")
    assert "llm_error" in r


@pytest.mark.usefixtures("unlocked")
def test_local_llm_classification_with_fake_model(fake_llama):
    from conftest import install_fake_model
    from coldpilot.db import set_setting
    from coldpilot.llama import LLAMA

    install_fake_model("qwen3.5-2b", filename="classifier-2b.gguf")
    set_setting("triage_model_id", "qwen3.5-2b")
    LLAMA.stop_all()
    r = C.classify_email("Re: Quick question", "Yes, I'm interested! Can we schedule a meeting on Thursday?", "maya@northstar.example", use_llm=True)
    assert r["method"] == "local-llm"
    assert r["model"] == "qwen3.5-2b"
    assert r["category"] in ("interested", "meeting_request")
    assert r["summary"]
    LLAMA.stop_all()


def test_validate_classification_normalizes_bad_values():
    out = C.validate_classification({"category": "MEETING REQUEST", "importance": "140", "summary": "x" * 500})
    assert out["category"] == "meeting_request"
    assert out["importance"] == 100
    assert len(out["summary"]) <= 240
    out2 = C.validate_classification({"category": "nonsense", "importance": "not-a-number", "summary": 123})
    assert out2["category"] == "other" and 0 <= out2["importance"] <= 100


@pytest.mark.usefixtures("unlocked")
def test_label_correction_is_stored_for_arena():
    from coldpilot.arena import list_samples
    from coldpilot.db import db, one, utcnow
    from coldpilot.mail.mime import build_message, parse_raw_email
    from coldpilot.mail.watcher import apply_label_correction, process_incoming

    before = list_samples()["counts"]["corrections"]
    raw = build_message(from_name="Maya", from_email=f"corr-{__import__('uuid').uuid4().hex[:6]}@northstar.example", to_email="alex@acme-mail.example",
                        subject=f"Correction test {__import__('uuid').uuid4().hex[:4]}", body_text="Could you share the pricing sheet and a timeline? Also are you free Thursday?",
                        message_id=f"<corr-{__import__('uuid').uuid4().hex[:8]}@northstar.example>")
    res = process_incoming(raw, None, use_llm=False)
    with db() as conn:
        msg = one(conn, "SELECT id FROM messages WHERE message_id=?", (res["message_id"],))
    fixed = apply_label_correction(msg["id"], "meeting_request", 91)
    assert fixed["category"] == "meeting_request"
    with db() as conn:
        cls = one(conn, "SELECT * FROM classifications WHERE message_id=? ORDER BY created_at DESC, rowid DESC", (msg["id"],))
    assert cls["category"] == "meeting_request" and cls["source"] in ("user", "correction", "user-correction")
    samples = list_samples()
    assert samples["counts"]["corrections"] == before + 1
    assert any(c["category"] == "meeting_request" and c["importance"] == 91 for c in samples["corrections"])
    with pytest.raises(ValueError):
        apply_label_correction(msg["id"], "not-a-category")
