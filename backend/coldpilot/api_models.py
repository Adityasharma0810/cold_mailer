"""Models, runtime, downloads, custom GGUF validation and Model Arena API."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import urllib.parse
from typing import Any

import httpx
from fastapi import APIRouter, Body, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse

from .api_common import as_bool, as_float, as_int, ensure_dict
from .arena import ARENA, get_run, heuristic_baseline, history as arena_history, list_samples
from .config import get_paths
from .db import db, log_app, new_id, rows
from .downloads import DOWNLOADS, DownloadError, InsufficientSpace, safe_filename
from .gguf import GGUFError, inspect_gguf
from .llama import LLAMA, ModelError
from .llama_runtime import RUNTIME
from .models_catalog import CATALOG, RESOLVER, CatalogError, ResolveError, detect_hardware
from .util import utcnow

router = APIRouter()
_RUNTIME_TASK: dict[str, Any] = {"running": False, "kind": None, "result": None, "error": None, "started_at": None}
_RUNTIME_LOCK = threading.Lock()


# --------------------------------------------------------------------------- status / catalog
@router.get("/api/models/status")
def models_status() -> dict[str, Any]:
    st = LLAMA.status()
    st["downloads"] = {"tasks": DOWNLOADS.tasks(), "installed": DOWNLOADS.installed()}
    st["catalog_path"] = str(CATALOG.path)
    st["runtime_install"] = _RUNTIME_TASK
    return st


@router.get("/api/models/catalog")
def models_catalog() -> dict[str, Any]:
    raw = CATALOG.raw()
    return {"models": CATALOG.sorted_models(), "quant_default": raw.get("quant_default"), "notes": raw.get("notes"), "version": raw.get("version"), "path": str(CATALOG.path), "hardware": detect_hardware()}


@router.post("/api/models/catalog/reload")
def models_catalog_reload() -> dict[str, Any]:
    return {"catalog": CATALOG.reload_from_builtin()}


@router.patch("/api/models/catalog/{model_id}")
def models_catalog_update(model_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    patch = ensure_dict(payload)
    allowed = {"name", "search_query", "quant", "size_gb", "vram_gb", "ram_gb", "context_length", "thinking", "tools", "role", "priority", "notes", "license", "params_b", "tier", "download_url", "filename", "repo_id"}
    clean = {k: v for k, v in patch.items() if k in allowed}
    if not clean:
        raise HTTPException(400, "No editable fields supplied")
    return {"model": CATALOG.update(model_id, clean)}


@router.delete("/api/models/catalog/{model_id}")
def models_catalog_delete(model_id: str) -> dict[str, Any]:
    return {"removed": CATALOG.remove(model_id)}


@router.post("/api/models/resolve")
def models_resolve(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    cid = str(payload.get("catalog_id") or payload.get("id") or "")
    if not cid:
        raise HTTPException(400, "catalog_id is required")
    force = as_bool(payload.get("force", False))
    with db() as conn:
        custom = rows(conn, "SELECT * FROM downloaded_models WHERE catalog_id=? AND status='ready'", (cid,))
    # Custom catalog entries can carry a direct download_url instead of a search query.
    try:
        entry = CATALOG.resolve_builtin(cid)
    except CatalogError:
        entry = next((m for m in CATALOG.sorted_models() if m.get("id") == cid), None)
        if not entry:
            raise HTTPException(404, "Unknown catalog model")
    if entry.get("download_url"):
        info = _validate_gguf_url(str(entry["download_url"]), check_remote=False)
        resolved = {"repo_id": entry["id"], "filename": info.get("filename") or f"{cid}.gguf", "size_bytes": int(entry.get("size_bytes") or 0), "sha256": entry.get("sha256"),
                    "download_url": entry["download_url"], "resolved_at": utcnow(), "source": "custom-url"}
    else:
        resolved = RESOLVER.resolve(entry, force=force)
    return {"catalog_id": cid, "entry": entry, "resolved": resolved}


# --------------------------------------------------------------------------- downloads
@router.post("/api/models/download")
def models_download(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    cid = str(payload.get("catalog_id") or payload.get("id") or "")
    if not cid:
        raise HTTPException(400, "catalog_id is required")
    try:
        task = DOWNLOADS.start_catalog(cid, task_id=payload.get("task_id"))
    except CatalogError as exc:
        raise HTTPException(404, str(exc))
    except InsufficientSpace as exc:
        raise HTTPException(507, str(exc))
    except ResolveError as exc:
        raise HTTPException(502, f"Could not resolve the model on Hugging Face: {exc}")
    except DownloadError as exc:
        raise HTTPException(409, str(exc))
    return {"task": task}


@router.get("/api/models/downloads")
def models_downloads() -> dict[str, Any]:
    return {"tasks": DOWNLOADS.tasks(), "installed": DOWNLOADS.installed()}


@router.get("/api/models/downloads/{task_id}")
def models_download_task(task_id: str) -> dict[str, Any]:
    t = DOWNLOADS.task(task_id)
    if not t:
        raise HTTPException(404, "Download task not found")
    return {"task": t}


@router.post("/api/models/downloads/{task_id}/pause")
def models_download_pause(task_id: str) -> dict[str, Any]:
    return {"paused": DOWNLOADS.pause(task_id), "task": DOWNLOADS.task(task_id)}


@router.post("/api/models/downloads/{task_id}/cancel")
def models_download_cancel(task_id: str) -> dict[str, Any]:
    return {"cancelled": DOWNLOADS.cancel(task_id), "task": DOWNLOADS.task(task_id)}


@router.delete("/api/models/installed/{installed_id}")
def models_delete_installed(installed_id: str) -> dict[str, Any]:
    # Refuse to delete a GGUFs that is currently loaded; stop it first.
    try:
        inst = next((r for r in DOWNLOADS.installed() if r["id"] == installed_id), None)
        if inst:
            for slot, st in (LLAMA.status().get("slots") or {}).items():
                if st.get("effective_id") == inst.get("catalog_id") or st.get("configured_id") == inst.get("catalog_id"):
                    raise HTTPException(409, f"This model is configured for the {slot} slot. Switch that slot to another model first.")
    except HTTPException:
        raise
    except Exception:
        pass
    ok = DOWNLOADS.delete_installed(installed_id)
    return {"deleted": ok}


@router.post("/api/models/download-url")
def models_download_url(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    url = str(payload.get("url") or "").strip()
    info = _validate_gguf_url(url, check_remote=True)
    if not info["valid"]:
        raise HTTPException(400, "Invalid GGUF link: " + "; ".join(info["issues"]))
    name = str(payload.get("name") or "").strip() or re.sub(r"\.gguf$", "", info["filename"], flags=re.I)
    entry = CATALOG.add_custom({
        "id": "custom-" + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40], "name": name, "search_query": url, "download_url": info["download_url"],
        "filename": info["filename"], "size_bytes": info["size_bytes"], "sha256": info.get("sha256"), "quant": str(payload.get("quant") or "Q4_K_M"),
        "params_b": as_float(payload.get("params_b") or 3.0), "context_length": as_int(payload.get("context_length") or 8192), "thinking": as_bool(payload.get("thinking", False)),
        "tools": True, "role": "custom", "notes": f"Custom model added from {info.get('source') or 'link'}",
    })
    resolved = {"repo_id": entry["id"], "filename": info["filename"], "size_bytes": info["size_bytes"], "sha256": info.get("sha256"), "download_url": info["download_url"], "resolved_at": utcnow()}
    try:
        task = DOWNLOADS.start(entry, resolved)
    except InsufficientSpace as exc:
        raise HTTPException(507, str(exc))
    except DownloadError as exc:
        raise HTTPException(409, str(exc))
    return {"entry": entry, "validation": info, "task": task}


@router.post("/api/models/custom/validate")
def models_custom_validate(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    info = _validate_gguf_url(str(payload.get("url") or "").strip(), check_remote=True)
    return info


def _validate_gguf_url(url: str, *, check_remote: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {"valid": False, "issues": [], "normalized_url": url, "download_url": url, "filename": "", "size_bytes": 0, "sha256": None, "repo_id": None, "source": "direct"}
    if not url:
        out["issues"].append("URL is empty")
        return out
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        out["issues"].append("Not a valid URL")
        return out
    if u.scheme not in ("http", "https"):
        out["issues"].append("Only http(s) links are supported")
        return out
    host = (u.hostname or "").lower()
    path = urllib.parse.unquote(u.path)
    # Hugging Face link: /<owner>/<repo>/(blob|resolve)/<rev>/<file...>
    if host in ("huggingface.co", "www.huggingface.co", "hf.co"):
        m = re.match(r"^/([^/]+)/([^/]+)/(blob|resolve)/([^/]+)/(.+)$", path)
        if not m:
            out["issues"].append("Hugging Face links must look like https://huggingface.co/<owner>/<repo>/blob/main/<file>.gguf")
            return out
        owner, repo, _kind, rev, filename = m.groups()
        filename = filename.split("/")[-1]
        if not filename.lower().endswith(".gguf"):
            out["issues"].append("The linked file is not a .gguf file")
            return out
        repo_id = f"{owner}/{repo}"
        out.update({"repo_id": repo_id, "filename": filename, "source": "huggingface", "normalized_url": f"https://huggingface.co/{repo_id}/resolve/{rev}/{filename}"})
        out["download_url"] = f"https://huggingface.co/{repo_id}/resolve/{rev}/{filename}?download=true"
        if not check_remote:
            out["valid"] = True
            return out
        # Verify the file exists on the HF hub and get its LFS size + sha256 from the tree API.
        try:
            api = f"https://huggingface.co/api/models/{repo_id}/tree/{rev}"
            tree_url = api + "/" + "/".join(f"{owner}" if False else f"{owner}/{repo}/{rev}/{p}" for p in [])  # noqa: F841
            full_path = m.group(5)
            dirname = "/".join(full_path.split("/")[:-1])
            api_url = f"https://huggingface.co/api/models/{repo_id}/tree/{rev}" + (f"/{urllib.parse.quote(dirname)}" if dirname else "")
            r = httpx.get(api_url, timeout=20, follow_redirects=True)
            if r.status_code >= 400:
                out["issues"].append(f"Hugging Face API returned HTTP {r.status_code} for {repo_id}")
                return out
            items = r.json() if isinstance(r.json(), list) else []
            item = next((x for x in items if x.get("path") == full_path), None)
            if not item:
                out["issues"].append(f"File '{full_path}' was not found in {repo_id}@{rev}")
                return out
            if item.get("type") != "file":
                out["issues"].append("The link does not point to a file")
                return out
            lfs = item.get("lfs") or {}
            out["size_bytes"] = int(lfs.get("size") or item.get("size") or 0)
            sha = lfs.get("oid") or item.get("oid")
            out["sha256"] = sha if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha) else None
            if out["size_bytes"] <= 0:
                out["issues"].append("The file appears to be empty")
                return out
            if not lfs and out["size_bytes"] < 1024 * 1024:
                out["issues"].append("The file is too small to be a model")
                return out
            out["valid"] = True
            return out
        except Exception as exc:
            out["issues"].append(f"Could not verify the file on Hugging Face: {type(exc).__name__}: {str(exc)[:120]}")
            return out
    # Direct link: must end in .gguf and serve the GGUF magic bytes.
    filename = path.rstrip("/").split("/")[-1]
    if not filename.lower().endswith(".gguf"):
        out["issues"].append("Direct links must point to a .gguf file")
        return out
    out["filename"] = filename
    if not check_remote:
        out["valid"] = True
        return out
    try:
        with httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0), follow_redirects=True, headers={"User-Agent": "ColdPilot/1.0"}) as client:
            with client.stream("GET", url, headers={"Range": "bytes=0-3"}) as r:
                if r.status_code >= 400:
                    out["issues"].append(f"Link returned HTTP {r.status_code}")
                    return out
                head = b""
                for chunk in r.iter_bytes():
                    head += chunk
                    if len(head) >= 4:
                        break
                if head[:4] != b"GGUF":
                    # Some servers ignore Range and send the whole file; only read a small prefix.
                    out["issues"].append("The URL does not serve a GGUF file (magic bytes do not match)")
                    return out
                cr = r.headers.get("content-range") or ""
                cm = re.search(r"/(\d+)$", cr)
                if cm:
                    out["size_bytes"] = int(cm.group(1))
                elif r.headers.get("content-length") and r.status_code == 200:
                    out["size_bytes"] = int(r.headers["content-length"])
        out["valid"] = True
    except Exception as exc:
        out["issues"].append(f"Could not reach the link: {type(exc).__name__}: {str(exc)[:120]}")
    return out


@router.post("/api/models/custom/local")
async def models_custom_local(file: UploadFile = File(...), name: str = Form(""), params_b: str = Form(""), context_length: str = Form(""), test_prompt: str = Form("")) -> dict[str, Any]:
    """Upload a local .gguf (or point at one inside the data folder), validate it and register it as a custom model."""
    p = get_paths()
    orig = safe_filename(file.filename or "model.gguf")
    if not orig.lower().endswith(".gguf"):
        raise HTTPException(400, "Only .gguf files can be imported")
    up = p.tmp / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    tmp_path = up / f"{new_id('up')}-{orig}"
    size = 0
    try:
        with open(tmp_path, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > 64 * 1024 ** 3:
                    raise HTTPException(413, "File is larger than 64 GB")
                out.write(chunk)
    except HTTPException:
        tmp_path.unlink(missing_ok=True)
        raise
    try:
        return _register_local_gguf(tmp_path, original_name=orig, name=(name or "").strip(), params_b=float(params_b) if params_b else None, context_length=int(context_length) if context_length else None, test_prompt=test_prompt.strip(), move=True)
    except GGUFError as exc:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(400, f"Invalid GGUF file: {exc}")
    except HTTPException:
        tmp_path.unlink(missing_ok=True)
        raise


@router.post("/api/models/custom/local-path")
def models_custom_local_path(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Register an existing .gguf file that the user already placed inside the ColdPilot data folder."""
    payload = ensure_dict(payload)
    raw = str(payload.get("path") or "").strip()
    if not raw:
        raise HTTPException(400, "path is required (relative to the data folder, e.g. downloads/my-model.gguf)")
    try:
        src = p_join_inside(raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not src.exists() or not src.is_file():
        raise HTTPException(404, "File not found inside the ColdPilot data folder")
    if src.suffix.lower() != ".gguf":
        raise HTTPException(400, "Only .gguf files can be imported")
    try:
        return _register_local_gguf(src, original_name=src.name, name=str(payload.get("name") or "").strip(), params_b=float(payload["params_b"]) if payload.get("params_b") else None,
                                    context_length=int(payload["context_length"]) if payload.get("context_length") else None, test_prompt=str(payload.get("test_prompt") or "").strip(), move=False)
    except GGUFError as exc:
        raise HTTPException(400, f"Invalid GGUF file: {exc}")


def p_join_inside(rel: str):
    from .config import get_paths as gp

    paths = gp()
    return paths.safe(*rel.replace("\\", "/").split("/"))


def _register_local_gguf(src, *, original_name: str, name: str = "", params_b: float | None = None, context_length: int | None = None, test_prompt: str = "", move: bool = True) -> dict[str, Any]:
    p = get_paths()
    info = inspect_gguf(src)
    gguf_dir = p.gguf
    gguf_dir.mkdir(parents=True, exist_ok=True)
    dest = gguf_dir / original_name
    if dest.exists() and dest.resolve() != src.resolve():
        stem, ext = os.path.splitext(original_name)
        dest = gguf_dir / f"{stem}-{new_id('c')[:6]}{ext}"
    if dest.resolve() != src.resolve():
        shutil.move(str(src), str(dest))
    size = dest.stat().st_size
    h = hashlib.sha256()
    with open(dest, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    sha = h.hexdigest()
    display = name or info.get("name") or os.path.splitext(original_name)[0]
    pb = params_b or _infer_params_from_info(info, display, size)
    entry = CATALOG.add_custom({
        "id": "custom-" + re.sub(r"[^a-z0-9]+", "-", display.lower()).strip("-")[:40], "name": display[:80], "search_query": "", "download_url": "",
        "filename": dest.name, "size_bytes": size, "sha256": sha, "params_b": pb, "quant": str(info.get("quantization") or info.get("file_type") or "Q4_K_M"),
        "context_length": context_length or int(info.get("context_length") or 8192), "thinking": False, "tools": True, "role": "custom",
        "notes": f"Imported local GGUF: {original_name} (validated: {info.get('tensor_count') or '?'} tensors, arch {info.get('architecture') or '?'})",
    })
    row = {"id": f"custom:{entry['id']}", "catalog_id": entry["id"], "name": entry["name"], "path": str(dest), "size_bytes": size, "sha256": sha, "status": "ready",
           "source_url": "local", "meta": {**entry, "gguf": info}}
    DOWNLOADS.record_installed(row)
    out: dict[str, Any] = {"ok": True, "entry": entry, "installed": row, "gguf": info, "test": None}
    if test_prompt:
        # Testing is an independent step: a missing llama runtime or load failure does not invalidate the import.
        try:
            out["test"] = LLAMA.test_model(str(dest), test_prompt)
        except Exception as exc:
            out["test"] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:240]}"}
    log_app("INFO", "models", "Local GGUF validated and registered", {"id": entry["id"], "size": size, "arch": info.get("architecture")})
    return out


