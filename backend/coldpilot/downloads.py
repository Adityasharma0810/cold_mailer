"""Resumable model download manager + offline bundle import."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx

from .config import get_paths
from .db import db, log_app, new_id
from .gguf import GGUFError, inspect_gguf
from .models_catalog import CATALOG, RESOLVER
from .util import utcnow

MIN_FREE_MARGIN = 256 * 1024 * 1024  # keep at least 256 MB free after a download
CHUNK = 256 * 1024


class DownloadError(Exception):
    pass


class InsufficientSpace(DownloadError):
    pass


def safe_filename(name: str) -> str:
    base = os.path.basename(str(name).replace("\\", "/"))
    cleaned = "".join(c for c in base if c.isalnum() or c in "._-+() ").strip(" .")
    if not cleaned.lower().endswith(".gguf"):
        raise DownloadError("Only .gguf files are allowed")
    if not cleaned or cleaned.startswith("."):
        raise DownloadError("Invalid filename")
    return cleaned


def free_bytes(path: Path | None = None) -> int:
    p = path or get_paths().root
    return shutil.disk_usage(str(p)).free


def check_space(needed_bytes: int, path: Path | None = None) -> None:
    free = free_bytes(path)
    if needed_bytes + MIN_FREE_MARGIN > free:
        raise InsufficientSpace(
            f"Not enough free disk space: need {needed_bytes / 1e9:.2f} GB (+ 0.25 GB margin), "
            f"only {free / 1e9:.2f} GB free on {get_paths().root}"
        )


class DownloadManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._events: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._clients: dict[str, httpx.Client] = {}
        self._test_client: httpx.Client | None = None  # injectable for tests

    # ---- persistence helpers ----------------------------------------
    def installed(self) -> list[dict[str, Any]]:
        with db() as conn:
            rows = conn.execute("SELECT * FROM downloaded_models ORDER BY installed_at DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["meta"] = json.loads(d.get("meta") or "{}")
            except ValueError:
                d["meta"] = {}
            out.append(d)
        return out

    def installed_for(self, catalog_id: str) -> dict[str, Any] | None:
        for r in self.installed():
            if r["catalog_id"] == catalog_id and r["status"] == "ready":
                return r
        return None

    def _record_installed(self, row: dict[str, Any]) -> None:
        with db() as conn:
            conn.execute(
                "INSERT INTO downloaded_models(id, catalog_id, name, path, size_bytes, sha256, status, source_url, meta, installed_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET catalog_id=excluded.catalog_id, name=excluded.name, path=excluded.path, "
                "size_bytes=excluded.size_bytes, sha256=excluded.sha256, status=excluded.status, source_url=excluded.source_url, meta=excluded.meta, installed_at=excluded.installed_at",
                (row["id"], row.get("catalog_id"), row["name"], row["path"], int(row.get("size_bytes") or 0), row.get("sha256"),
                 row.get("status", "ready"), row.get("source_url"), json.dumps(row.get("meta") or {}), utcnow()),
            )

    def record_installed(self, row: dict[str, Any]) -> None:
        self._record_installed(row)

    # ---- task views ---------------------------------------------------
    def _public(self, task: dict[str, Any]) -> dict[str, Any]:
        t = {k: v for k, v in task.items() if not k.startswith("_")}
        if t.get("total_bytes") and t.get("downloaded_bytes") is not None:
            t["progress"] = min(1.0, round(t["downloaded_bytes"] / max(1, t["total_bytes"]), 4))
        return t

    def tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public(t) for t in self._tasks.values()]

    def task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            t = self._tasks.get(task_id)
            return self._public(t) if t else None

    def _update(self, task_id: str, **fields: Any) -> None:
        with self._lock:
            if task_id in self._tasks:
                self._tasks[task_id].update(fields)

    # ---- public API ---------------------------------------------------
    def estimate(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Resolve size/free space before a download; returns sizes even when it will not fit."""
        resolved = RESOLVER.resolve(entry)
        size = int(resolved.get("size_bytes") or 0)
        free = free_bytes()
        return {
            "catalog_id": entry.get("id"), "name": entry.get("name"), **resolved,
            "size_bytes": size, "free_bytes": free, "fits": size + MIN_FREE_MARGIN <= free,
            "margin_bytes": MIN_FREE_MARGIN,
        }

    def start_catalog(self, catalog_id: str, task_id: str | None = None) -> dict[str, Any]:
        entry = CATALOG.resolve_builtin(catalog_id)
        resolved = RESOLVER.resolve(entry)
        return self.start(entry, resolved, task_id=task_id)

    def start(self, entry: dict[str, Any], resolved: dict[str, Any], task_id: str | None = None) -> dict[str, Any]:
        catalog_id = entry["id"]
        filename = safe_filename(resolved.get("filename") or os.path.basename(str(resolved.get("file_path") or "")))
        dest_dir = get_paths().gguf
        dest = dest_dir / filename
        part = dest_dir / (filename + ".part")
        total = int(resolved.get("size_bytes") or 0)
        # Disk-space check covers only bytes still missing.
        existing = part.stat().st_size if part.exists() else 0
        if existing > total > 0:
            existing = 0
        check_space(max(0, total - existing) if total else 3 * 1024 ** 3, dest_dir)
        if dest.exists() and total and dest.stat().st_size == total:
            row = {"id": resolved.get("repo_id", catalog_id) + ":" + filename, "catalog_id": catalog_id, "name": entry.get("name", filename),
                   "path": str(dest), "size_bytes": dest.stat().st_size, "sha256": resolved.get("sha256"),
                   "status": "ready", "source_url": resolved.get("download_url"), "meta": {**entry, "resolved": resolved}}
            self._record_installed(row)
            tid = task_id or new_id("dl")
            with self._lock:
                self._tasks[tid] = {**row, "task_id": tid, "downloaded_bytes": dest.stat().st_size, "total_bytes": dest.stat().st_size,
                                    "status": "completed", "error": None, "speed_bps": 0.0, "eta_s": 0, "dest": str(dest)}
            return self.task(tid)  # type: ignore[return-value]

        tid = task_id or new_id("dl")
        with self._lock:
            existing_task = self._tasks.get(tid)
            if existing_task and existing_task["status"] in ("queued", "downloading", "verifying"):
                return self._public(existing_task)
            stop = threading.Event()
            self._events[tid] = stop
            self._tasks[tid] = {
                "task_id": tid, "catalog_id": catalog_id, "name": entry.get("name", filename), "filename": filename,
                "dest": str(dest), "part": str(part), "url": resolved.get("download_url"), "source_url": resolved.get("page_url"),
                "size_bytes": total, "total_bytes": total, "downloaded_bytes": existing, "sha256": resolved.get("sha256"),
                "status": "downloading", "error": None, "speed_bps": 0.0, "eta_s": 0, "created_at": utcnow(),
                "_entry": entry, "_resolved": resolved,
            }
        th = threading.Thread(target=self._worker, args=(tid, entry, resolved, dest, part), daemon=True, name=f"download-{tid}")
        with self._lock:
            self._threads[tid] = th
        th.start()
        return self.task(tid)  # type: ignore[return-value]

    def download_url(self, entry: dict[str, Any], url: str, resolved: dict[str, Any] | None = None) -> dict[str, Any]:
        """Download a custom GGUF from a direct/Hugging Face URL."""
        filename = safe_filename((resolved or {}).get("filename") or url.split("?")[0].rstrip("/").split("/")[-1])
        res = dict(resolved or {})
        res.setdefault("filename", filename)
        res.setdefault("download_url", url)
        res.setdefault("size_bytes", 0)
        res.setdefault("sha256", None)
        return self.start(entry, res)

    def pause(self, task_id: str) -> bool:
        with self._lock:
            ev = self._events.get(task_id)
            if ev and task_id in self._tasks and self._tasks[task_id]["status"] in ("queued", "downloading"):
                ev.set()
                return True
        return False

    def cancel(self, task_id: str, delete_partial: bool = True) -> bool:
        with self._lock:
            t = self._tasks.get(task_id)
            ev = self._events.get(task_id)
            client = self._clients.get(task_id)
        if not t:
            return False
        if ev:
            ev.set()
            t["_cancelled"] = True
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        th = self._threads.get(task_id)
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=3)
        with self._lock:
            t = self._tasks.get(task_id)
            if t:
                t["status"] = "cancelled"
                t.pop("_cancelled", None)
        if delete_partial:
            try:
                part = Path(t.get("part") or (t["dest"] + ".part"))
                if part.exists():
                    part.unlink()
            except OSError:
                pass
        return True

    # ---- worker -------------------------------------------------------
    def _make_client(self) -> httpx.Client:
        if self._test_client is not None:
            return self._test_client
        return httpx.Client(follow_redirects=True, timeout=httpx.Timeout(connect=30, read=120, write=60, pool=30))

    def _worker(self, tid: str, entry: dict[str, Any], resolved: dict[str, Any], dest: Path, part: Path) -> None:
        stop = self._events[tid]
        client = None
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            existing = part.stat().st_size if part.exists() else 0
            headers = {"User-Agent": "ColdPilot/1.0 (resumable model download)"}
            if existing:
                headers["Range"] = f"bytes={existing}-"
            client = self._make_client()
            with self._lock:
                self._clients[tid] = client
            with client.stream("GET", resolved["download_url"], headers=headers) as resp:
                if resp.status_code == 416 and existing:
                    # Part file may already be complete.
                    total = existing
                    downloaded = existing
                else:
                    resp.raise_for_status()
                    if resp.status_code != 206 or not existing:
                        existing = 0
                        downloaded = 0
                    else:
                        downloaded = existing
                    total = 0
                    cr = resp.headers.get("content-range")
                    if cr and "/" in cr:
                        try:
                            total = int(cr.rsplit("/", 1)[1])
                        except ValueError:
                            total = 0
                    if not total:
                        try:
                            total = int(resp.headers.get("content-length") or 0) + downloaded
                        except ValueError:
                            total = int(resolved.get("size_bytes") or 0)
                    if total:
                        check_space(max(0, total - downloaded), dest.parent)
                    self._update(tid, total_bytes=total or int(resolved.get("size_bytes") or 0), downloaded_bytes=downloaded)
                    mode = "ab" if existing and resp.status_code == 206 else "wb"
                    t_last = time.perf_counter()
                    b_last = downloaded
                    with open(part, mode) as fh:
                        for chunk in resp.iter_bytes(CHUNK):
                            if stop.is_set():
                                fh.flush()
                                if getattr(self._tasks.get(tid), "_cancelled", False):
                                    break
                                self._update(tid, status="paused", speed_bps=0.0, eta_s=0, downloaded_bytes=downloaded)
                                return
                            if not chunk:
                                continue
                            fh.write(chunk)
                            downloaded += len(chunk)
                            now = time.perf_counter()
                            if now - t_last >= 0.5:
                                speed = (downloaded - b_last) / max(1e-6, now - t_last)
                                eta = int((total - downloaded) / speed) if speed > 0 and total else 0
                                self._update(tid, downloaded_bytes=downloaded, speed_bps=round(speed, 1), eta_s=eta,
                                             total_bytes=total or int(resolved.get("size_bytes") or 0))
                                t_last, b_last = now, downloaded
                        if stop.is_set() and getattr(self._tasks.get(tid), "_cancelled", False):
                            return
            final_size = part.stat().st_size
            self._update(tid, status="verifying", downloaded_bytes=final_size, total_bytes=final_size or total, speed_bps=0.0, eta_s=0)
            expected_sha = (resolved.get("sha256") or "").lower()
            actual_sha = self._sha256(part)
            if expected_sha and actual_sha != expected_sha:
                self._update(tid, status="error", error=f"Checksum mismatch: expected {expected_sha[:12]}…, got {actual_sha[:12]}…", sha256=actual_sha)
                log_app("ERROR", "downloads", "Checksum mismatch", {"task": tid, "catalog_id": entry.get("id")})
                return
            if final_size <= 0:
                self._update(tid, status="error", error="Downloaded file is empty")
                return
            os.replace(part, dest)
            row = {
                "id": f"{resolved.get('repo_id') or entry.get('id')}:{dest.name}", "catalog_id": entry.get("id"),
                "name": entry.get("name", dest.stem), "path": str(dest), "size_bytes": final_size,
                "sha256": actual_sha, "status": "ready", "source_url": resolved.get("download_url"),
                "meta": {**{k: entry.get(k) for k in ("id", "name", "tier", "quant", "license", "context_length", "params_b", "search_query", "custom") if k in entry}, "resolved": resolved, "installed_at": utcnow()},
            }
            self._record_installed(row)
            self._update(tid, status="completed", downloaded_bytes=final_size, total_bytes=final_size, sha256=actual_sha, eta_s=0, error=None, installed_at=utcnow())
            log_app("INFO", "downloads", "Model downloaded", {"task": tid, "model": entry.get("name"), "bytes": final_size})
        except InsufficientSpace as exc:
            self._update(tid, status="error", error=str(exc))
        except Exception as exc:
            if stop.is_set():
                with self._lock:
                    t = self._tasks.get(tid)
                    if t and t["status"] not in ("paused", "cancelled"):
                        t["status"] = "cancelled" if getattr(t, "_cancelled", False) else "paused"
            else:
                self._update(tid, status="error", error=f"{type(exc).__name__}: {exc}")
                log_app("ERROR", "downloads", "Download failed", {"task": tid, "error": str(exc)})
        finally:
            with self._lock:
                self._clients.pop(tid, None)
            if self._test_client is None and client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    @staticmethod
    def _sha256(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(block)
        return h.hexdigest()

    # ---- deletion / offline import -------------------------------------
    def delete_installed(self, installed_id: str) -> bool:
        with db() as conn:
            row = conn.execute("SELECT * FROM downloaded_models WHERE id=?", (installed_id,)).fetchone()
            if not row:
                return False
            path = Path(row["path"])
            # Only delete files inside the models/gguf folder.
            gguf = get_paths().gguf.resolve()
            try:
                if path.resolve().is_relative_to(gguf) and path.exists():
                    path.unlink()
            except OSError:
                pass
            conn.execute("DELETE FROM downloaded_models WHERE id=?", (installed_id,))
        return True

    def import_offline_bundle(self, bundle_path: str | Path, cleanup: bool = True) -> dict[str, Any]:
        """Import GGUF files from a .zip, a .gguf, or a directory inside the root."""
        p = get_paths().assert_inside(Path(bundle_path))
        if not p.exists():
            raise DownloadError("Offline bundle not found")
        gguf_dir = get_paths().gguf
        imported: list[dict[str, Any]] = []
        tmp_dir = get_paths().tmp / f"import-{new_id()}"
        try:
            if p.is_file() and p.suffix.lower() == ".gguf":
                files = [p]
            elif p.is_file() and p.suffix.lower() == ".zip":
                tmp_dir.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(p) as zf:
                    for member in zf.infolist():
                        if member.is_dir():
                            continue
                        # zip-slip protection
                        target = (tmp_dir / member.filename).resolve()
                        if not target.is_relative_to(tmp_dir.resolve()):
                            raise DownloadError("Unsafe path in offline bundle")
                        if target.suffix.lower() != ".gguf" and target.name != "manifest.json":
                            continue
                        zf.extract(member, tmp_dir)
                files = sorted(tmp_dir.rglob("*.gguf")) + sorted(tmp_dir.rglob("*.GGUF"))
            elif p.is_dir():
                files = sorted(list(p.rglob("*.gguf")) + list(p.rglob("*.GGUF")))
            else:
                raise DownloadError("Bundle must be a .zip, .gguf or folder")
            if not files:
                raise DownloadError("No .gguf files found in the offline bundle")
            manifest = self._find_manifest(p if p.is_dir() else (tmp_dir if p.suffix.lower() == ".zip" else p.parent))
            for src in files:
                check_space(src.stat().st_size)
                info = inspect_gguf(src)
                name = safe_filename(src.name)
                dest = gguf_dir / name
                if not src.resolve().is_relative_to(gguf_dir.resolve()) or src.resolve() != dest.resolve():
                    shutil.copy2(src, dest)
                sha = self._sha256(dest)
                meta = {"source": "offline-bundle", **info}
                row = {"id": f"offline:{name}", "catalog_id": f"offline-{Path(name).stem}", "name": info.get("name") or Path(name).stem,
                       "path": str(dest), "size_bytes": dest.stat().st_size, "sha256": sha, "status": "ready",
                       "source_url": "offline-bundle", "meta": meta}
                self._record_installed(row)
                imported.append(row)
            return {"imported": imported, "count": len(imported), "manifest": manifest}
        finally:
            if cleanup and tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def _find_manifest(base: Path) -> dict[str, Any] | None:
        if base.is_file():
            base = base.parent
        for candidate in (base / "manifest.json", base / "coldpilot-bundle.json"):
            if candidate.exists() and candidate.is_file():
                try:
                    return json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return None
        return None


DOWNLOADS = DownloadManager()
