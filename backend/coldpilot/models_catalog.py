"""Model catalog, hardware detection and runtime Hugging Face resolution."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import psutil

from .config import get_paths
from .util import read_json, utcnow, write_json

BUILTIN_CATALOG = Path(__file__).with_name("data") / "catalog.json"
HF_API = "https://huggingface.co/api"
RESOLVE_TTL_S = 24 * 3600

_TIER_ORDER = {"1B": 1, "2B": 2, "3B": 3, "4B": 4}


class CatalogError(Exception):
    pass


class ResolveError(CatalogError):
    pass


# ---------------------------------------------------------------------------
# Hardware
# ---------------------------------------------------------------------------
def detect_hardware(refresh: bool = False) -> dict[str, Any]:
    """Detect RAM, CPU and (when present) NVIDIA VRAM via nvidia-smi."""
    global _HW_CACHE
    if _HW_CACHE is not None and not refresh:
        return dict(_HW_CACHE)
    ram_gb = psutil.virtual_memory().total / (1024 ** 3)
    cpu = os.cpu_count() or 1
    gpu_name, vram_gb = detect_nvidia_gpu()
    info = {
        "cpu_count": cpu,
        "ram_gb": round(ram_gb, 1),
        "gpu_name": gpu_name,
        "vram_gb": round(vram_gb, 1) if vram_gb else 0.0,
        "cuda_available": bool(vram_gb and vram_gb > 0),
        "detected_at": utcnow(),
    }
    _HW_CACHE = info
    return dict(info)


_HW_CACHE: dict[str, Any] | None = None


def detect_nvidia_gpu() -> tuple[str | None, float]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None, 0.0
    try:
        proc = subprocess.run(
            [exe, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=6, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None, 0.0
        line = proc.stdout.strip().splitlines()[0]
        name, mem = [x.strip() for x in line.rsplit(",", 1)]
        return name, float(mem) / 1024.0
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, 0.0


def fits_hardware(model: dict[str, Any], hw: dict[str, Any] | None = None) -> dict[str, Any]:
    hw = hw or detect_hardware()
    vram_need = float(model.get("vram_gb") or 0)
    ram_need = float(model.get("ram_gb") or 0)
    vram = float(hw.get("vram_gb") or 0)
    ram = float(hw.get("ram_gb") or 0)
    usable_vram = max(0.0, vram - 0.7)  # leave room for display / CUDA context
    fits_vram = vram > 0 and vram_need <= usable_vram
    fits_ram = ram_need <= max(0.0, ram * 0.8)
    if fits_vram:
        label, level = "Fits your GPU", "gpu"
    elif fits_ram:
        label, level = "Fits on CPU (slower)", "cpu"
    else:
        label, level = "Too large for this PC", "no"
    return {
        "label": label, "level": level, "fits": level != "no",
        "vram_available_gb": vram, "usable_vram_gb": round(usable_vram, 1),
        "ram_available_gb": ram, "vram_needed_gb": vram_need, "ram_needed_gb": ram_need,
    }


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------
class ModelCatalog:
    def __init__(self) -> None:
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return get_paths().config / "model_catalog.json"

    def _builtin(self) -> dict[str, Any]:
        return json.loads(BUILTIN_CATALOG.read_text(encoding="utf-8"))

    def ensure_file(self) -> None:
        p = get_paths().assert_inside(self.path)
        if not p.exists():
            write_json(p, self._builtin())

    def _read(self) -> dict[str, Any]:
        self.ensure_file()
        data = read_json(self.path, None)
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            # Recover from a broken hand edit without losing the file.
            backup = self.path.with_suffix(".broken.json")
            try:
                if self.path.exists():
                    self.path.replace(backup)
            except OSError:
                pass
            data = self._builtin()
            write_json(self.path, data)
        return data

    def _write(self, data: dict[str, Any]) -> None:
        data["updated"] = utcnow()
        write_json(self.path, data)

    def reload_from_builtin(self) -> dict[str, Any]:
        data = self._builtin()
        self._write(data)
        return data

    def raw(self) -> dict[str, Any]:
        with self._lock:
            return self._read()

    def resolve_builtin(self, model_id: str) -> dict[str, Any]:
        data = self._read()
        for m in data["models"]:
            if m["id"] == model_id and not m.get("custom"):
                return dict(m)
        raise KeyError(f"Unknown model id: {model_id}")

    def add_custom(self, entry: dict[str, Any]) -> dict[str, Any]:
        if not entry.get("id"):
            entry["id"] = "custom-" + re.sub(r"[^a-z0-9]+", "-", str(entry.get("name", "model")).lower()).strip("-")[:40]
        entry["custom"] = True
        entry.setdefault("tier", self.tier_for_params(float(entry.get("params_b") or 3.0)))
        entry.setdefault("quant", "Q4_K_M")
        entry.setdefault("license", "See model card")
        entry.setdefault("context_length", 8192)
        entry.setdefault("size_gb", round(float(entry.get("size_bytes") or 0) / (1024 ** 3), 2))
        entry.setdefault("vram_gb", round(float(entry.get("size_gb", 2.0)) * 1.25 + 0.2, 2))
        entry.setdefault("ram_gb", round(float(entry.get("size_gb", 2.0)) * 1.55 + 0.4, 2))
        entry.setdefault("thinking", False)
        entry.setdefault("tools", True)
        entry.setdefault("role", "custom")
        entry.setdefault("priority", 50)
        with self._lock:
            data = self._read()
            existing = [m for m in data["models"] if m["id"] == entry["id"]]
            if existing:
                # Replace the same custom model; never silently overwrite a built-in.
                if not existing[0].get("custom"):
                    raise CatalogError("A built-in model already uses this id")
                data["models"] = [m for m in data["models"] if m["id"] != entry["id"]]
            data["models"].append(entry)
            self._write(data)
        return entry

    def remove(self, model_id: str) -> bool:
        with self._lock:
            data = self._read()
            before = len(data["models"])
            data["models"] = [m for m in data["models"] if m["id"] != model_id or not m.get("custom")]
            if len(data["models"]) == before:
                return False
            self._write(data)
            return True

    def update(self, model_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        protected = {"id", "custom"}
        with self._lock:
            data = self._read()
            for i, m in enumerate(data["models"]):
                if m["id"] == model_id:
                    m.update({k: v for k, v in patch.items() if k not in protected})
                    data["models"][i] = m
                    self._write(data)
                    return dict(m)
        raise KeyError(f"Unknown model id: {model_id}")

    @staticmethod
    def tier_for_params(params_b: float) -> str:
        if params_b < 1.5:
            return "1B"
        if params_b < 2.6:
            return "2B"
        if params_b < 3.6:
            return "3B"
        return "4B"

    def sorted_models(self, models: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        data = self.raw() if models is None else {"models": models}
        return sorted(data["models"], key=lambda m: (_TIER_ORDER.get(m.get("tier", "4B"), 9), int(m.get("priority", 50)), m.get("name", "")))


# ---------------------------------------------------------------------------
# Hugging Face resolution (runtime, never hard-coded repo names)
# ---------------------------------------------------------------------------
_quant_re = re.compile(r"(iq\d_[a-z0-9_]+|q\d_[a-z0-9_]+|q\d_[01]|q\d_k|f16|bf16|f32)", re.I)


def _pick_gguf(files: list[dict[str, Any]], quant: str) -> dict[str, Any] | None:
    q = quant.lower()
    candidates = []
    for f in files:
        path = str(f.get("path", ""))
        low = path.lower()
        if not low.endswith(".gguf") or "/" in low.strip("/") and "mmproj" in low:
            continue
        if "mmproj" in low or "projector" in low:
            continue
        base = os.path.basename(low)
        if "00001-of-" in low or "00002-of-" in low:
            continue
        size = int(f.get("size") or (f.get("lfs") or {}).get("size") or 0)
        score = 0
        if q in base:
            score += 100
        # Prefer unsplit, single-file quants and models in the root folder.
        if "/" not in low:
            score += 10
        score -= low.count("/")
        if size:
            score += 2
        candidates.append((score, -low.count("q"), size, path, f))
    if not candidates:
        return None
    # Only accept files carrying the requested quant family; if none, return the best GGUF.
    exact = [c for c in candidates if q in os.path.basename(c[3].lower())]
    pool = exact or candidates
    pool.sort(key=lambda c: (c[0], c[2]), reverse=True)
    return pool[0][4]


class HFResolver:
    """Resolve model entries to concrete GGUF files through the HF Hub API."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client
        self._lock = threading.RLock()
        self._mem: dict[str, tuple[float, dict[str, Any]]] = {}

    @property
    def cache_path(self) -> Path:
        return get_paths().cache / "hf_resolve.json"

    def _get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        headers = {"User-Agent": "ColdPilot/1.0 (local-first model resolver)"}
        if self._client is not None:
            resp = self._client.get(url, params=params, headers=headers)
        else:
            with httpx.Client(timeout=25, follow_redirects=True) as c:
                resp = c.get(url, params=params, headers=headers)
        resp.raise_for_status()
        return resp.json()

    def _cache(self) -> dict[str, Any]:
        return read_json(self.cache_path, {}) or {}

    def resolve(self, entry: dict[str, Any], force: bool = False) -> dict[str, Any]:
        key = f"{entry.get('search_query', '')}|{entry.get('quant', 'Q4_K_M')}"
        now = time.time()
        with self._lock:
            if not force:
                cached = self._cache().get(key)
                if cached and now - float(cached.get("resolved_at", 0)) < RESOLVE_TTL_S:
                    return cached
                mem = self._mem.get(key)
                if mem and now - mem[0] < RESOLVE_TTL_S:
                    return mem[1]
        query = entry.get("search_query") or entry.get("name")
        if not query:
            raise ResolveError("Model has no search query")
        repos = self._get(f"{HF_API}/models", {"search": query, "filter": "gguf", "sort": "downloads", "direction": -1, "limit": 25})
        if not isinstance(repos, list) or not repos:
            raise ResolveError(f"No GGUF repositories found on Hugging Face for '{query}'")
        # Rank repos: downloads, then likes, then exact-ish name match.
        token_terms = [t.lower() for t in re.findall(r"[A-Za-z0-9.]+", query) if t.lower() not in {"gguf"}]

        def repo_score(r: dict[str, Any]) -> tuple:
            rid = str(r.get("id", "")).lower()
            hits = sum(1 for t in token_terms if t in rid)
            base = re.sub(r"[^a-z0-9]", "", rid.split("/")[-1])
            exact = base == re.sub(r"[^a-z0-9]", "", query.lower())
            return (hits, exact, int(r.get("downloads") or 0), int(r.get("likes") or 0))

        repos = sorted(repos, key=repo_score, reverse=True)[:8]
        quant = entry.get("quant") or "Q4_K_M"
        last_err = ""
        for repo in repos:
            repo_id = repo.get("id")
            if not repo_id:
                continue
            try:
                tree = self._get(f"{HF_API}/models/{repo_id}/tree/main", {"recursive": "true"})
            except Exception as exc:  # network hiccup on one repo shouldn't kill resolution
                last_err = str(exc)
                continue
            if not isinstance(tree, list):
                continue
            picked = _pick_gguf(tree, quant)
            if not picked:
                continue
            path = picked.get("path", "")
            lfs = picked.get("lfs") or {}
            size = int(picked.get("size") or lfs.get("size") or 0)
            sha = lfs.get("oid") or lfs.get("sha256") or picked.get("oid")
            if sha and not re.fullmatch(r"[0-9a-fA-F]{64}", str(sha)):
                sha = None
            if not sha:
                sha = None
            result = {
                "repo_id": repo_id, "file_path": path, "filename": os.path.basename(path),
                "size_bytes": size, "sha256": sha, "quant": quant,
                "download_url": f"https://huggingface.co/{repo_id}/resolve/main/{path}?download=true",
                "page_url": f"https://huggingface.co/{repo_id}", "license": (repo.get("tags") and next((t.split(":", 1)[1] for t in repo["tags"] if t.startswith("license:")), None)) or entry.get("license"),
                "downloads": repo.get("downloads"), "likes": repo.get("likes"), "resolved_at": now,
            }
            with self._lock:
                cache = self._cache()
                cache[key] = result
                write_json(self.cache_path, cache)
                self._mem[key] = (now, result)
            return result
        raise ResolveError(last_err or f"No .gguf file matching {quant} found in top Hugging Face results for '{query}'")


CATALOG = ModelCatalog()
RESOLVER = HFResolver()
