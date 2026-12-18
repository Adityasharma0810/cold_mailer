"""llama.cpp server lifecycle, hot-swap, slots and automatic tier fallback."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
import psutil

from .config import get_paths
from .db import get_setting, log_app, set_setting
from .llama_runtime import RUNTIME
from .models_catalog import CATALOG, detect_hardware
from .util import utcnow

SLOTS = ("triage", "assistant")
SLOT_SETTING = {"triage": "triage_model_id", "assistant": "assistant_model_id"}
SLOT_PORT = {"triage": 17861, "assistant": 17862, "arena": 17863}
TIER_RANK = {"1B": 1, "2B": 2, "3B": 3, "4B": 4}


class ModelError(Exception):
    pass


class ModelNotInstalled(ModelError):
    pass


class ModelUnavailable(ModelError):
    pass


class ModelLoadError(ModelError):
    def __init__(self, message: str, oom: bool = False, log_tail: str = "") -> None:
        super().__init__(message)
        self.oom = oom
        self.log_tail = log_tail


_OOM_MARKERS = ("out of memory", "cuda error", "cudamalloc", "failed to allocate", "insufficient memory", "alloc failed", "oom")


def _looks_oom(text: str) -> bool:
    low = text.lower()
    return any(m in low for m in _OOM_MARKERS)


@dataclass
class ServerProc:
    model_id: str
    path: str
    port: int
    base_url: str
    process: subprocess.Popen
    kind: str
    load_time_ms: float
    started_at: str
    log_file: str
    log_handle: Any = None
    turns: int = 0

    def info(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id, "path": self.path, "port": self.port, "base_url": self.base_url,
            "pid": self.process.pid, "kind": self.kind, "load_time_ms": round(self.load_time_ms, 1),
            "started_at": self.started_at, "alive": self.process.poll() is None, "turns": self.turns,
            "ram_mb": self.ram_mb(), "vram_mb": self.vram_mb(),
        }

    def ram_mb(self) -> float:
        try:
            p = psutil.Process(self.process.pid)
            total = p.memory_info().rss
            for child in p.children(recursive=True):
                try:
                    total += child.memory_info().rss
                except psutil.Error:
                    pass
            return round(total / (1024 * 1024), 1)
        except psutil.Error:
            return 0.0

    def vram_mb(self) -> float:
        """Best-effort per-process VRAM via nvidia-smi; 0 when unavailable."""
        exe = None
        try:
            import shutil

            exe = shutil.which("nvidia-smi")
        except Exception:
            exe = None
        if not exe:
            return 0.0
        try:
            out = subprocess.run(
                [exe, "--query-compute-apps=pid,used_gpu_memory", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=4, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            pids = {self.process.pid}
            try:
                pids |= {c.pid for c in psutil.Process(self.process.pid).children(recursive=True)}
            except psutil.Error:
                pass
            total = 0.0
            for line in out.stdout.splitlines():
                parts = [x.strip() for x in line.split(",")]
                if len(parts) == 2 and parts[0].isdigit() and int(parts[0]) in pids:
                    total += float(parts[1])
            return round(total, 1)
        except Exception:
            return 0.0


class LlamaManager:
    def __init__(self) -> None:
        import secrets
        self._server_token = secrets.token_hex(32)
        self._state_lock = threading.RLock()
        self._infer_lock = threading.RLock()
        self._servers: dict[str, ServerProc] = {}
        self._slot_model: dict[str, str] = {}
        self._effective: dict[str, str] = {}
        self._fallback: dict[str, dict[str, Any] | None] = {s: None for s in SLOTS}
        self._notify: Callable[[dict[str, Any]], None] | None = None
        self.fallback_events: list[dict[str, Any]] = []
        self._last_switch: dict[str, Any] | None = None
        self._closed = False

    # ------------------------------------------------------------------
    # Configuration helpers
    # ------------------------------------------------------------------
    def set_notifier(self, fn: Callable[[dict[str, Any]], None] | None) -> None:
        self._notify = fn

    def _notify_event(self, event: dict[str, Any]) -> None:
        self.fallback_events.append(event)
        self.fallback_events = self.fallback_events[-50:]
        log_app("WARNING" if event.get("type") == "fallback" else "INFO", "llama", event.get("message", ""), event)
        if self._notify:
            try:
                self._notify(event)
            except Exception:
                pass

    def _settings_id(self, slot: str) -> str:
        return str(get_setting(SLOT_SETTING[slot], "qwen3.5-4b" if slot == "assistant" else "qwen3.5-2b"))

    def _entry(self, model_id: str) -> dict[str, Any]:
        try:
            data = CATALOG.raw()
            for m in data["models"]:
                if m["id"] == model_id:
                    return dict(m)
        except Exception:
            pass
        row = self._installed_row(model_id)
        if row:
            meta = row.get("meta") or {}
            return {"id": model_id, "name": row.get("name") or model_id, "tier": meta.get("tier") or row.get("tier") or "4B",
                    "vram_gb": meta.get("vram_gb") or max(0.5, row.get("size_bytes", 0) / (1024 ** 3) * 1.3),
                    "ram_gb": meta.get("ram_gb") or max(0.8, row.get("size_bytes", 0) / (1024 ** 3) * 1.6),
                    "context_length": meta.get("context_length") or 8192, "custom": True}
        return {"id": model_id, "name": model_id, "tier": "4B", "vram_gb": 3.0, "ram_gb": 4.0, "context_length": 8192}

    def _installed_row(self, model_id: str) -> dict[str, Any] | None:
        from .downloads import DOWNLOADS

        for r in DOWNLOADS.installed():
            if r.get("catalog_id") == model_id and r.get("status") == "ready" and Path(r.get("path", "")).exists():
                return r
        return None

    def installed_ids(self) -> list[str]:
        from .downloads import DOWNLOADS

        ids: list[str] = []
        for r in DOWNLOADS.installed():
            if r.get("status") == "ready" and Path(r.get("path", "")).exists() and r.get("catalog_id") not in ids:
                ids.append(r["catalog_id"])
        return ids

    def _tier_rank(self, model_id: str) -> int:
        entry = self._entry(model_id)
        tier = entry.get("tier")
        if tier in TIER_RANK:
            return TIER_RANK[tier]
        try:
            return TIER_RANK.get(CATALOG.tier_for_params(float(entry.get("params_b") or 4.0)), 4)
        except Exception:
            return 4

    def _init_effective_locked(self) -> None:
        for s in SLOTS:
            if s not in self._effective:
                self._effective[s] = self._settings_id(s)

    def _dual_allowed(self, id_a: str, id_b: str) -> bool:
        if id_a == id_b:
            return True
        a, b = self._entry(id_a), self._entry(id_b)
        hw = detect_hardware()
        vram_need = float(a.get("vram_gb") or 0) + float(b.get("vram_gb") or 0)
        ram_need = float(a.get("ram_gb") or 0) + float(b.get("ram_gb") or 0)
        vram = float(hw.get("vram_gb") or 0)
        ram = float(hw.get("ram_gb") or 0)
        if vram > 0 and vram_need <= max(0.0, vram - 0.8):
            return True
        # On GPU machines, only allow CPU co-residency if both are tiny.
        if vram > 0:
            return False
        return ram_need <= max(0.0, ram * 0.65)

    # ------------------------------------------------------------------
    # Binary / process management
    # ------------------------------------------------------------------
    def _choose_binary(self) -> tuple[Path, str]:
        hw = detect_hardware()
        override = os.environ.get("COLD_PILOT_LLAMA_BIN")
        if override and Path(override).exists():
            return Path(override), ("cuda" if hw.get("cuda_available") else "cpu")
        if hw.get("cuda_available"):
            cuda = RUNTIME.binary_path("cuda")
            if cuda and "cpu" not in cuda.name.lower():
                return cuda, "cuda"
        cpu = RUNTIME.binary_path("cpu")
        if cpu:
            return cpu, "cpu"
        anybin = RUNTIME.binary_path("cuda")
        if anybin:
            return anybin, "cpu"
        raise ModelUnavailable(
            "llama-server runtime is not installed. Open Models & Voice -> Runtime and install the CUDA or CPU runtime."
        )

    @staticmethod
    def _free_port(preferred: int) -> int:
        for port in (preferred, 0):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", port))
                    return int(s.getsockname()[1])
                except OSError:
                    continue
        raise ModelError("Could not allocate a local port for llama-server")

    @staticmethod
    def _tail(path: Path, limit: int = 4000) -> str:
        try:
            data = path.read_text(encoding="utf-8", errors="replace")
            return data[-limit:]
        except OSError:
            return ""

    def _start_server(self, model_id: str, row: dict[str, Any], port: int, kind_hint: str | None = None) -> ServerProc:
        binary, kind = self._choose_binary()
        try:
            return self._launch_server(model_id, row, port, binary, kind_hint or kind)
        except ModelLoadError as exc:
            cpu = RUNTIME.binary_path("cpu")
            if kind != "cuda" or exc.oom or not cpu or cpu == binary:
                raise
            log_app("WARNING", "llama", "CUDA failed to start. Retrying on CPU", {"model": model_id})
            return self._launch_server(model_id, row, port, cpu, "cpu")

    def _launch_server(self, model_id, row, port, binary, kind) -> ServerProc:
        p = get_paths()
        entry = self._entry(model_id)
        hw = detect_hardware()
        settings = __import__("coldpilot.db", fromlist=["get_all_settings"]).get_all_settings()
        gpu_layers_setting = int(settings.get("gpu_layers", -1))
        if kind == "cuda":
            ngl = 999 if gpu_layers_setting < 0 else gpu_layers_setting
        else:
            ngl = 0 if gpu_layers_setting < 0 else gpu_layers_setting
        ctx_setting = int(settings.get("context_length") or 8192)
        ctx_model = entry.get("context_length") or ctx_setting
        ctx = max(512, min(ctx_setting, int(ctx_model))) if ctx_model else ctx_setting
        args = [
            "-m", row["path"], "--host", "127.0.0.1", "--port", str(port),
            "-c", str(ctx), "-ngl", str(ngl), "--jinja", "--no-webui",
        ]
        cmd = [sys.executable, str(binary), *args] if str(binary).lower().endswith(".py") else [str(binary), *args]
        log_path = p.logs / f"llama-{port}.log"
        log_fh = open(log_path, "a", encoding="utf-8", errors="replace")
        log_fh.write(f"\n=== {utcnow()} starting {model_id} on port {port} ({kind}) ===\n")
        log_fh.flush()
        env = os.environ.copy()
        env.pop("COLDPILOT_SESSION", None)
        env["LLAMA_API_KEY"] = self._server_token
        env.update({"COLD_PILOT_ROOT": str(p.root), "COLD_PILOT_FAKE_MODEL": Path(row["path"]).name})
        start = time.perf_counter()
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(p.bin), env=env, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            log_fh.close()
            raise ModelLoadError(f"Failed to launch llama-server: {exc}") from exc
        timeout = float(os.environ.get("COLD_PILOT_LLAMA_START_TIMEOUT", "180"))
        base_url = f"http://127.0.0.1:{port}"
        deadline = time.time() + timeout
        client = httpx.Client(timeout=2.0, trust_env=False)
        try:
            last_err = ""
            while time.time() < deadline:
                if proc.poll() is not None:
                    tail = self._tail(log_path)
                    raise ModelLoadError(f"llama-server exited during load (code {proc.returncode})", oom=_looks_oom(tail), log_tail=tail)
                try:
                    r = client.get(base_url + "/health", headers={"Authorization": "Bearer " + self._server_token})
                    if r.status_code == 200:
                        load_ms = (time.perf_counter() - start) * 1000
                        srv = ServerProc(model_id=model_id, path=row["path"], port=port, base_url=base_url, process=proc,
                                         kind=kind, load_time_ms=load_ms, started_at=utcnow(), log_file=str(log_path), log_handle=log_fh)
                        return srv
                    last_err = f"health HTTP {r.status_code}"
                except httpx.HTTPError as exc:
                    last_err = str(exc)
                time.sleep(0.15)
            tail = self._tail(log_path)
            self._kill_proc(proc)
            raise ModelLoadError(f"llama-server did not become healthy within {timeout:.0f}s ({last_err})", oom=_looks_oom(tail), log_tail=tail)
        except ModelLoadError:
            self._kill_proc(proc)
            try:
                log_fh.close()
            except Exception:
                pass
            raise
        finally:
            client.close()

    @staticmethod
    def _kill_proc(proc: subprocess.Popen) -> None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
        except OSError:
            pass

    def _stop_server_locked(self, model_id: str) -> None:
        srv = self._servers.pop(model_id, None)
        for slot, mid in list(self._slot_model.items()):
            if mid == model_id:
                self._slot_model.pop(slot, None)
        if srv:
            self._kill_proc(srv.process)
            try:
                if srv.log_handle:
                    srv.log_handle.close()
            except Exception:
                pass

    def stop_all(self) -> None:
        with self._infer_lock:
            for mid in list(self._servers):
                self._stop_server_locked(mid)

    def shutdown(self) -> None:
        self._closed = True
        self.stop_all()

    # ------------------------------------------------------------------
    # Activation
    # ------------------------------------------------------------------
    def _next_fallback(self, failed_id: str, tried: set[str]) -> str | None:
        installed = [m for m in self.installed_ids() if m not in tried]
        failed_rank = self._tier_rank(failed_id)
        lower = [m for m in installed if self._tier_rank(m) < failed_rank]
        if not lower:
            return None
        # Step down one tier at a time, preferring the nearest lower tier.
        lower.sort(key=lambda m: (-self._tier_rank(m), int(self._entry(m).get("priority", 50)), self._entry(m).get("name", "")))
        return lower[0]

    def _any_installed(self, target_id: str, tried: set[str]) -> str | None:
        installed = [m for m in self.installed_ids() if m not in tried]
        if not installed:
            return None
        target_rank = self._tier_rank(target_id)
        slot_prefers_small = True
        def key(m: str) -> tuple:
            rank = self._tier_rank(m)
            # same-tier alternatives first, then the nearest tier; for always-on triage prefer smaller on ties
            return (abs(rank - target_rank), rank if slot_prefers_small else -rank, int(self._entry(m).get("priority", 50)), m)
        installed.sort(key=key)
        return installed[0]

    def _activate_model_locked(self, slot: str, model_id: str) -> ServerProc:
        row = self._installed_row(model_id)
        if not row:
            raise ModelNotInstalled(f"Model '{self._entry(model_id).get('name', model_id)}' is not downloaded")
        self._closed = False
        other = "assistant" if slot == "triage" else "triage"
        # Already running: reuse, no load time.
        if model_id in self._servers and self._servers[model_id].process.poll() is None:
            self._slot_model[slot] = model_id
            return self._servers[model_id]
        # Dead process under this id? Clean up.
        if model_id in self._servers:
            self._stop_server_locked(model_id)
        other_mid = self._slot_model.get(other)
        if other_mid == model_id and model_id in self._servers:
            self._slot_model[slot] = model_id
            return self._servers[model_id]
        other_srv = self._servers.get(other_mid) if other_mid else None
        if other_srv is not None and other_srv.process.poll() is not None:
            self._stop_server_locked(other_srv.model_id)  # type: ignore[arg-type]
            other_srv = None
        # Any running servers not tied to the other slot (stale/arena) are stopped.
        keep = {other_srv.model_id} if other_srv is not None else set()
        if other_srv is not None and not self._dual_allowed(model_id, other_srv.model_id):
            keep = set()
        for mid in list(self._servers):
            if mid not in keep:
                self._stop_server_locked(mid)
        # Port: when co-resident, use the slot's own port if free; otherwise a free ephemeral port.
        if other_srv is not None and self._servers.get(other_srv.model_id) is other_srv:
            preferred = SLOT_PORT[slot]
            if preferred == other_srv.port:
                preferred = 0
        else:
            preferred = SLOT_PORT[slot]
        port = self._free_port(preferred)
        srv = self._start_server(model_id, row, port)
        self._servers[model_id] = srv
        self._slot_model[slot] = model_id
        log_app("INFO", "llama", f"Loaded {model_id} for {slot} on port {port} in {srv.load_time_ms:.0f} ms", {"kind": srv.kind, "port": port})
        return srv

    def _ensure_slot_locked(self, slot: str, preferred: str | None = None, allow_fallback: bool = True) -> ServerProc:
        self._init_effective_locked()
        target = preferred or self._effective.get(slot) or self._settings_id(slot)
        tried: set[str] = set()
        while True:
            if target in tried:
                raise ModelUnavailable("Model fallback loop detected")
            tried.add(target)
            try:
                srv = self._activate_model_locked(slot, target)
                self._effective[slot] = target
                if target == (preferred or self._settings_id(slot)):
                    if preferred is None:
                        self._fallback[slot] = None
                return srv
            except ModelNotInstalled as exc:
                if not allow_fallback:
                    raise
                nxt = self._any_installed(target, tried)
                if not nxt:
                    raise ModelUnavailable(
                        f"No usable local model is downloaded for the {slot} slot. Install one on the Models & Voice page. ({exc})"
                    ) from exc
                self._record_fallback(slot, target, nxt, str(exc), reason="not-installed")
                target = nxt
            except ModelLoadError as exc:
                # Never leave a half-dead process behind.
                for mid in list(self._servers):
                    if mid == target:
                        self._stop_server_locked(mid)
                if not allow_fallback:
                    raise
                nxt = self._next_fallback(target, tried)
                if not nxt:
                    raise ModelUnavailable(
                        f"Model '{self._entry(target).get('name', target)}' failed to load and no smaller installed model is available. {exc}"
                    ) from exc
                self._record_fallback(slot, target, nxt, str(exc), reason="load-failed", oom=exc.oom)
                target = nxt

    def _record_fallback(self, slot: str, failed_id: str, fallback_id: str, detail: str, kind: str = "fallback", oom: bool = False, reason: str | None = None) -> None:
        info = {
            "type": kind, "slot": slot, "reason": reason or kind, "detail": detail, "failed_model": failed_id, "failed_name": self._entry(failed_id).get("name", failed_id),
            "fallback_model": fallback_id, "fallback_name": self._entry(fallback_id).get("name", fallback_id),
            "oom": oom, "at": utcnow(),
            "message": f"{slot.title()} model {self._entry(failed_id).get('name', failed_id)} could not be used; stepped down to {self._entry(fallback_id).get('name', fallback_id)}.",
        }
        self._fallback[slot] = {**info, "kind": kind}
        self._effective[slot] = fallback_id
        self._notify_event(info)

    def switch_active(self, slot: str, model_id: str) -> dict[str, Any]:
        """Explicitly set the active model for a slot (or both) with hot-swap."""
        if slot not in ("triage", "assistant", "both"):
            raise ValueError("slot must be triage, assistant or both")
        if not self._installed_row(model_id):
            raise ModelNotInstalled(f"Model '{self._entry(model_id).get('name', model_id)}' is not downloaded")
        with self._infer_lock:
            start = time.perf_counter()
            if slot == "both":
                old = {s: {"setting": self._settings_id(s), "effective": self._effective.get(s)} for s in SLOTS}
                # Free everything, then bring the new model up for both slots.
                for mid in list(self._servers):
                    self._stop_server_locked(mid)
                for s in SLOTS:
                    set_setting(SLOT_SETTING[s], model_id)
                    self._effective[s] = model_id
                    self._fallback[s] = None
                result_slots = {}
                try:
                    srv = self._ensure_slot_locked("assistant", preferred=model_id, allow_fallback=True)
                    triage_srv = self._ensure_slot_locked("triage", preferred=model_id, allow_fallback=False)
                    result_slots = {"assistant": srv.model_id, "triage": triage_srv.model_id}
                except Exception:
                    for s in SLOTS:
                        set_setting(SLOT_SETTING[s], old[s]["setting"])
                        self._effective[s] = old[s]["effective"] or old[s]["setting"]
                    raise
                elapsed = (time.perf_counter() - start) * 1000
                res = {"slot": "both", "requested": model_id, "effective": result_slots, "fallback": {s: self._fallback[s] for s in SLOTS if self._fallback[s]}, "load_time_ms": round(elapsed, 1)}
                self._last_switch = {**res, "at": utcnow()}
                return {**res, "status": self.status()}
            old_setting = self._settings_id(slot)
            old_effective = self._effective.get(slot) or old_setting
            set_setting(SLOT_SETTING[slot], model_id)
            self._effective[slot] = model_id
            self._fallback[slot] = None
            fallback_info = None
            try:
                srv = self._ensure_slot_locked(slot, preferred=model_id, allow_fallback=False)
            except (ModelLoadError, ModelNotInstalled) as exc:
                if isinstance(exc, ModelNotInstalled):
                    raise
                nxt = self._next_fallback(model_id, {model_id})
                if not nxt:
                    # Roll back to old active when nothing smaller is installed.
                    set_setting(SLOT_SETTING[slot], old_setting)
                    self._effective[slot] = old_effective
                    self._record_fallback(slot, model_id, old_effective, f"{exc} No smaller fallback installed; restored previous model.", reason="load-failed", oom=getattr(exc, "oom", False))
                    raise
                self._record_fallback(slot, model_id, nxt, str(exc), reason="load-failed", oom=getattr(exc, "oom", False))
                fallback_info = self._fallback[slot]
                srv = self._ensure_slot_locked(slot, preferred=nxt, allow_fallback=True)
                self._fallback[slot] = fallback_info
            elapsed = (time.perf_counter() - start) * 1000
            res = {
                "slot": slot, "requested": model_id, "effective": {slot: srv.model_id}, "fallback": fallback_info,
                "load_time_ms": round(srv.load_time_ms if not fallback_info else elapsed, 1), "switch_time_ms": round(elapsed, 1),
            }
            self._last_switch = {**res, "at": utcnow()}
            return {**res, "status": self.status()}

    # ------------------------------------------------------------------
    # Runtime status
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        from .downloads import DOWNLOADS

        hw = detect_hardware()
        with self._state_lock:
            installed = {r["catalog_id"]: r for r in DOWNLOADS.installed() if r.get("status") == "ready"}
            models = []
            for m in CATALOG.sorted_models():
                row = installed.get(m["id"])
                srv = self._servers.get(m["id"])
                models.append({
                    **m, "downloaded": bool(row), "path": row["path"] if row else None,
                    "installed_size_bytes": row["size_bytes"] if row else 0, "running": bool(srv and srv.process.poll() is None),
                    "tps": (row or {}).get("meta", {}).get("tps") if isinstance((row or {}).get("meta"), dict) else None,
                })
            # Include installed custom models not present in the catalog (offline imports etc.).
            known = {m["id"] for m in models}
            for cid, row in installed.items():
                if cid not in known:
                    meta = row.get("meta") or {}
                    models.append({
                        "id": cid, "name": row.get("name") or cid, "tier": meta.get("tier") or CATALOG.tier_for_params(float(meta.get("params_b") or 4.0)),
                        "params_b": meta.get("params_b") or 4.0, "family": "Custom", "quant": meta.get("quantization") or meta.get("quant") or "Q4_K_M",
                        "license": meta.get("license") or "See model card", "context_length": meta.get("context_length") or 8192,
                        "size_gb": round((row.get("size_bytes") or 0) / (1024 ** 3), 2), "vram_gb": meta.get("vram_gb") or 2.5,
                        "ram_gb": meta.get("ram_gb") or 3.5, "thinking": bool(meta.get("thinking", False)), "tools": True,
                        "custom": True, "downloaded": True, "path": row["path"], "installed_size_bytes": row["size_bytes"],
                        "running": bool(self._servers.get(cid) and self._servers.get(cid).process.poll() is None),
                    })
            slots = {}
            self._init_effective_locked()
            for s in SLOTS:
                configured = self._settings_id(s)
                effective = self._effective.get(s, configured)
                srv = self._servers.get(effective)
                running = bool(srv and srv.process.poll() is None)
                slots[s] = {
                    "configured_id": configured, "effective_id": effective,
                    "configured": configured, "configured_name": self._entry(configured).get("name", configured),
                    "effective": effective, "effective_name": self._entry(effective).get("name", effective),
                    "running": running, "server": srv.info() if running and srv else None,
                    "fallback": self._fallback.get(s),
                    "under_3b_warning": s == "assistant" and self._tier_rank(effective) < 3 and bool(CATALOG._read() and self._entry(effective).get("downloaded", True)),
                }
            a_id, b_id = slots["triage"]["effective"], slots["assistant"]["effective"]
            dual_same_pair = a_id == b_id or self._dual_allowed(a_id, b_id)
            return {
                "hardware": hw,
                "runtime": RUNTIME.status(),
                "models": models,
                "installed_ids": list(installed.keys()),
                "slots": slots,
                "slots_same_model": a_id == b_id,
                "can_run_both": bool(dual_same_pair),
                "running": {mid: srv.info() for mid, srv in self._servers.items() if srv.process.poll() is None},
                "last_switch": self._last_switch,
                "fallback_events": self.fallback_events[-10:],
                "server_available": any(r["running"] for r in slots.values()),
            }

    # ------------------------------------------------------------------
    # Generation
    # ------------------------------------------------------------------
    @staticmethod
    def schema_format(name: str, schema: dict[str, Any]) -> dict[str, Any]:
        return {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}}

    def _post_chat(self, srv: ServerProc, messages: list[dict[str, Any]], *, temperature: float, max_tokens: int,
                   response_format: dict[str, Any] | None, tools: list[dict[str, Any]] | None,
                   tool_choice: Any | None, thinking: bool | None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": "local", "messages": messages, "temperature": temperature, "max_tokens": max_tokens, "stream": False,
        }
        if response_format:
            payload["response_format"] = response_format
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        if thinking is not None:
            payload["chat_template_kwargs"] = {"enable_thinking": bool(thinking)}
        client = httpx.Client(timeout=httpx.Timeout(connect=5.0, read=float(os.environ.get("COLD_PILOT_LLAMA_READ_TIMEOUT", "300")), write=30.0, pool=5.0), trust_env=False)
        try:
            t0 = time.perf_counter()
            resp = client.post(srv.base_url + "/v1/chat/completions", json=payload,
                               headers={"Authorization": "Bearer " + self._server_token})
            elapsed = time.perf_counter() - t0
            if resp.status_code >= 400:
                body = resp.text[:2000]
                raise ModelLoadError(f"llama-server returned HTTP {resp.status_code}: {body[:300]}", oom=(resp.status_code in (500, 503) and _looks_oom(body)) or _looks_oom(body), log_tail=body)
            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                raise ModelLoadError("llama-server returned no choices", log_tail=str(data)[:1000])
            msg = choices[0].get("message") or {}
            usage = data.get("usage") or {}
            completion_tokens = int(usage.get("completion_tokens") or 0)
            tps = round(completion_tokens / elapsed, 2) if elapsed > 0 and completion_tokens else 0.0
            srv.turns += 1
            return {
                "content": msg.get("content") or "", "reasoning_content": msg.get("reasoning_content") or msg.get("reasoning") or "",
                "tool_calls": msg.get("tool_calls") or [], "finish_reason": choices[0].get("finish_reason"),
                "usage": usage, "model": srv.model_id, "elapsed_ms": round(elapsed * 1000, 1), "tps": tps,
                "ram_mb": srv.ram_mb(), "vram_mb": srv.vram_mb(), "reasoning_format": data.get("reasoning_format"),
            }
        except httpx.HTTPError as exc:
            tail = self._tail(Path(srv.log_file))
            raise ModelLoadError(f"llama-server request failed: {type(exc).__name__}: {exc}", oom=_looks_oom(tail) or srv.process.poll() is not None, log_tail=tail) from exc
        finally:
            client.close()

    def chat(self, slot: str, messages: list[dict[str, Any]], *, temperature: float = 0.2, max_tokens: int = 1024,
             response_format: dict[str, Any] | None = None, tools: list[dict[str, Any]] | None = None,
             tool_choice: Any | None = None, thinking: bool | None = None) -> dict[str, Any]:
        """Chat on a slot.  Loads/swap on demand; OOM/crash falls back one tier automatically."""
        if slot not in SLOTS:
            raise ValueError("slot must be triage or assistant")
        with self._infer_lock:
            crashed: ModelLoadError | None = None
            tried: set[str] = set()
            for _attempt in range(5):
                srv = self._ensure_slot_locked(slot)
                tried.add(srv.model_id)
                try:
                    return self._post_chat(srv, messages, temperature=temperature, max_tokens=max_tokens,
                                           response_format=response_format, tools=tools, tool_choice=tool_choice, thinking=thinking)
                except ModelLoadError as exc:
                    crashed = exc
                    self._stop_server_locked(srv.model_id)
                    nxt = self._next_fallback(srv.model_id, tried)
                    if not nxt:
                        break
                    self._record_fallback(slot, srv.model_id, nxt, str(exc), reason="runtime-failed", oom=exc.oom)
                    self._effective[slot] = nxt
                    self._fallback[slot] = {**(self._fallback.get(slot) or {}), "kind": "fallback"}
            raise ModelUnavailable(f"The local model failed while generating and no fallback succeeded. {crashed or ''}")

    def chat_direct(self, model_id: str, messages: list[dict[str, Any]], *, temperature: float = 0.2, max_tokens: int = 512,
                    response_format: dict[str, Any] | None = None, tools: list[dict[str, Any]] | None = None,
                    thinking: bool | None = None) -> dict[str, Any]:
        """Run one model directly (Model Arena, custom validation).  No slot fallback."""
        with self._infer_lock:
            row = self._installed_row(model_id)
            if not row:
                raise ModelNotInstalled(f"Model '{self._entry(model_id).get('name', model_id)}' is not downloaded")
            srv = self._servers.get(model_id)
            if srv is None or srv.process.poll() is not None:
                # Stop other models so the Arena candidate gets the full GPU.
                for mid in list(self._servers):
                    self._stop_server_locked(mid)
                port = self._free_port(SLOT_PORT["arena"])
                srv = self._start_server(model_id, row, port)
                self._servers[model_id] = srv
            return self._post_chat(srv, messages, temperature=temperature, max_tokens=max_tokens,
                                   response_format=response_format, tools=tools, tool_choice="auto" if tools else None, thinking=thinking)

    def test_model(self, model_path: str, prompt: str = "Reply with the single word: ready", timeout: float | None = None) -> dict[str, Any]:
        """Load an arbitrary GGUF on a temporary server and run a test prompt."""
        p = get_paths()
        p.assert_inside(model_path)
        port = self._free_port(17869)
        row = {"path": str(model_path)}
        with self._infer_lock:
            srv = self._start_server("custom-validation", row, port)
            try:
                res = self._post_chat(srv, [{"role": "user", "content": prompt}], temperature=0.0, max_tokens=24,
                                      response_format=None, tools=None, tool_choice=None, thinking=False)
                return {"ok": True, "response": res["content"].strip(), "load_time_ms": round(srv.load_time_ms, 1), "tps": res["tps"]}
            finally:
                self._kill_proc(srv.process)
                try:
                    if srv.log_handle:
                        srv.log_handle.close()
                except Exception:
                    pass


LLAMA = LlamaManager()
