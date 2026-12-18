"""Local model management: hot-swap, auto tier fallback, custom GGUF validation, Arena."""
from __future__ import annotations

import json
import struct
import time

import pytest

from conftest import install_fake_model, read_fake_log


# --------------------------------------------------------------------------- GGUF builder
def make_gguf(kvs: list[tuple[str, int, object]], tensors: list[tuple[str, list[int], int, int]] | None = None) -> bytes:
    """Build a tiny spec-conformant GGUF v3 header for validator tests."""
    out = bytearray(b"GGUF" + struct.pack("<I", 3))
    tensors = tensors or [("blk.0.weight", [64, 64], 0, 0)]
    out += struct.pack("<Q", len(tensors)) + struct.pack("<Q", len(kvs))

    def wstr(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    for key, vtype, val in kvs:
        out += wstr(key) + struct.pack("<I", vtype)
        if vtype == 8:
            out += wstr(str(val))
        elif vtype == 4:
            out += struct.pack("<I", int(val))
        elif vtype == 10:
            out += struct.pack("<Q", int(val))
        elif vtype == 6:
            out += struct.pack("<f", float(val))
        elif vtype == 9:
            atype, items = val  # type: ignore[misc]
            out += struct.pack("<I", atype) + struct.pack("<Q", len(items))
            for it in items:
                out += wstr(str(it)) if atype == 8 else struct.pack("<I", int(it))
        else:
            raise ValueError(vtype)
    for name, dims, gtype, offset in tensors:
        out += wstr(name) + struct.pack("<I", len(dims))
        for d in dims:
            out += struct.pack("<Q", d)
        out += struct.pack("<I", gtype) + struct.pack("<Q", offset)
    out += b"\x00" * 4096
    return bytes(out)


def tiny_gguf_bytes(name: str = "Tiny Test Model") -> bytes:
    return make_gguf([
        ("general.architecture", 8, "llama"),
        ("general.name", 8, name),
        ("general.file_type", 4, 15),  # Q4_K_M
        ("llama.context_length", 4, 4096),
        ("llama.embedding_length", 4, 64),
        ("llama.block_count", 4, 1),
        ("tokenizer.ggml.model", 8, "gpt2"),
        ("tokenizer.ggml.tokens", 9, (8, ["<s>", "</s>", "hello"])),
    ], [("token_embd.weight", [64, 32], 0, 0), ("blk.0.attn_q.weight", [64, 64], 0, 0)])


def test_inspect_gguf_valid_and_invalid(tmp_path):
    from coldpilot.gguf import GGUFError, inspect_gguf

    good = tmp_path / "tiny-3B.gguf"
    good.write_bytes(tiny_gguf_bytes())
    info = inspect_gguf(good)
    assert info["valid"] is True and info["name"] == "Tiny Test Model" and info["architecture"] == "llama"
    assert info["version"] == 3 and info["quantization"] == "Q4_K_M" and info["context_length"] == 4096
    assert info["tensor_count"] == 2 and info["params"] == 64 * 32 + 64 * 64
    assert info["has_tokenizer"] is True

    bad_magic = tmp_path / "bad.gguf"
    bad_magic.write_bytes(b"NOTG" + b"\x00" * 100)
    with pytest.raises(GGUFError):
        inspect_gguf(bad_magic)

    tiny = tmp_path / "tiny.gguf"
    tiny.write_bytes(b"GGUF\x03\x00")
    with pytest.raises(GGUFError):
        inspect_gguf(tiny)

    wrong_version = tmp_path / "v9.gguf"
    wrong_version.write_bytes(b"GGUF" + struct.pack("<I", 9) + b"\x00" * 64)
    with pytest.raises(GGUFError):
        inspect_gguf(wrong_version)

    with pytest.raises(GGUFError):
        inspect_gguf(tmp_path / "missing.gguf")


def test_gguf_param_estimation_from_filename():
    from coldpilot.gguf import estimate_hf_params

    assert estimate_hf_params("org/repo", "Qwen3-4B-Instruct-Q4_K_M.gguf") == 4.0
    assert estimate_hf_params("org/repo", "gemma-3-270m-it-Q8_0.gguf") == 0.27
    assert estimate_hf_params("org/repo", "model-Q4_K_M.gguf") is None


def test_local_gguf_upload_is_validated_and_registered(client):
    files = {"file": ("tiny-q4km-test.gguf", tiny_gguf_bytes("Tiny Upload"), "application/octet-stream")}
    r = client.post("/api/models/custom/local", files=files, data={"name": "Tiny Upload", "params_b": "1.2", "context_length": "4096", "test_prompt": ""})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["gguf"]["valid"] is True and body["gguf"]["architecture"] == "llama"
    entry = body["entry"]
    assert entry["custom"] is True and entry["tier"] == "1B"
    from coldpilot.config import get_paths

    saved = get_paths().gguf / body["installed"]["path"].split("\\")[-1].split("/")[-1]
    assert saved.exists() and saved.read_bytes()[:4] == b"GGUF"
    assert body["installed"]["status"] == "ready"
    # It now shows up as an installed model.
    status = client.get("/api/models/status").json()
    assert any(m["id"] == entry["id"] and m["downloaded"] for m in status["models"])


def test_local_gguf_upload_rejects_garbage(client):
    files = {"file": ("evil.gguf", b"this is not a gguf file at all, just text" * 10, "application/octet-stream")}
    r = client.post("/api/models/custom/local", files=files, data={"test_prompt": ""})
    assert r.status_code == 400 and "Invalid GGUF" in r.json()["detail"]
    files = {"file": ("notes.txt", b"hello", "text/plain")}
    r = client.post("/api/models/custom/local", files=files)
    assert r.status_code in (400, 409) and ".gguf" in r.json()["detail"]


def test_gguf_link_validation_rules():
    from coldpilot import api_models

    v = api_models._validate_gguf_url("https://huggingface.co/org/repo/blob/main/model-Q4_K_M.gguf", check_remote=False)
    assert v["valid"] is True and v["repo_id"] == "org/repo" and v["filename"] == "model-Q4_K_M.gguf"
    assert v["download_url"].startswith("https://huggingface.co/org/repo/resolve/main/model-Q4_K_M.gguf")
    assert v["source"] == "huggingface"

    bad = api_models._validate_gguf_url("https://huggingface.co/org/repo/blob/main/README.md", check_remote=False)
    assert bad["valid"] is False and any(".gguf" in i for i in bad["issues"])
    assert api_models._validate_gguf_url("", check_remote=False)["valid"] is False
    assert api_models._validate_gguf_url("ftp://example.com/model.gguf", check_remote=False)["valid"] is False
    assert api_models._validate_gguf_url("https://huggingface.co/org/repo", check_remote=False)["valid"] is False
    direct = api_models._validate_gguf_url("https://files.example.com/models/foo-q4.gguf", check_remote=False)
    assert direct["valid"] is True and direct["filename"] == "foo-q4.gguf"
    assert api_models._validate_gguf_url("https://files.example.com/models/foo.bin", check_remote=False)["valid"] is False


def test_hf_link_validation_uses_tree_api_for_size_and_sha(monkeypatch):
    import httpx

    from coldpilot import api_models

    sha = "a" * 64
    seen: list[str] = []

    def fake_get(url, **kwargs):
        seen.append(url)
        req = httpx.Request("GET", url)
        return httpx.Response(200, json=[{"type": "file", "path": "sub/model-Q4_K_M.gguf", "size": 123, "lfs": {"size": 2_500_000_000, "oid": sha}}], request=req)

    monkeypatch.setattr(api_models.httpx, "get", fake_get)
    v = api_models._validate_gguf_url("https://huggingface.co/org/repo/blob/main/sub/model-Q4_K_M.gguf")
    assert v["valid"] is True and v["size_bytes"] == 2_500_000_000 and v["sha256"] == sha
    assert "api/models/org/repo/tree/main/sub" in seen[0]

    monkeypatch.setattr(api_models.httpx, "get", lambda url, **k: httpx.Response(404, request=httpx.Request("GET", url), json={"error": "not found"}))
    missing = api_models._validate_gguf_url("https://huggingface.co/org/repo/blob/main/model.gguf")
    assert missing["valid"] is False and missing["issues"]


# --------------------------------------------------------------------------- hot-swap & fallback
@pytest.fixture(scope="module")
def models_env(fake_llama):
    from coldpilot.db import set_setting
    from coldpilot.llama import LLAMA

    LLAMA.stop_all()
    install_fake_model("qwen3.5-4b", filename="assistant-4b.gguf")
    install_fake_model("granite4.2-3b", filename="mid-3b.gguf")
    install_fake_model("qwen3.5-2b", filename="triage-2b.gguf")
    set_setting("triage_model_id", "qwen3.5-2b")
    set_setting("assistant_model_id", "qwen3.5-4b")
    LLAMA._effective.update({"triage": "qwen3.5-2b", "assistant": "qwen3.5-4b"})
    yield fake_llama
    LLAMA.stop_all()


def test_chat_loads_configured_model_and_hot_swap(models_env):
    from coldpilot.db import get_setting
    from coldpilot.llama import LLAMA

    r = LLAMA.chat("assistant", [{"role": "user", "content": "Reply with the single word: ready"}])
    assert r["content"] == "ready" and r["model"] == "qwen3.5-4b"
    st = LLAMA.status()
    assert st["slots"]["assistant"]["effective"] == "qwen3.5-4b" and st["slots"]["assistant"]["running"] is True

    sw = LLAMA.switch_active("assistant", "granite4.2-3b")
    assert sw["effective"]["assistant"] == "granite4.2-3b" and sw["fallback"] is None
    assert get_setting("assistant_model_id") == "granite4.2-3b"
    st = LLAMA.status()
    assert st["slots"]["assistant"]["effective"] == "granite4.2-3b" and st["slots"]["assistant"]["running"] is True
    assert "qwen3.5-4b" not in st["running"], "the replaced model's server must be stopped"
    log = read_fake_log(models_env)
    assert any(e.get("event") == "startup" and e["model"] == "mid-3b.gguf" for e in log)
    # The new model answers immediately without a restart.
    r2 = LLAMA.chat("assistant", [{"role": "user", "content": "Hello"}])
    assert r2["model"] == "granite4.2-3b" and r2["content"].startswith("FAKE_MODEL_OK")
    # Thinking flag is forwarded per request.
    r3 = LLAMA.chat("assistant", [{"role": "user", "content": "Think step by step"}], thinking=True)
    assert r3["model"] == "granite4.2-3b"
    assert any(e.get("thinking") == {"enable_thinking": True} for e in read_fake_log(models_env))


def test_structured_output_and_tool_calling_pass_through(models_env):
    from coldpilot.llama import LLAMA

    schema = {"type": "object", "properties": {"category": {"type": "string"}, "importance": {"type": "integer"}, "summary": {"type": "string"}},
              "required": ["category", "importance", "summary"], "additionalProperties": False}
    r = LLAMA.chat("assistant", [{"role": "user", "content": "From: maya@northstar.example\nSubject: Re: Hello\n\nCan we schedule a call on Thursday?"}],
                   response_format=LLAMA.schema_format("email_classification", schema), thinking=False)
    data = json.loads(r["content"])
    assert data["category"] == "meeting_request" and 0 <= data["importance"] <= 100

    tools = [{"type": "function", "function": {"name": "get_new_replies", "description": "List new replies", "parameters": {"type": "object", "properties": {"limit": {"type": "integer"}}}}}]
    tr = LLAMA.chat("assistant", [{"role": "user", "content": "Call the get_new_replies tool with limit 5. Do not answer in text."}], tools=tools)
    assert tr["tool_calls"] and tr["tool_calls"][0]["function"]["name"] == "get_new_replies"


def test_auto_fallback_when_configured_model_not_installed(models_env):
    from coldpilot.db import set_setting
    from coldpilot.llama import LLAMA

    set_setting("assistant_model_id", "phi4-mini-3.8b")
    LLAMA._effective["assistant"] = "phi4-mini-3.8b"
    LLAMA._fallback["assistant"] = None
    before = len(LLAMA.fallback_events)
    r = LLAMA.chat("assistant", [{"role": "user", "content": "Reply with the single word: ready"}])
    assert r["model"] in ("qwen3.5-4b", "granite4.2-3b", "qwen3.5-2b") and r["content"] == "ready"
    assert len(LLAMA.fallback_events) == before + 1
    ev = LLAMA.fallback_events[-1]
    assert ev["type"] == "fallback" and ev["slot"] == "assistant" and ev["failed_model"] == "phi4-mini-3.8b" and ev["reason"] == "not-installed"
    assert ev["fallback_model"] == r["model"]
    fb = LLAMA.status()["slots"]["assistant"]["fallback"]
    assert fb and fb["failed_model"] == "phi4-mini-3.8b"
    # The notification callback receives the same event (toast + log in the app).
    seen: list[dict] = []
    LLAMA.set_notifier(seen.append)
    try:
        LLAMA._record_fallback("assistant", "phi4-mini-3.8b", "granite4.2-3b", "test", reason="not-installed")
    finally:
        LLAMA.set_notifier(None)
    assert seen and seen[0]["type"] == "fallback"


def test_auto_fallback_one_tier_down_on_oom_load_failure(models_env):
    from coldpilot.db import set_setting
    from coldpilot.llama import LLAMA

    install_fake_model("smollm3-3b", filename="fail-oom-3b.gguf")
    previous_effective = LLAMA._effective.get("assistant")
    res = LLAMA.switch_active("assistant", "smollm3-3b")
    fb = res["fallback"]
    assert fb is not None
    assert fb["failed_model"] == "smollm3-3b" and fb["fallback_model"] == "qwen3.5-2b"
    assert fb["reason"] == "load-failed" and fb["oom"] is True
    assert res["effective"]["assistant"] == "qwen3.5-2b"
    from coldpilot.db import get_setting
    assert get_setting("assistant_model_id") == "smollm3-3b"  # user's choice stays selected...
    st = LLAMA.status()
    assert st["slots"]["assistant"]["effective"] == "qwen3.5-2b" and st["slots"]["assistant"]["running"] is True  # ...but the smaller model serves
    assert st["slots"]["assistant"]["fallback"]["failed_model"] == "smollm3-3b"
    r = LLAMA.chat("assistant", [{"role": "user", "content": "Reply with the single word: ready"}])
    assert r["model"] == "qwen3.5-2b" and r["content"] == "ready"
    # The failed process is gone.
    assert "smollm3-3b" not in LLAMA.status()["running"]
    LLAMA._effective["assistant"] = previous_effective or "qwen3.5-2b"


def test_switch_to_non_installed_model_is_rejected(models_env):
    from coldpilot.llama import LLAMA, ModelError

    with pytest.raises(ModelError):
        LLAMA.switch_active("assistant", "ministral3-3b")


def test_test_model_prompt_with_fake_runtime(models_env):
    from coldpilot.config import get_paths
    from coldpilot.llama import LLAMA, ModelError

    path = get_paths().gguf / "mid-3b.gguf"
    res = LLAMA.test_model(str(path), "Reply with the single word: ready")
    assert res["ok"] is True and res["response"] == "ready"
    bad = get_paths().gguf / "fail-load-custom.gguf"
    bad.write_bytes(b"GGUF" + b"\x00" * 64)
    with pytest.raises(ModelError):
        LLAMA.test_model(str(bad), "hello")


def test_api_switch_and_status(client, models_env):
    from coldpilot.db import set_setting
    from coldpilot.llama import LLAMA

    LLAMA._effective["assistant"] = "qwen3.5-2b"
    set_setting("assistant_model_id", "qwen3.5-2b")
    r = client.post("/api/models/switch", json={"slot": "assistant", "model_id": "granite4.2-3b"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["result"]["effective"]["assistant"] == "granite4.2-3b"
    assert data["status"]["slots"]["assistant"]["effective"] == "granite4.2-3b"
    r = client.post("/api/models/switch", json={"slot": "assistant", "model_id": "not-a-model"})
    assert r.status_code in (400, 409, 503)


# --------------------------------------------------------------------------- Arena
def test_arena_runs_against_fake_model_and_recommends(client, models_env):
    from coldpilot.arena import ARENA, get_run
    from coldpilot.llama import LLAMA

    LLAMA.stop_all()
    st = ARENA.start(["qwen3.5-2b"], sample_size=12, thinking=False)
    assert st["running"] is True
    final = ARENA.wait(timeout=90)
    assert final["running"] is False and final["error"] is None, final
    run = get_run(final["run_id"])
    assert run is not None and len(run["models"]) == 1
    m = run["models"][0]
    assert m["model"] == "qwen3.5-2b"
    assert m["json_validity"] == 1.0
    assert m["tool_success"] == 1.0
    assert m["accuracy"] >= 0.4, f"fake-model accuracy too low: {m['accuracy']}"
    assert m["details"]["evaluated"] == 12
    rec = run["recommendation"]
    assert rec and rec["model"] == "qwen3.5-2b" and rec["tools_ok"] is True
    # Result is exposed via the API too.
    r = client.get(f"/api/arena/runs/{final['run_id']}")
    assert r.status_code == 200 and r.json()["run"]["recommendation"]["model"] == "qwen3.5-2b"
    LLAMA.stop_all()

def test_download_and_model_switch_stay_in_workspace(models_env, monkeypatch):
    import os
    import zipfile
    import httpx
    import hashlib
    from coldpilot.config import get_paths, RootViolation
    from coldpilot.leak_audit import snapshot, diff
    from coldpilot.llama import LLAMA
    from coldpilot.llama_runtime import RUNTIME

    paths = get_paths()
    for key in ("TEMP", "TMP", "APPDATA", "LOCALAPPDATA", "HF_HOME", "USERPROFILE", "TRANSFORMERS_CACHE", "PLAYWRIGHT_BROWSERS_PATH", "WEBVIEW2_USER_DATA_FOLDER"):
        paths.assert_inside(os.environ[key])
    with pytest.raises(RootViolation):
        paths.assert_inside("../escape")
    host = paths.root.parent / "simulated-profile"
    host.mkdir(exist_ok=True)
    monkeypatch.setattr(paths, "host_env", {"USERPROFILE": str(host)})
    baseline = snapshot(paths)
    assert baseline.roots
    sample = b"mock runtime"
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=sample))) as c:
        RUNTIME._download_to(c, "https://example.test/runtime", paths.tmp / "test.bin", len(sample), "sha256:" + hashlib.sha256(sample).hexdigest())
    assets = [{"name":"win-cpu-arm64.zip"}, {"name":"win-cpu-x64.zip"}]
    assert RUNTIME.pick_asset(assets, "cpu") == assets[1]
    with zipfile.ZipFile(paths.tmp / "cuda.zip", "w") as z:
        z.writestr("lib/cudart64.dll", b"test")
    assert RUNTIME._extract_runtime(paths.tmp / "cuda.zip", paths.tmp / "mock-runtime", libraries=True) == ["cudart64.dll"]
    for model in ("granite4.2-3b", "qwen3.5-4b"):
        LLAMA.switch_active("assistant", model)
    assert diff(baseline, snapshot(paths))["clean"]
    sentinel = host / "leak.txt"
    try:
        sentinel.write_text("detector sanity check")
        assert diff(baseline, snapshot(paths))["created_count"] == 1
    finally:
        sentinel.unlink(missing_ok=True)
