"""Leak audit: prove ColdPilot does not create files outside its root.

``snapshot()`` records files (path, size, mtime_ns) in the real external
locations (APPDATA, LOCALAPPDATA, TEMP, the user profile) and Windows Run keys.
``diff()`` reports anything created or modified outside the root between two
snapshots.  The default root itself is always excluded.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import RuntimePaths, get_paths, is_inside
from .util import utcnow

RUN_KEYS = [
    ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\RunOnce"),
    ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\RunOnce"),
    ("HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"),
]


@dataclass
class Snapshot:
    files: dict[str, tuple[int, int]]
    registry: dict[str, str]
    roots: list[str]
    excluded_roots: list[str]
    errors: list[str] = field(default_factory=list)
    taken_at: str = field(default_factory=utcnow)
    duration_ms: float = 0.0
    file_count: int = 0


def _env_dir(env: dict[str, str], key: str) -> Path | None:
    val = env.get(key) or ""
    if not val.strip():
        return None
    try:
        return Path(os.path.expandvars(val)).expanduser().resolve()
    except OSError:
        return None


def external_dirs(paths: RuntimePaths) -> list[Path]:
    # Use the host environment captured before bootstrap rewrote the variables.
    env = paths.host_env
    dirs: list[Path] = []
    for key in ("APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "USERPROFILE"):
        d = _env_dir(env, key)
        if d and d.exists() and d.is_dir() and d not in dirs and not is_inside(paths.root, d):
            dirs.append(d)
    # Drop duplicates and directories already covered by a parent root.
    minimal: list[Path] = []
    for d in sorted(dirs, key=lambda p: len(str(p))):
        if any(is_inside(parent, d) for parent in minimal):
            continue
        minimal.append(d)
    return minimal


def _is_link(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        is_junction = getattr(entry, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
    except OSError:
        return True
    return False


def _scan_dir(base: Path, excludes: list[Path], files: dict[str, tuple[int, int]], errors: list[str], skip_names: set[str]) -> None:
    stack = [str(base)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except (PermissionError, FileNotFoundError, NotADirectoryError, OSError) as exc:
            if len(errors) < 50:
                errors.append(f"{current}: {type(exc).__name__}")
            continue
        for entry in entries:
            try:
                if _is_link(entry):
                    continue
                path = entry.path
                if any(is_inside(ex, path) for ex in excludes):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in skip_names:
                        continue
                    stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    files[os.path.normcase(os.path.abspath(path)).lower()] = (st.st_size, st.st_mtime_ns)
            except OSError as exc:
                if len(errors) < 50:
                    errors.append(f"{entry.path}: {type(exc).__name__}")


def read_run_keys(errors: list[str] | None = None) -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        import winreg  # type: ignore
    except ImportError:
        return result
    for hive_name, subkey in RUN_KEYS:
        hive = winreg.HKEY_CURRENT_USER if hive_name == "HKCU" else winreg.HKEY_LOCAL_MACHINE
        full = f"{hive_name}\\{subkey}"
        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as key:
                i = 0
                while True:
                    try:
                        name, value, typ = winreg.EnumValue(key, i)
                    except OSError as exc:
                        if getattr(exc, "winerror", None) != 259 and errors is not None:
                            errors.append(f"{full}: {type(exc).__name__}")
                        break
                    result[f"{full}::{name}"] = f"{typ}:{value}"
                    i += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            if errors is not None:
                errors.append(f"{full}: {type(exc).__name__}")
    return result


def snapshot(paths: RuntimePaths | None = None, skip_names: set[str] | None = None) -> Snapshot:
    p = paths or get_paths()
    t0 = time.perf_counter()
    roots = external_dirs(p)
    excludes = [p.root]
    # Also exclude the project/toolchain caches in development builds when the
    # user profile happens to contain them (never applies to installed builds).
    files: dict[str, tuple[int, int]] = {}
    errors: list[str] = []
    skip = skip_names if skip_names is not None else set()
    for d in roots:
        _scan_dir(d, excludes, files, errors, skip)
    reg = read_run_keys(errors)
    return Snapshot(
        files=files, registry=reg, roots=[str(r) for r in roots],
        excluded_roots=[str(x) for x in excludes], errors=errors,
        duration_ms=round((time.perf_counter() - t0) * 1000, 1), file_count=len(files),
    )


def diff(before: Snapshot, after: Snapshot, limit: int = 500) -> dict[str, Any]:
    created: list[str] = []
    modified: list[str] = []
    for path, meta in after.files.items():
        old = before.files.get(path)
        if old is None:
            created.append(path)
        elif old != meta:
            modified.append(path)
    reg_added: dict[str, str] = {}
    reg_changed: dict[str, str] = {}
    reg_removed: list[str] = []
    for key, val in after.registry.items():
        if key not in before.registry:
            reg_added[key] = val
        elif before.registry[key] != val:
            reg_changed[key] = val
    for key in before.registry:
        if key not in after.registry:
            reg_removed.append(key)
    total_created = len(created)
    total_modified = len(modified)
    errors = list(dict.fromkeys(before.errors + after.errors))
    complete = bool(before.roots) and before.roots == after.roots and not errors
    clean = complete and total_created == 0 and total_modified == 0 and not reg_added and not reg_changed and not reg_removed
    return {
        "clean": clean,
        "complete": complete,
        "created_count": total_created,
        "modified_count": total_modified,
        "created": created[:limit],
        "modified": modified[:limit],
        "truncated": total_created > limit or total_modified > limit,
        "registry_added": reg_added,
        "registry_changed": reg_changed,
        "registry_removed": reg_removed,
        "scanned_dirs": after.roots,
        "excluded_roots": after.excluded_roots,
        "file_count_before": before.file_count,
        "file_count_after": after.file_count,
        "errors": errors[:20],
        "before_at": before.taken_at,
        "after_at": after.taken_at,
    }


class LeakAuditor:
    """Stateful auditor used by the API: baseline at launch, check on demand."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.baseline: Snapshot | None = None
        self.last_result: dict[str, Any] | None = None
        self.last_checked_at: str | None = None

    def reset(self, paths: RuntimePaths | None = None) -> dict[str, Any]:
        snap = snapshot(paths)
        with self._lock:
            self.baseline = snap
            self.last_result = None
            self.last_checked_at = None
        return self.status()

    def check(self, reset: bool = True, paths: RuntimePaths | None = None) -> dict[str, Any]:
        with self._lock:
            if self.baseline is None:
                self.baseline = snapshot(paths)
            before = self.baseline
            after = snapshot(paths)
            result = diff(before, after)
            self.last_result = result
            self.last_checked_at = utcnow()
            if reset:
                self.baseline = after
            return result

    def status(self) -> dict[str, Any]:
        with self._lock:
            b = self.baseline
            return {
                "has_baseline": b is not None,
                "baseline_at": b.taken_at if b else None,
                "baseline_files": b.file_count if b else 0,
                "scanned_dirs": b.roots if b else [],
                "duration_ms": b.duration_ms if b else None,
                "last_checked_at": self.last_checked_at,
                "last_result": self.last_result,
            }


AUDITOR = LeakAuditor()
