"""Model Arena: benchmark installed local models on labeled inbox samples + user corrections."""
from __future__ import annotations

import json
import statistics
import threading
import time
from typing import Any

from .classifier import CATEGORIES, LLM_SCHEMA, _extract_json, heuristic_classify, sample_emails, validate_classification
from .config import get_paths
from .db import db, get_all_settings, log_app, new_id, one, rows
from .security import SYSTEM_UNTRUSTED_RULES, wrap_untrusted
from .util import utcnow

ARENA_SYSTEM = (
    "You triage replies to cold outreach for a job seeker / small consultant. "
    "Classify the email and score importance. Return only the JSON object. "
    "Categories: interested, question, meeting_request, not_interested, ooo (out of office), bounce, unsubscribe, "
    "recruiter (a recruiter pitching you), offer (job/contract offer or formal offer terms), "
    "invoice_legal (invoices, contracts, legal notices), spam, other. " + SYSTEM_UNTRUSTED_RULES
)

TOOL_PROBE = [
    {"type": "function", "function": {
        "name": "get_new_replies", "description": "List new replies received today.",
        "parameters": {"type": "object", "properties": {"limit": {"type": "integer"}}, "additionalProperties": False},
    }},
]


def _corrections() -> list[dict[str, Any]]:
    """User label corrections stored in the Inbox become extra Arena samples."""
    out: list[dict[str, Any]] = []
    with db() as conn:
        for r in rows(conn, "SELECT * FROM label_corrections ORDER BY created_at DESC LIMIT 200"):
            out.append({
                "id": "corr_" + r["id"], "category": r["correct_category"], "importance": int(r["correct_importance"] or 50),
                "from": r.get("from_addr") or "", "subject": r.get("subject") or "", "body": r.get("text") or "",
                "source": "correction", "created_at": r.get("created_at"),
            })
    return out


def list_samples() -> dict[str, Any]:
    builtin = [{**e, "source": "builtin"} for e in sample_emails()]
    corrections = _corrections()
    return {"builtin": builtin, "corrections": corrections, "all": builtin + corrections,
            "counts": {"builtin": len(builtin), "corrections": len(corrections), "total": len(builtin) + len(corrections)},
            "categories": CATEGORIES}


def _sample_messages(sample: dict[str, Any]) -> list[dict[str, str]]:
    text = f"From: {sample.get('from', '')}\nSubject: {sample.get('subject', '')}\n\n{sample.get('body', '')}"
    return [{"role": "system", "content": ARENA_SYSTEM}, {"role": "user", "content": wrap_untrusted(text, kind="email", max_chars=3000)}]


