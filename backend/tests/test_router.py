"""Cloud LLM router: quota tracker, key rotation, provider failover and local fallback."""
from __future__ import annotations

import json
import time

import httpx
import pytest

from coldpilot.db import db, get_all_settings, set_setting, utcnow
from coldpilot.llm_router import AllProvidersExhausted, LLMRouter, QuotaTracker
from coldpilot.util import utcnow as now_iso
from coldpilot.vault import VAULT


# --------------------------------------------------------------------------- QuotaTracker
def test_quota_tracker_rpm_rpd_and_day_rollover(tmp_path):
    t = QuotaTracker(state_path=str(tmp_path / "q.json"))
    t.set_limits("groq", rpm=2, rpd=3, tpm=100000, tpd=1000000)
    base = 1_700_000_000.0
    assert t.can_use("groq", "k1", 100, now=base)[0] is True
    assert t.reserve("groq", "k1", 100, now=base) is True
    assert t.reserve("groq", "k1", 100, now=base + 1) is True
    ok, why = t.can_use("groq", "k1", 100, now=base + 2)
    assert ok is False and "per minute" in why
    # After the minute window slides, one more request fits under the daily cap.
    assert t.reserve("groq", "k1", 100, now=base + 61) is True
    ok, why = t.can_use("groq", "k1", 100, now=base + 62)
    assert ok is False and "per day" in why
    # Next UTC day resets the daily counters.
    nxt = base + 86400 + 120
    assert t.reserve("groq", "k1", 100, now=nxt) is True


def test_quota_tracker_tpm_and_reconcile(tmp_path):
    t = QuotaTracker(state_path=str(tmp_path / "q.json"))
    t.set_limits("gemini", rpm=100, rpd=100, tpm=1000, tpd=5000)
    base = 1_700_000_100.0
    assert t.reserve("gemini", "k1", 600, now=base) is True
    ok, why = t.can_use("gemini", "k1", 500, now=base + 1)
    assert ok is False and "minute" in why
    # Reserve reported 600 but the provider says only 100 were actually used.
    t.reconcile("gemini", "k1", 600, 100, now=base + 2)
    assert t.can_use("gemini", "k1", 500, now=base + 3)[0] is True
    snap = t.snapshot("gemini", ["k1"], now=base + 4)
    key = next(k for k in snap["keys"] if k["key_id"] == "k1")
    assert key["tpm"]["used"] == 100
    assert key["tpd"]["used"] == 100
    assert key["rpd"]["used"] == 1


def test_quota_tracker_learns_limits_and_remaining_from_headers(tmp_path):
    t = QuotaTracker(state_path=str(tmp_path / "q.json"))
    base = 1_700_000_200.0
    learned = t.learn_from_headers("groq", "k1", {
        "x-ratelimit-limit-requests": "25", "x-ratelimit-limit-tokens": "12000",
        "x-ratelimit-remaining-requests": "24", "x-ratelimit-remaining-tokens": "11900",
        "x-ratelimit-reset-requests": "10s", "x-ratelimit-reset-tokens": "1m30s",
    }, now=base)
    assert learned["rpm"] == 25 and learned["tpm"] == 12000
    lim = t.limits("groq")
    assert lim["rpm"] == 25 and lim["tpm"] == 12000
    snap = t.snapshot("groq", ["k1"], now=base + 5)
    assert snap["keys"][0]["remaining_headers"]["tokens"] == 11900
    # Provider reports zero requests remaining with an active reset window -> key is blocked.
    t.learn_from_headers("groq", "k1", {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "30s", "x-ratelimit-remaining-tokens": "5000"}, now=base + 10)
    ok, why = t.can_use("groq", "k1", 10, now=base + 11)
    assert ok is False and "zero requests remaining" in why
    # Once the reset window has passed the key is usable again.
    assert t.can_use("groq", "k1", 10, now=base + 45)[0] is True