def _infer_params_from_info(info: dict[str, Any], name: str, size: int) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)\s*[bB]\b", name.replace("_", " ").replace("-", " "))
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass
    # Rough estimate from file size assuming ~0.6 GB per billion params at Q4_K_M.
    return round(max(0.3, (size / (1024 ** 3)) / 0.62), 2)


# --------------------------------------------------------------------------- runtime
@router.post("/api/models/runtime/install")
def runtime_install(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    kind = str(payload.get("kind") or ("cuda" if detect_hardware().get("cuda_available") else "cpu"))
    if kind not in ("cuda", "cpu"):
        raise HTTPException(400, "kind must be 'cuda' or 'cpu'")
    if not _RUNTIME_LOCK.acquire(blocking=False):
        return {"started": False, "state": _RUNTIME_TASK}

    def worker() -> None:
        try:
            res = RUNTIME.install(kind)
            _RUNTIME_TASK.update({"result": res, "error": None})
            log_app("INFO", "models", "llama.cpp runtime installed", {"kind": kind, "path": res.get("path")})
        except Exception as exc:
            _RUNTIME_TASK.update({"error": f"{type(exc).__name__}: {str(exc)[:300]}"})
            log_app("WARNING", "models", "llama.cpp runtime install failed", {"kind": kind, "error": str(exc)[:200]})
        finally:
            _RUNTIME_TASK["running"] = False
            try:
                _RUNTIME_LOCK.release()
            except RuntimeError:
                pass

    _RUNTIME_TASK.update({"running": True, "kind": kind, "result": None, "error": None, "started_at": utcnow()})
    threading.Thread(target=worker, name="runtime-install", daemon=True).start()
    return {"started": True, "state": _RUNTIME_TASK}


@router.get("/api/models/runtime/status")
def runtime_status() -> dict[str, Any]:
    return {"runtime": RUNTIME.status(), "install": _RUNTIME_TASK}


# --------------------------------------------------------------------------- test / switch / slots
@router.post("/api/models/test")
def models_test(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    prompt = str(payload.get("prompt") or "Reply with the single word: ready").strip()[:600] or "Reply with the single word: ready"
    path = None
    if payload.get("model_path"):
        from .config import get_paths as gp

        try:
            path = gp().assert_inside(str(payload["model_path"]))
        except Exception:
            raise HTTPException(400, "model_path must be inside the ColdPilot data folder")
    elif payload.get("catalog_id"):
        inst = DOWNLOADS.installed_for(str(payload["catalog_id"]))
        if not inst:
            raise HTTPException(404, "Model is not installed")
        path = inst["path"]
    else:
        raise HTTPException(400, "Provide catalog_id or model_path")
    if not os.path.exists(str(path)):
        raise HTTPException(404, "Model file not found")
    try:
        res = LLAMA.test_model(str(path), prompt)
    except ModelError as exc:
        raise HTTPException(503, str(exc))
    except Exception as exc:
        raise HTTPException(500, f"Test failed: {type(exc).__name__}: {str(exc)[:240]}")
    return {"ok": True, "test": res, "model_path": str(path), "prompt": prompt}


@router.post("/api/models/switch")
def models_switch(payload: dict[str, Any]) -> dict[str, Any]:
    payload = ensure_dict(payload)
    slot = str(payload.get("slot") or "assistant")
    model_id = str(payload.get("model_id") or payload.get("model") or "")
    if not model_id:
        raise HTTPException(400, "model_id is required")
    try:
        res = LLAMA.switch_active(slot, model_id)
    except ModelError as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"result": res, "status": LLAMA.status()}


@router.post("/api/models/unload")
def models_unload() -> dict[str, Any]:
    LLAMA.stop_all()
    return {"status": LLAMA.status()}


# --------------------------------------------------------------------------- arena
@router.get("/api/arena/samples")
def arena_samples() -> dict[str, Any]:
    return list_samples()


@router.get("/api/arena/status")
def arena_status() -> dict[str, Any]:
    st = ARENA.status()
    st["history"] = arena_history(10)
    st["latest"] = get_run(None)
    st["baseline"] = heuristic_baseline(0)
    return st


@router.post("/api/arena/run")
def arena_run(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    model_ids = payload.get("model_ids") or payload.get("models") or []
    if not isinstance(model_ids, list) or not model_ids:
        raise HTTPException(400, "model_ids must be a non-empty list of downloaded model ids")
    thinking = payload.get("thinking")
    try:
        st = ARENA.start([str(m) for m in model_ids], sample_size=as_int(payload.get("sample_size") or 0), thinking=(as_bool(thinking) if thinking is not None else None))
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return st


@router.get("/api/arena/history")
def arena_history_get(limit: int = 20) -> dict[str, Any]:
    return {"runs": arena_history(limit)}


@router.get("/api/arena/runs/{run_id}")
def arena_run_get(run_id: str) -> dict[str, Any]:
    r = get_run(run_id)
    if not r:
        raise HTTPException(404, "Arena run not found")
    return {"run": r}
