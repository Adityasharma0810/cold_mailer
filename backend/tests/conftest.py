"""Pytest bootstrap: one project-local root for the whole session, no background threads."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
BACKEND_DIR = TESTS_DIR.parent
PROJECT_DIR = BACKEND_DIR.parent
TMP_CACHE = PROJECT_DIR / ".cache" / "tmp"
TEST_ROOT = TMP_CACHE / "pytest-root"

TMP_CACHE.mkdir(parents=True, exist_ok=True)
if TEST_ROOT.exists():
    shutil.rmtree(TEST_ROOT, ignore_errors=True)

os.environ["COLD_PILOT_ROOT"] = str(TEST_ROOT)
os.environ["COLD_PILOT_NO_BACKGROUND"] = "1"
os.environ["COLDPILOT_DEMO"] = "1"
os.environ["COLD_PILOT_DISABLE_AUDIT_BASELINE"] = "1"
os.environ["COLD_PILOT_LLAMA_START_TIMEOUT"] = "25"
os.environ["COLD_PILOT_FAKE_GGUF"] = "1"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import coldpilot.config as cp_config  # noqa: E402

cp_config.set_root_for_tests(TEST_ROOT, host_env={"APPDATA": r"C:\Users\Test\AppData\Roaming", "LOCALAPPDATA": r"C:\Users\Test\AppData\Local", "TEMP": r"C:\Users\Test\AppData\Local\Temp", "TMP": r"C:\Users\Test\AppData\Local\Temp", "USERPROFILE": r"C:\Users\Test", "HOME": r"C:\Users\Test"})
# Keep the session's own temp folder usable by the test process.
os.environ["TEMP"] = str(TEST_ROOT / "tmp")
os.environ["TMP"] = str(TEST_ROOT / "tmp")

from coldpilot.db import db, init_db  # noqa: E402

init_db()

from coldpilot.config import get_paths  # noqa: E402
from coldpilot.downloads import DOWNLOADS  # noqa: E402
from coldpilot.llama import LLAMA  # noqa: E402

FAKE_BIN = TESTS_DIR / "fake_llama.py"
V = uuid.uuid4().hex[:8]


def install_fake_model(catalog_id: str, filename: str | None = None, tier: str | None = None, vram_gb: float | None = None, name: str | None = None) -> dict:
    """Create a dummy GGUF inside the root and register it as an installed model."""
    from coldpilot.models_catalog import CATALOG, detect_hardware

    entry = next((m for m in CATALOG.sorted_models() if m["id"] == catalog_id), None) or {"id": catalog_id, "name": name or catalog_id, "tier": tier or "2B"}
    gguf_dir = get_paths().gguf
    gguf_dir.mkdir(parents=True, exist_ok=True)
    fname = filename or f"{catalog_id}.gguf"
    path = gguf_dir / fname
    path.write_bytes(b"GGUF" + b"\x00" * 60)
    meta = dict(entry)
    if tier:
        meta["tier"] = tier
    if vram_gb is not None:
        meta["vram_gb"] = vram_gb
    row = {
        "id": f"{catalog_id}:{fname}", "catalog_id": catalog_id, "name": name or entry.get("name") or catalog_id, "path": str(path),
        "size_bytes": path.stat().st_size, "sha256": "0" * 64, "status": "ready", "source_url": "fake", "meta": meta,
    }
    DOWNLOADS.record_installed(row)
    return row


@pytest.fixture(scope="session")
def root() -> Path:
    return TEST_ROOT


@pytest.fixture(scope="session")
def client():
    from fastapi.testclient import TestClient

    from coldpilot.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="session")
def unlocked(client):
    r = client.get("/api/vault/status")
    if not r.json().get("exists"):
        r = client.post("/api/vault/init", json={"passphrase": "correct-horse-battery"})
        assert r.status_code == 200, r.text
    if not client.get("/api/vault/status").json().get("unlocked"):
        r = client.post("/api/vault/unlock", json={"passphrase": "correct-horse-battery"})
        assert r.status_code == 200, r.text
    return client


@pytest.fixture(scope="session")
def fake_llama():
    """Point LLAMA at the fake server script and keep a request log."""
    log_path = TEST_ROOT / "tmp" / "fake-llama-requests.jsonl"
    old_bin = os.environ.get("COLD_PILOT_LLAMA_BIN")
    os.environ["COLD_PILOT_LLAMA_BIN"] = str(FAKE_BIN)
    os.environ["COLD_PILOT_FAKE_LOG"] = str(log_path)
    try:
        LLAMA.stop_all()
    except Exception:
        pass
    yield log_path
    try:
        LLAMA.stop_all()
    except Exception:
        pass
    if old_bin is None:
        os.environ.pop("COLD_PILOT_LLAMA_BIN", None)
    else:
        os.environ["COLD_PILOT_LLAMA_BIN"] = old_bin
    os.environ.pop("COLD_PILOT_FAKE_LOG", None)


def read_fake_log(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    out = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def wait_until(fn, timeout: float = 15.0, interval: float = 0.1):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    return last