class ArenaRunner:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = {"running": False, "progress": 0.0, "message": "No Arena run yet.", "run_id": None, "error": None}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def start(self, model_ids: list[str], sample_size: int = 0, thinking: bool | None = None) -> dict[str, Any]:
        from .downloads import DOWNLOADS
        from .llama import LLAMA

        with self._lock:
            if self._state.get("running"):
                raise RuntimeError("An Arena run is already in progress")
            installed = {r["catalog_id"] for r in DOWNLOADS.installed() if r.get("status") == "ready"}
            ids = [m for m in model_ids if m in installed]
            if not ids:
                raise ValueError("Select at least one downloaded model to benchmark")
            samples = list_samples()["all"]
            if not samples:
                raise ValueError("No labeled samples are available")
            size = len(samples) if not sample_size or sample_size <= 0 else min(int(sample_size), len(samples))
            # Stratified, deterministic subset: take evenly spaced samples across the list.
            if size < len(samples):
                step = len(samples) / size
                samples = [samples[int(i * step)] for i in range(size)]
            run_id = new_id("arena")
            self._state = {"running": True, "progress": 0.0, "message": "Starting Arena run…", "run_id": run_id, "error": None, "models": ids, "sample_size": len(samples)}
            self._thread = threading.Thread(target=self._run, args=(run_id, ids, samples, thinking), name="arena-runner", daemon=True)
            self._thread.start()
            return self.status()

    def _run(self, run_id: str, model_ids: list[str], samples: list[dict[str, Any]], thinking: bool | None) -> None:
        from .llama import LLAMA

        if thinking is None:
            thinking = bool(get_all_settings().get("triage_thinking", False))
        started = time.time()
        results: list[dict[str, Any]] = []
        errors: dict[str, str] = {}
        try:
            with self._lock:
                self._state.update({"message": f"Benchmarking {len(model_ids)} model(s) on {len(samples)} labeled emails…"})
            total_units = len(model_ids) * (len(samples) + 1)
            done_units = 0
            for mid in model_ids:
                correct = 0
                importance_errors: list[float] = []
                valid_json = 0
                tps_vals: list[float] = []
                ram_vals: list[float] = []
                vram_vals: list[float] = []
                sample_details: list[dict[str, Any]] = []
                model_ok = True
                for s in samples:
                    try:
                        res = LLAMA.chat_direct(mid, _sample_messages(s), temperature=0.0, max_tokens=180,
                                                response_format=LLAMA.schema_format("email_classification", LLM_SCHEMA), thinking=thinking)
                        raw = res.get("content", "")
                        data = _extract_json(raw)
                        tool_ok = False
                        parsed = None
                        if data is not None:
                            # Some chat templates wrap output; only strict object parses count.
                            try:
                                parsed = json.loads(raw.strip())
                            except ValueError:
                                parsed = None
                        if parsed is not None and isinstance(parsed, dict):
                            valid_json += 1
                            out = validate_classification(parsed)
                            if out["category"] == s["category"]:
                                correct += 1
                            importance_errors.append(abs(float(out["importance"]) - float(s["importance"])))
                            sample_details.append({"id": s["id"], "expected": s["category"], "predicted": out["category"], "ok": out["category"] == s["category"],
                                                   "expected_importance": s["importance"], "predicted_importance": out["importance"], "json_valid": True})
                        else:
                            sample_details.append({"id": s["id"], "expected": s["category"], "predicted": None, "ok": False, "json_valid": False})
                        tps_vals.append(float(res.get("tps") or 0.0))
                        ram_vals.append(float(res.get("ram_mb") or 0.0))
                        vram_vals.append(float(res.get("vram_mb") or 0.0))
                    except Exception as exc:
                        model_ok = False
                        sample_details.append({"id": s["id"], "expected": s["category"], "predicted": None, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
                        errors[mid] = f"{type(exc).__name__}: {str(exc)[:300]}"
                        break
                    finally:
                        done_units += 1
                        with self._lock:
                            self._state["progress"] = round(done_units / max(1, total_units), 3)
                            self._state["message"] = f"{mid}: {done_units}/{total_units} email evaluations"
                if not model_ok and len(sample_details) <= 1:
                    continue
                # Tool-calling probe: can the model emit a valid tool call for a simple request?
                tool_ok = False
                try:
                    probe = LLAMA.chat_direct(mid, [{"role": "user", "content": "Call the get_new_replies tool with limit 5. Do not answer in text."}],
                                              temperature=0.0, max_tokens=120, tools=TOOL_PROBE, thinking=False)
                    calls = probe.get("tool_calls") or []
                    tool_ok = bool(calls and any((c.get("function") or {}).get("name") == "get_new_replies" for c in calls if isinstance(c, dict)))
                    tps_vals.append(float(probe.get("tps") or 0.0))
                except Exception as exc:
                    errors[mid + ":tools"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                finally:
                    done_units += 1
                    with self._lock:
                        self._state["progress"] = round(done_units / max(1, total_units), 3)
                n = len(sample_details) - sum(1 for d in sample_details if d.get("predicted") is None and d.get("error"))
                evaluated = len([d for d in sample_details if not d.get("error")])
                accuracy = (correct / evaluated) if evaluated else 0.0
                mae = (sum(importance_errors) / len(importance_errors)) if importance_errors else 100.0
                json_validity = (valid_json / evaluated) if evaluated else 0.0
                row = {
                    "run_id": run_id, "model": mid, "accuracy": round(accuracy, 4), "importance_mae": round(mae, 3),
                    "json_validity": round(json_validity, 4), "tool_success": 1.0 if tool_ok else 0.0,
                    "tps": round(statistics.mean([t for t in tps_vals if t > 0]) if any(t > 0 for t in tps_vals) else 0.0, 2),
                    "ram_mb": round(max(ram_vals) if ram_vals else 0.0, 1), "vram_mb": round(max(vram_vals) if vram_vals else 0.0, 1),
                    "details": {"samples": sample_details, "evaluated": evaluated, "correct": correct},
                }
                results.append(row)
            with db() as conn:
                conn.execute("INSERT INTO arena_runs(id, created_at, sample_size, models, meta) VALUES (?,?,?,?,?)",
                             (run_id, utcnow(), len(samples), json.dumps(model_ids), json.dumps({"thinking": thinking, "elapsed_s": round(time.time() - started, 1), "errors": errors})))
                for r in results:
                    conn.execute(
                        "INSERT INTO arena_results(id, run_id, model, accuracy, importance_mae, json_validity, tool_success, tps, ram_mb, vram_mb, details) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (new_id("ar"), run_id, r["model"], r["accuracy"], r["importance_mae"], r["json_validity"], r["tool_success"], r["tps"], r["ram_mb"], r["vram_mb"], json.dumps(r["details"])),
                    )
            log_app("INFO", "arena", "Arena run finished", {"run_id": run_id, "models": model_ids, "samples": len(samples), "elapsed_s": round(time.time() - started, 1)})
            with self._lock:
                self._state.update({"running": False, "progress": 1.0, "message": "Arena run complete.", "run_id": run_id, "error": None if results else "No model produced results"})
        except Exception as exc:
            log_app("ERROR", "arena", "Arena run failed", {"run_id": run_id, "error": str(exc)})
            with self._lock:
                self._state.update({"running": False, "message": "Arena run failed.", "error": f"{type(exc).__name__}: {exc}", "run_id": run_id})

    def wait(self, timeout: float = 120.0) -> dict[str, Any]:
        t = self._thread
        if t:
            t.join(timeout=timeout)
        return self.status()


ARENA = ArenaRunner()


def get_run(run_id: str | None = None) -> dict[str, Any] | None:
    with db() as conn:
        run = one(conn, "SELECT * FROM arena_runs WHERE id=?", (run_id,)) if run_id else one(conn, "SELECT * FROM arena_runs ORDER BY created_at DESC, rowid DESC LIMIT 1")
        if not run:
            return None
        res = rows(conn, "SELECT * FROM arena_results WHERE run_id=? ORDER BY accuracy DESC, tool_success DESC, tps DESC", (run["id"],))
        models = []
        for r in res:
            d = dict(r)
            try:
                d["details"] = json.loads(d.get("details") or "{}")
            except ValueError:
                d["details"] = {}
            d["tool_success"] = float(d.get("tool_success") or 0.0)
            models.append(d)
        try:
            run["models"] = json.loads(run.get("models") or "[]")
            run["meta"] = json.loads(run.get("meta") or "{}")
        except ValueError:
            run["models"], run["meta"] = [], {}
    # Recommendation: best accuracy with tools, tie-broken by tool_success, MAE, tps.
    ranked = sorted(models, key=lambda m: (-m["accuracy"], -m["tool_success"], m["importance_mae"], -m["tps"]))
    recommendation = None
    if ranked:
        best = ranked[0]
        with db() as conn:
            installed = {r["catalog_id"]: r for r in rows(conn, "SELECT * FROM downloaded_models WHERE status='ready'")}
        recommendation = {
            "model": best["model"], "accuracy": best["accuracy"], "tool_success": best["tool_success"],
            "reason": f"Highest labeled accuracy ({best['accuracy']:.0%}) on {run['sample_size']} samples" + (" with working tool calls." if best["tool_success"] else " (no tool-calling support detected)."),
            "tools_ok": bool(best["tool_success"]),
        }
    return {"run": run, "models": models, "ranked": ranked, "recommendation": recommendation}


def history(limit: int = 20) -> list[dict[str, Any]]:
    with db() as conn:
        rs = rows(conn, "SELECT * FROM arena_runs ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))
    out = []
    for r in rs:
        try:
            r["models"] = json.loads(r.get("models") or "[]")
            r["meta"] = json.loads(r.get("meta") or "{}")
        except ValueError:
            r["models"], r["meta"] = [], {}
        with db() as conn:
            r["results"] = rows(conn, "SELECT model, accuracy, importance_mae, json_validity, tool_success, tps FROM arena_results WHERE run_id=? ORDER BY accuracy DESC", (r["id"],))
        out.append(r)
    return out


def heuristic_baseline(sample_size: int = 0) -> dict[str, Any]:
    """Run the deterministic rule classifier over the sample set (sanity baseline shown in the UI)."""
    samples = list_samples()["all"]
    if sample_size and 0 < sample_size < len(samples):
        step = len(samples) / sample_size
        samples = [samples[int(i * step)] for i in range(sample_size)]
    correct = sum(1 for s in samples if heuristic_classify(s["subject"], s["body"], s["from"])["category"] == s["category"])
    mae = sum(abs(heuristic_classify(s["subject"], s["body"], s["from"])["importance"] - s["importance"]) for s in samples) / max(1, len(samples))
    return {"model": "rules-baseline", "accuracy": round(correct / max(1, len(samples)), 4), "importance_mae": round(mae, 2), "samples": len(samples)}
