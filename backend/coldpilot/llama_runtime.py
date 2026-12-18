"""Manage the bundled llama.cpp runtime binaries (inside <root>/bin).

The runtime is downloaded on demand from the official llama.cpp GitHub release
that is current at install time.  Nothing is written outside the ColdPilot root.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import zipfile
from pathlib import Path
from typing import Any

import httpx

from .config import get_paths
from .downloads import DownloadError, check_space
from .util import read_json, utcnow, write_json

RELEASE_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest"


class RuntimeManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._installing: str | None = None

    @property
    def state_path(self) -> Path:
        return get_paths().bin / "runtime.json"

    def binary_path(self, kind: str) -> Path | None:
        """kind: 'cuda' or 'cpu'. Returns an existing llama-server binary."""
        p = get_paths()
        env_override = os.environ.get("COLD_PILOT_LLAMA_BIN")
        if env_override:
            cand = Path(env_override)
            if cand.exists():
                return cand
        candidates = []
        if kind == "cuda":
            candidates += [p.bin / "llama-cuda" / "llama-server.exe", p.bin / "llama-server-cuda.exe"]
        else:
            candidates += [p.bin / "llama-cpu" / "llama-server.exe", p.bin / "llama-server-cpu.exe", p.bin / "llama-server.exe"]
        for c in candidates:
            if c.exists():
                return c
        # A single generic executable in bin/ can serve either kind.
        generic = p.bin / "llama-server.exe"
        return generic if generic.exists() else None

    def status(self) -> dict[str, Any]:
        state = read_json(self.state_path, {}) or {}
        return {
            "cuda": {"installed": self.binary_path("cuda") is not None, "path": str(self.binary_path("cuda") or "")},
            "cpu": {"installed": self.binary_path("cpu") is not None, "path": str(self.binary_path("cpu") or "")},
            "installing": self._installing,
            "state": state,
        }

    def _release(self, client: httpx.Client) -> dict[str, Any]:
        headers = {"User-Agent": "ColdPilot/1.0", "Accept": "application/vnd.github+json"}
        resp = client.get(RELEASE_API, headers=headers)
        resp.raise_for_status()
        release = resp.json()
        if not any(self.pick_asset(release.get("assets", []), kind) for kind in ("cpu", "cuda")):
            resp = client.get(RELEASE_API.removesuffix("/latest"), params={"per_page": 10}, headers=headers)
            resp.raise_for_status()
            for candidate in resp.json():
                if self.pick_asset(candidate.get("assets", []), "cpu"):
                    return candidate
        return release

    @staticmethod
    def pick_asset(assets: list[dict[str, Any]], kind: str) -> dict[str, Any] | None:
        """Pick the Windows x64 llama-server archive for the requested backend."""
        for a in assets:
            name = str(a.get("name", "")).lower()
            if "x64" not in name:
                continue
            if name.endswith(".zip") and all((n in name) for n in (["win"] + (["cuda"] if kind == "cuda" else ["cpu"]))):
                if "cudart" in name or "runtime" in name:
                    continue
                return a
        return None

    @staticmethod
    def pick_cudart(assets: list[dict[str, Any]], main_name: str) -> dict[str, Any] | None:
        if "cuda" not in main_name.lower():
            return None
        ver = ""
        low = main_name.lower()
        if "cuda-" in low:
            ver = low.split("cuda-", 1)[1].split("-", 1)[0]  # e.g. 12.4
        for a in assets:
            name = str(a.get("name", "")).lower()
            if "cudart" in name and "win" in name and "x64" in name and name.endswith(".zip"):
                if not ver or ver in name:
                    return a
        return None

    def _download_to(self, client: httpx.Client, url: str, dest: Path, expected_size: int = 0, digest: str = "") -> Path:
        part = dest.with_suffix(dest.suffix + ".part")
        existing = part.stat().st_size if part.exists() else 0
        check_space(max(0, expected_size - existing) if expected_size else 512 * 1024 * 1024, dest.parent)
        headers = {"User-Agent": "ColdPilot/1.0", "Range": f"bytes={existing}-"} if existing else {"User-Agent": "ColdPilot/1.0"}
        with client.stream("GET", url, headers=headers, follow_redirects=True, timeout=httpx.Timeout(120, connect=30)) as resp:
            resp.raise_for_status()
            mode = "ab" if existing and resp.status_code == 206 else "wb"
            if mode == "wb":
                existing = 0
            with open(part, mode) as fh:
                for chunk in resp.iter_bytes(256 * 1024):
                    fh.write(chunk)
        if expected_size and part.stat().st_size != expected_size:
            raise DownloadError("Incomplete runtime download")
        if digest:
            with part.open("rb") as archive:
                if "sha256:" + hashlib.file_digest(archive, "sha256").hexdigest() != digest:
                    part.unlink(missing_ok=True)
                    raise DownloadError("Runtime checksum mismatch")
        os.replace(part, dest)
        return dest

    @staticmethod
    def _extract_runtime(zip_path: Path, target_dir: Path, *, libraries=False) -> list[str]:
        if not zip_path.exists() or not zipfile.is_zipfile(zip_path):
            raise DownloadError("Runtime archive is not a valid zip file")
        target_dir.mkdir(parents=True, exist_ok=True)
        extracted: list[str] = []
        allowed = {".exe", ".dll"}
        with zipfile.ZipFile(zip_path) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                name = os.path.basename(member.filename)
                if not name or Path(name).suffix.lower() not in allowed:
                    continue
                # Flatten DLLs next to llama-server.exe (matches llama.cpp's own zip layout closely).
                dest = (target_dir / name).resolve()
                if not dest.is_relative_to(target_dir.resolve()):
                    continue
                with zf.open(member) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
                extracted.append(name)
        if not libraries and "llama-server.exe" not in [n.lower() for n in extracted]:
            raise DownloadError("Runtime archive did not contain llama-server.exe")
        return extracted

    def install(self, kind: str = "cuda", client: httpx.Client | None = None) -> dict[str, Any]:
        if kind not in ("cuda", "cpu"):
            raise ValueError("kind must be 'cuda' or 'cpu'")
        with self._lock:
            if self._installing:
                raise DownloadError(f"Already installing runtime: {self._installing}")
            self._installing = kind
        p = get_paths()
        own = client is None
        c = client or httpx.Client(timeout=httpx.Timeout(120, connect=30), follow_redirects=True)
        try:
            release = self._release(c)
            assets = release.get("assets") or []
            asset = self.pick_asset(assets, kind)
            if not asset:
                raise DownloadError(f"No Windows {kind} llama-server archive in the latest llama.cpp release")
            download_dir = p.downloads / "runtime"
            download_dir.mkdir(parents=True, exist_ok=True)
            main_zip = self._download_to(c, asset["browser_download_url"], download_dir / asset["name"], int(asset.get("size") or 0), asset.get("digest"))
            target_dir = p.bin / ("llama-cuda" if kind == "cuda" else "llama-cpu")
            files = self._extract_runtime(main_zip, target_dir)
            cudart = self.pick_cudart(assets, asset["name"])
            if cudart:
                czip = self._download_to(c, cudart["browser_download_url"], download_dir / cudart["name"], int(cudart.get("size") or 0), cudart.get("digest"))
                files += [f for f in self._extract_runtime(czip, target_dir, libraries=True) if f not in files]
            state = read_json(self.state_path, {}) or {}
            state[kind] = {"installed_at": utcnow(), "tag": release.get("tag_name"), "assets": [asset["name"]] + ([cudart["name"]] if cudart else []), "files": files}
            write_json(self.state_path, state)
            return {"kind": kind, "tag": release.get("tag_name"), "files": files, "path": str(target_dir / "llama-server.exe")}
        finally:
            if own:
                c.close()
            with self._lock:
                self._installing = None


RUNTIME = RuntimeManager()


