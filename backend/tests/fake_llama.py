"""Tiny fake llama-server used by the test-suite.

Launched exactly like the real binary (``python fake_llama.py -m <gguf> --host ... --port ... --jinja``),
it answers /health and /v1/chat/completions.  It never loads a real model.  Behaviour is driven by:
  * the GGUF file name: names containing "fail-oom" exit with an OOM error; "fail-load" exits with an error
  * the request body: tool-calling probe, strict JSON classification of emails, or plain text.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser(add_help=False)
ap.add_argument("-m", default="model.gguf")
ap.add_argument("--host", default="127.0.0.1")
ap.add_argument("--port", type=int, default=0)
ap.add_argument("--jinja", action="store_true")
ap.add_argument("--no-webui", action="store_true")
ap.add_argument("-ngl", default="0")
ap.add_argument("-c", default="4096")
args, _unknown = ap.parse_known_args()

MODEL_FILE = os.path.basename(args.m or "model.gguf")
LOG = os.environ.get("COLD_PILOT_FAKE_LOG")


def _log(entry: dict) -> None:
    if LOG:
        try:
            with open(LOG, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"model": MODEL_FILE, "pid": os.getpid(), **entry}) + "\n")
        except OSError:
            pass


def _startup_should_fail() -> str | None:
    low = MODEL_FILE.lower()
    forced = os.environ.get("COLD_PILOT_FAKE_FAIL", "")
    if "fail-oom" in low:
        return "CUDA error: out of memory while loading model"
    if "fail-load" in low:
        return "error: unknown model architecture"
    for token in [t.strip().lower() for t in forced.split(",") if t.strip()]:
        if token in low:
            return "simulated load failure (CUDA error: out of memory)"
    return None


FAIL_REASON = _startup_should_fail()


def _classify(text: str) -> dict:
    t = text.lower()
    if "unsubscribe" in t or "opt me out" in t or "remove me from" in t:
        cat, imp = "unsubscribe", 40
    elif "out of office" in t or "out of the office" in t or "on vacation" in t or "annual leave" in t:
        cat, imp = "ooo", 15
    elif "delivery status notification" in t or "undeliverable" in t or "mail delivery failed" in t or "address not found" in t or "550 " in t:
        cat, imp = "bounce", 80
    elif "not interested" in t or "no thanks" in t or "no thank you" in t or "unsubscribe me" in t:
        cat, imp = "not_interested", 50
    elif "invoice" in t or "legal" in t or "attorney" in t or "contract" in t or "terms and conditions" in t:
        cat, imp = "invoice_legal", 78
    elif "recruiter" in t or "job opportunity" in t or "we are hiring" in t or "recruiting" in t:
        cat, imp = "recruiter", 45
    elif "offer" in t and ("salary" in t or "compensation" in t or "accept" in t or "verbal offer" in t):
        cat, imp = "offer", 95
    elif "meeting" in t or "call" in t or "calendar" in t or "thursday" in t or "schedule" in t or "chat" in t or "demo" in t:
        cat, imp = "meeting_request", 88
    elif "?" in text or "could you" in t or "can you" in t or "how much" in t or "pricing" in t or "when" in t:
        cat, imp = "question", 80
    elif "interested" in t or "sounds good" in t or "love to" in t or "yes" in t:
        cat, imp = "interested", 86
    elif "viagra" in t or "casino" in t or "crypto giveaway" in t or "winner" in t or "seo services" in t:
        cat, imp = "spam", 5
    else:
        cat, imp = "other", 35
    return {"category": cat, "importance": imp, "summary": f"Fake model classification: {cat}."}


def _completion(body: dict) -> dict:
    messages = body.get("messages") or []
    text = "\n".join(str(m.get("content") or "") for m in messages)
    last_user = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            last_user = str(m.get("content") or "")
            break
    tools = body.get("tools") or []
    prompt = last_user.lower()
    has_tool_result = any(m.get("role") == "tool" for m in messages)
    msg: dict = {"role": "assistant", "content": ""}
    if tools and not has_tool_result and ("call the get_new_replies tool" in prompt or "get_new_replies" in prompt and "tool" in prompt):
        msg["tool_calls"] = [{"id": "call_fake_1", "type": "function", "function": {"name": "get_new_replies", "arguments": json.dumps({"limit": 5})}}]
        msg["content"] = None
        finish = "tool_calls"
    elif body.get("response_format"):
        schema = (body.get("response_format") or {}).get("json_schema") or {}
        name = schema.get("name") or ""
        if name == "email_classification" or "category" in json.dumps(schema):
            # Only look at the user message (the email), never the system prompt which lists all categories.
            msg["content"] = json.dumps(_classify(last_user))
        else:
            msg["content"] = json.dumps({"ok": True, "summary": "fake structured response"})
        finish = "stop"
    elif "reply with the single word" in prompt:
        msg["content"] = "ready"
        finish = "stop"
    elif "ready" in prompt and len(prompt) < 60:
        msg["content"] = "ready"
        finish = "stop"
    else:
        msg["content"] = "FAKE_MODEL_OK " + last_user.strip().replace("\n", " ")[:80]
        finish = "stop"
    content = msg.get("content") or ""
    completion_tokens = max(1, len(content.split()) + 4)
    usage = {"prompt_tokens": max(1, len(text.split())), "completion_tokens": completion_tokens, "total_tokens": max(1, len(text.split())) + completion_tokens}
    _log({"mode": "tool" if finish == "tool_calls" else "text", "thinking": body.get("chat_template_kwargs"), "has_schema": bool(body.get("response_format")), "stream": body.get("stream")})
    return {"id": "chatcmpl-fake", "object": "chat.completion", "model": MODEL_FILE, "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": usage}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):  # noqa: A003
        return

    def _send(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/health"):
            self._send(200 if FAIL_REASON is None else 503, {"status": "ok" if FAIL_REASON is None else "error loading model"})
        elif self.path.startswith("/props"):
            self._send(200, {"model_path": args.m, "default_generation_settings": {"n_ctx": int(args.c)}})
        elif self.path.startswith("/v1/models"):
            self._send(200, {"data": [{"id": "local"}]})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        if FAIL_REASON is not None:
            self._send(503, {"error": {"message": FAIL_REASON}})
            return
        if self.path.startswith("/v1/chat/completions"):
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                self._send(400, {"error": "bad json"})
                return
            self._send(200, _completion(body))
        else:
            self._send(404, {"error": "not found"})


if FAIL_REASON is not None:
    sys.stderr.write(FAIL_REASON + "\n")
    sys.stderr.flush()
    time.sleep(0.05)
    sys.exit(1)

if os.environ.get("COLD_PILOT_FAKE_LOG"):
    _log({"event": "startup"})

ThreadingHTTPServer.allow_reuse_address = True
httpd = ThreadingHTTPServer((args.host, args.port), Handler)
try:
    httpd.serve_forever(poll_interval=0.2)
except KeyboardInterrupt:
    pass