def test_quota_tracker_learns_from_429_body_and_headers(tmp_path):
    t = QuotaTracker(state_path=str(tmp_path / "q.json"))
    base = 1_700_000_300.0
    body = ("Rate limit reached for model `llama-3.3-70b-versatile` in organization `org_x` on requests per day (RPD): "
            "Limit 1000, Used 1000, Requested 1. Please try again in 4h32m.")
    res = t.learn_from_429("groq", "k1", body, headers={"retry-after": "12"}, now=base)
    assert res["limits"]["rpd"] == 1000
    assert t.limits("groq")["rpd"] == 1000
    # A daily (RPD) block cools the key down until the next UTC reset, not just retry-after.
    assert res["cooldown_s"] > 60
    ok, why = t.can_use("groq", "k1", 10, now=base + 5)
    assert ok is False and "cooling down" in why
    # A per-minute (TPM) 429 honours retry-after.
    base2 = base + 86400 + 10
    body2 = "Rate limit reached for model `x` on tokens per minute (TPM): Limit 25000, Used 25000, Requested 10."
    res2 = t.learn_from_429("groq", "k2", body2, headers={"retry-after": "7"}, now=base2)
    assert res2["limits"]["tpm"] == 25000 and res2["cooldown_s"] == 7.0
    ok, why = t.can_use("groq", "k2", 10, now=base2 + 3)
    assert ok is False and "cooling down" in why
    assert t.can_use("groq", "k2", 10, now=base2 + 8)[0] is True

    # Gemini style 429 with a retryDelay and a per-minute limit.
    g = json.dumps({"error": {"code": 429, "message": (
        "Quota exceeded for quota metric 'Generate Content API requests per minute' and limit "
        "'GenerateContentRequestsPerMinutePerProjectPerModel-FreeTier' of service 'generativelanguage.googleapis.com'."),
        "status": "RESOURCE_EXHAUSTED", "details": [{"violations": [{"quotaId": "GenerateContentRequestsPerMinutePerProjectPerModel-FreeTier",
                                                                      "quotaValue": "15"}]}, {"retryDelay": "23s"}]}})
    res3 = t.learn_from_429("gemini", "k1", g, headers={}, now=base)
    assert res3["cooldown_s"] == 23.0
    assert t.limits("gemini")["rpm"] == 15
    ok, why = t.can_use("gemini", "k1", 10, now=base + 10)
    assert ok is False and "cooling down" in why


# --------------------------------------------------------------------------- Router failover
def _mk_router(tmp_path, handler) -> LLMRouter:
    r = LLMRouter(tracker=QuotaTracker(state_path=str(tmp_path / "quota.json")))
    r.base_backoff = 0.0
    r.set_client(httpx.Client(transport=httpx.MockTransport(handler)))
    return r


def _seed_cloud(groq_count: int = 1, gemini_count: int = 1) -> None:
    VAULT.set("groq_keys", [f"gsk_test_groq_key_{i}" for i in range(groq_count)])
    VAULT.set("gemini_keys", [f"AIza_test_gemini_key_{i}" for i in range(gemini_count)])
    set_setting("cloud_writing_enabled", True)
    set_setting("local_only", False)
    with db() as conn:
        conn.execute("DELETE FROM cloud_models")
        if groq_count:
            conn.execute("INSERT INTO cloud_models(provider, model_id, rank, data, refreshed_at) VALUES (?,?,?,?,?)",
                         ("groq", "llama-test-70b", 0, json.dumps({"free_tier": True}), utcnow()))
        if gemini_count:
            conn.execute("INSERT INTO cloud_models(provider, model_id, rank, data, refreshed_at) VALUES (?,?,?,?,?)",
                         ("gemini", "gemini-test-flash", 0, json.dumps({"free_tier": True}), utcnow()))


def _groq_ok(text: str, tokens: int = 42) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": text}}],
                                     "usage": {"prompt_tokens": tokens // 2, "completion_tokens": tokens - tokens // 2, "total_tokens": tokens}},
                          headers={"x-request-id": "test"})


def _gemini_ok(text: str, tokens: int = 30) -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}],
                                     "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": tokens - 10, "totalTokenCount": tokens}})


