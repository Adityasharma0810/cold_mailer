"""Single-folder enforcement and runtime paths.

Everything ColdPilot creates at runtime must live below one root directory.
``bootstrap()`` is called once at process start (and by tests) before any
model, browser, temp or cache library is imported.  It rewrites every
well-known cache/temp environment variable to a subfolder of the root.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

# Snapshot the real host environment at import time, before we rewrite it.
_ORIGINAL_HOST_ENV: dict[str, str] = {
    k: os.environ.get(k, "")
    for k in ("APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "USERPROFILE", "HOME")
}

if os.getenv("COLDPILOT_HOST_ENV"):
    import json
    _ORIGINAL_HOST_ENV.update(json.loads(os.environ["COLDPILOT_HOST_ENV"]))

DATA_DIRS = (
    "config",
    "data",
    "logs",
    "cache",
    "tmp",
    "models",
    "models/gguf",
    "models/stt",
    "models/tts",
    "models/huggingface",
    "bin",
    "downloads",
    "browser",
    "attachments",
    "drafts",
    "exports",
    "resumes",
    "crawl_cache",
    "backups",
    "webview2",
    "offline_bundles",
)


class RootViolation(ValueError):
    """Raised when code attempts to touch a path outside the ColdPilot root."""


def _norm(p: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def is_inside(root: Path, candidate: Path | str) -> bool:
    r = _norm(root)
    c = _norm(candidate)
    try:
        return os.path.commonpath([r, c]) == r
    except ValueError:  # different drives on Windows
        return False


@dataclass
class RuntimePaths:
    root: Path
    host_env: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.root = Path(self.root).expanduser().resolve()

    # -- fixed folders -------------------------------------------------
    @property
    def config(self) -> Path: return self.root / "config"
    @property
    def data(self) -> Path: return self.root / "data"
    @property
    def logs(self) -> Path: return self.root / "logs"
    @property
    def cache(self) -> Path: return self.root / "cache"
    @property
    def tmp(self) -> Path: return self.root / "tmp"
    @property
    def models(self) -> Path: return self.root / "models"
    @property
    def gguf(self) -> Path: return self.root / "models" / "gguf"
    @property
    def stt_models(self) -> Path: return self.root / "models" / "stt"
    @property
    def tts_models(self) -> Path: return self.root / "models" / "tts"
    @property
    def hf_home(self) -> Path: return self.root / "models" / "huggingface"
    @property
    def bin(self) -> Path: return self.root / "bin"
    @property
    def downloads(self) -> Path: return self.root / "downloads"
    @property
    def browser(self) -> Path: return self.root / "browser"
    @property
    def attachments(self) -> Path: return self.root / "attachments"
    @property
    def drafts(self) -> Path: return self.root / "drafts"
    @property
    def exports(self) -> Path: return self.root / "exports"
    @property
    def resumes(self) -> Path: return self.root / "resumes"
    @property
    def crawl_cache(self) -> Path: return self.root / "crawl_cache"
    @property
    def backups(self) -> Path: return self.root / "backups"
    @property
    def webview2(self) -> Path: return self.root / "webview2"
    @property
    def offline_bundles(self) -> Path: return self.root / "offline_bundles"

    @property
    def db_path(self) -> Path: return self.data / "coldpilot.db"
    @property
    def vault_path(self) -> Path: return self.config / "vault.json"
    @property
    def vault_key_path(self) -> Path: return self.config / "vault.key"
    @property
    def bootstrap_path(self) -> Path: return self.config / "bootstrap.json"
    @property
    def catalog_custom_path(self) -> Path: return self.config / "catalog.custom.json"
    @property
    def log_file(self) -> Path: return self.logs / "coldpilot.log"

    # -- safety helpers ------------------------------------------------
    def ensure(self) -> "RuntimePaths":
        self.root.mkdir(parents=True, exist_ok=True)
        for d in DATA_DIRS:
            (self.root / d).mkdir(parents=True, exist_ok=True)
        return self

    def assert_inside(self, candidate: Path | str) -> Path:
        p = Path(candidate)
        if not p.is_absolute():
            p = self.root / p
        p = p.resolve()
        if not is_inside(self.root, p):
            raise RootViolation(f"Refusing to access path outside ColdPilot root: {p}")
        return p

    def safe(self, *parts: str) -> Path:
        """Join untrusted relative parts under root, rejecting traversal/absolute paths."""
        candidate = self.root
        for part in parts:
            if part is None:
                continue
            s = str(part).replace("\\", "/")
            if s.startswith("/") or (len(s) >= 2 and s[1] == ":"):
                raise RootViolation(f"Absolute path not allowed: {part}")
            if ".." in Path(s).parts:
                raise RootViolation(f"Path traversal not allowed: {part}")
            candidate = candidate / s
        result = candidate.resolve()
        if not is_inside(self.root, result):
            raise RootViolation(f"Path escapes ColdPilot root: {candidate}")
        return result


_PATHS: RuntimePaths | None = None


def env_vars_for_root(root: Path) -> dict[str, str]:
    r = str(root)
    j = lambda *p: str(root.joinpath(*p))  # noqa: E731
    return {
        "TEMP": j("tmp"),
        "TMP": j("tmp"),
        "TMPDIR": j("tmp"),
        "XDG_CACHE_HOME": j("cache"),
        "XDG_DATA_HOME": j("cache", "xdg-data"),
        "XDG_CONFIG_HOME": j("config", "xdg"),
        "HF_HOME": j("models", "huggingface"),
        "HUGGINGFACE_HUB_CACHE": j("models", "huggingface", "hub"),
        "HF_HUB_CACHE": j("models", "huggingface", "hub"),
        "TRANSFORMERS_CACHE": j("models", "huggingface", "transformers"),
        "SENTENCE_TRANSFORMERS_HOME": j("models", "huggingface", "sentence-transformers"),
        "TORCH_HOME": j("models", "torch"),
        "PLAYWRIGHT_BROWSERS_PATH": j("browser"),
        "WEBVIEW2_USER_DATA_FOLDER": j("webview2"),
        "MPLCONFIGDIR": j("cache", "matplotlib"),
        "NUMBA_CACHE_DIR": j("cache", "numba"),
        "PIP_CACHE_DIR": j("cache", "pip"),
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "DO_NOT_TRACK": "1",
        "ANONYMIZED_TELEMETRY": "False",
        "COLD_PILOT_ROOT": r,
        # Keep %APPDATA%/%LOCALAPPDATA% writes of child libraries inside root too.
        "APPDATA": j("cache", "win", "roaming"),
        "LOCALAPPDATA": j("cache", "win", "local"),
        "USERPROFILE": j("cache", "profile"),
        "HOME": j("cache", "profile"),
        "CUDA_CACHE_PATH": j("cache", "cuda"),
    }


def bootstrap(root: Path | str, host_env: Mapping[str, str] | None = None) -> RuntimePaths:
    """Set the global root, create its folder tree and lock down env vars."""
    global _PATHS
    root_path = Path(root).expanduser().resolve()
    dirs_to_make = [root_path] + [root_path / d for d in DATA_DIRS]
    for d in dirs_to_make:
        d.mkdir(parents=True, exist_ok=True)
    p = RuntimePaths(root=root_path, host_env=dict(host_env if host_env is not None else _ORIGINAL_HOST_ENV))
    for k, v in env_vars_for_root(root_path).items():
        os.environ[k] = v
    for extra in ("cache/win/roaming", "cache/win/local", "cache/xdg-data", "cache/xdg"):
        (root_path / extra).mkdir(parents=True, exist_ok=True)
    _PATHS = p
    # Point Python's default temp directory at the new env.
    import tempfile

    tempfile.tempdir = str(p.tmp)
    return p


def app_dir() -> Path:
    """Folder that holds the executable (frozen) or the project root (dev)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def pointer_file() -> Path:
    """JSON file that remembers a moved data root (lives outside the root, beside the exe)."""
    return app_dir() / "coldpilot-root.json"