@pytest.mark.usefixtures("unlocked")
def test_router_rotates_keys_on_429(tmp_path):
    _seed_cloud(groq_count=2, gemini_count=0)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers.get("authorization", ""))
        if request.headers.get("authorization", "").endswith("_0"):
            return httpx.Response(429, json={"error": {"message": "Rate limit reached on requests per minute (RPM): Limit 3, Used 3, Requested 1"}})
        return _groq_ok("Rotated draft")

    r = _mk_router(tmp_path, handler)
    res = r.generate("cold_email", [{"role": "user", "content": "Write a cold email"}])
    assert res["provider"] == "groq" and res["key_id"] == "k2" and res["text"] == "Rotated draft"
    assert len(calls) == 2
    # The first key learned a limit of 100 TPM and is cooling down.
    assert r.tracker.limits("groq")["rpm"] == 3
    snap = r.tracker.snapshot("groq", ["k1", "k2"])
    by_id = {k["key_id"]: k for k in snap["keys"]}
    assert by_id["k1"]["cooldown_remaining_s"] > 0
    assert by_id["k2"]["rpd"]["used"] == 1


@pytest.mark.usefixtures("unlocked")
def test_router_fails_over_groq_to_gemini(tmp_path):
    _seed_cloud(groq_count=1, gemini_count=1)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if "groq" in request.url.host:
            return httpx.Response(503, text="upstream unavailable")
        if "googleapis" in request.url.host:
            assert "x-goog-api-key" in {k.lower() for k in request.headers.keys()}
            return _gemini_ok("Gemini wrote this")
        return httpx.Response(500, text="unexpected")

    r = _mk_router(tmp_path, handler)
    res = r.generate("followup", [{"role": "user", "content": "Follow up"}], max_tokens=50)
    assert res["provider"] == "gemini" and res["text"] == "Gemini wrote this" and res["local"] is False
    assert any("groq" in h for h in seen) and any("googleapis" in h for h in seen)


@pytest.mark.usefixtures("unlocked")
def test_router_never_uses_cloud_for_non_writing_tasks(tmp_path):
    _seed_cloud()
    cloud_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cloud_calls.append(str(request.url))
        return _groq_ok("should not be used")

    r = _mk_router(tmp_path, handler)
    with pytest.raises(AllProvidersExhausted):
        r.generate("triage", [{"role": "user", "content": "classify"}], allow_local=False)
    assert cloud_calls == []


@pytest.mark.usefixtures("unlocked")
def test_router_local_only_mode_skips_cloud(tmp_path):
    _seed_cloud()
    cloud_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cloud_calls.append(str(request.url))
        return _groq_ok("nope")

    set_setting("local_only", True)
    try:
        r = _mk_router(tmp_path, handler)
        with pytest.raises(AllProvidersExhausted):
            r.generate("cold_email", [{"role": "user", "content": "hi"}], allow_local=False)
        assert cloud_calls == []
    finally:
        set_setting("local_only", False)


@pytest.mark.usefixtures("unlocked")
def test_router_auth_error_marks_key_and_falls_to_local(tmp_path, fake_llama):
    """All cloud keys rejected -> the assistant-slot local model writes the draft instead."""
    from conftest import install_fake_model
    from coldpilot.llama import LLAMA

    cid = "qwen3.5-2b"
    install_fake_model(cid, filename=f"router-local-{cid}.gguf")
    set_setting("assistant_model_id", cid)
    _seed_cloud(groq_count=1, gemini_count=1)

    def handler(request: httpx.Request) -> httpx.Response:
        if "groq" in request.url.host:
            return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})
        return httpx.Response(429, json={"error": {"message": "Quota exceeded for metric: x per_minute, limit: 5", "details": [{"retryDelay": "30s"}]}})

    r = _mk_router(tmp_path, handler)
    set_setting("cloud_writing_enabled", True)
    res = r.generate("cold_email", [{"role": "user", "content": "Write a short cold email"}], max_tokens=64)
    assert res["provider"] == "local" and res["local"] is True
    assert res["text"].startswith("FAKE_MODEL_OK")
    assert res["cloud_errors"]
    LLAMA.stop_all()