def read_root_pointer() -> Path | None:
    import json

    try:
        p = pointer_file()
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            root = data.get("root")
            if root:
                return Path(root)
    except Exception:
        pass
    return None


def write_root_pointer(root: Path | str) -> Path:
    import json

    p = pointer_file()
    p.write_text(json.dumps({"root": str(Path(root).resolve()), "updated_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(timespec="seconds")}, indent=2), encoding="utf-8")
    return p


def get_paths() -> RuntimePaths:
    global _PATHS
    if _PATHS is None:
        root = os.environ.get("COLD_PILOT_ROOT")
        if not root:
            ptr = read_root_pointer()
            root = str(ptr) if ptr else default_dev_root()
        _PATHS = bootstrap(root)
    return _PATHS


def default_dev_root() -> Path:
    """When launched from source, keep runtime state inside the project folder."""
    here = Path(__file__).resolve()
    # backend/coldpilot/config.py -> project root
    project = here.parents[2]
    candidate = project / ".runtime"
    return candidate


def set_root_for_tests(root: Path | str, host_env: Mapping[str, str] | None = None) -> RuntimePaths:
    return bootstrap(root, host_env=host_env)


def normalize_rel(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def runtime_info() -> dict:
    p = get_paths()
    return {
        "root": str(p.root),
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "frozen": bool(getattr(sys, "frozen", False)),
        "dirs": {
            "data": str(p.data),
            "config": str(p.config),
            "logs": str(p.logs),
            "models": str(p.models),
            "cache": str(p.cache),
            "tmp": str(p.tmp),
            "bin": str(p.bin),
        },
        "enforced_env": env_vars_for_root(p.root),
    }
