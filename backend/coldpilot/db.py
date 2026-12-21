"""SQLite persistence layer.  All data lives in <root>/data/coldpilot.db."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

from . import __version__
from .config import get_paths
from .util import utcnow

_LOCK = threading.RLock()

SCHEMA = r"""
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL, provider TEXT NOT NULL DEFAULT 'imap',
    imap_host TEXT, imap_port INTEGER DEFAULT 993, imap_ssl INTEGER DEFAULT 1,
    smtp_host TEXT, smtp_port INTEGER DEFAULT 587, smtp_ssl INTEGER DEFAULT 0,
    username TEXT, secret_ref TEXT, status TEXT DEFAULT 'new',
    daily_cap INTEGER DEFAULT 30, warmup_enabled INTEGER DEFAULT 1, warmup_start TEXT,
    signature TEXT DEFAULT '', timezone TEXT DEFAULT 'UTC', created_at TEXT
);

CREATE TABLE IF NOT EXISTS leads (
    id TEXT PRIMARY KEY, company TEXT NOT NULL, domain TEXT, website TEXT, country TEXT, sector TEXT,
    source TEXT, source_url TEXT, source_date TEXT, funding_stage TEXT, funding_date TEXT,
    hiring_signal TEXT, description TEXT, score REAL DEFAULT 0, score_reason TEXT,
    stage TEXT DEFAULT 'new', created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_leads_domain ON leads(domain);

CREATE TABLE IF NOT EXISTS contacts (
    id TEXT PRIMARY KEY, lead_id TEXT, name TEXT, title TEXT, role TEXT, email TEXT NOT NULL,
    email_label TEXT DEFAULT 'found', confidence REAL DEFAULT 0, pattern TEXT, mx_valid INTEGER,
    catchall INTEGER, source_url TEXT, source_date TEXT, is_role INTEGER DEFAULT 0,
    note TEXT, created_at TEXT, FOREIGN KEY(lead_id) REFERENCES leads(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_contacts_email ON contacts(email);
CREATE INDEX IF NOT EXISTS idx_contacts_lead ON contacts(lead_id);

CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY, account_id TEXT, subject TEXT, company TEXT, lead_id TEXT, contact_id TEXT,
    last_message_at TEXT, unread INTEGER DEFAULT 0, status TEXT DEFAULT 'open',
    category TEXT, importance INTEGER DEFAULT 0, summary TEXT, next_action TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, thread_id TEXT, account_id TEXT, direction TEXT DEFAULT 'in',
    message_id TEXT, in_reply_to TEXT, refs TEXT, from_addr TEXT, to_addrs TEXT, cc_addrs TEXT,
    subject TEXT, body_text TEXT, body_html TEXT, snippet TEXT, date TEXT, folder TEXT DEFAULT 'INBOX',
    raw_path TEXT, is_read INTEGER DEFAULT 0, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id);
CREATE INDEX IF NOT EXISTS idx_messages_mid ON messages(message_id);

CREATE TABLE IF NOT EXISTS classifications (
    id TEXT PRIMARY KEY, message_id TEXT, thread_id TEXT, category TEXT, importance INTEGER,
    summary TEXT, confidence REAL, source TEXT DEFAULT 'local', corrected_from TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_class_msg ON classifications(message_id);

CREATE TABLE IF NOT EXISTS label_corrections (
    id TEXT PRIMARY KEY, message_id TEXT, text TEXT NOT NULL, subject TEXT, from_addr TEXT,
    correct_category TEXT NOT NULL, correct_importance INTEGER DEFAULT 50, created_at TEXT
);

CREATE TABLE IF NOT EXISTS campaigns (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, mode TEXT DEFAULT 'job', goal TEXT, persona_id TEXT,
    account_id TEXT, status TEXT DEFAULT 'draft', daily_cap INTEGER DEFAULT 30, auto_send INTEGER DEFAULT 0,
    auto_send_threshold REAL DEFAULT 85, sequence_days TEXT DEFAULT '[0,3,7]', countries TEXT DEFAULT '[]',
    created_at TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS campaign_leads (
    id TEXT PRIMARY KEY, campaign_id TEXT, lead_id TEXT, contact_id TEXT, status TEXT DEFAULT 'queued',
    current_step INTEGER DEFAULT 0, next_send_at TEXT, score REAL DEFAULT 0, created_at TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS drafts (
    id TEXT PRIMARY KEY, campaign_id TEXT, lead_id TEXT, contact_id TEXT, thread_id TEXT, account_id TEXT,
    kind TEXT DEFAULT 'initial', step INTEGER DEFAULT 0, variant TEXT DEFAULT 'A', subject TEXT, body TEXT,
    provider TEXT, model TEXT, status TEXT DEFAULT 'draft', fact_check TEXT, spam_check TEXT,
    ab_group TEXT, scheduled_at TEXT, approved_at TEXT, sent_at TEXT, error TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_drafts_status ON drafts(status);

CREATE TABLE IF NOT EXISTS suppression (
    email TEXT PRIMARY KEY, reason TEXT, source TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS provenance (
    id TEXT PRIMARY KEY, email TEXT, source_url TEXT, source_date TEXT, snippet TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS alerts (
    id TEXT PRIMARY KEY, kind TEXT DEFAULT 'important', title TEXT NOT NULL, body TEXT, summary TEXT,
    next_action TEXT, company TEXT, thread_id TEXT, importance INTEGER DEFAULT 0,
    channels TEXT DEFAULT '[]', read INTEGER DEFAULT 0, acknowledged INTEGER DEFAULT 0,
    flash_until TEXT, spoken_path TEXT, context TEXT, snoozed_until TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS assistant_messages (
    id TEXT PRIMARY KEY, role TEXT NOT NULL, content TEXT, tool_name TEXT, tool_args TEXT,
    tool_result TEXT, model TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS tool_logs (
    id TEXT PRIMARY KEY, tool TEXT, args TEXT, result_summary TEXT, confirmed INTEGER DEFAULT 0, created_at TEXT
);

CREATE TABLE IF NOT EXISTS downloaded_models (
    id TEXT PRIMARY KEY, catalog_id TEXT, name TEXT, path TEXT, size_bytes INTEGER DEFAULT 0,
    sha256 TEXT, status TEXT DEFAULT 'ready', source_url TEXT, meta TEXT, installed_at TEXT
);

CREATE TABLE IF NOT EXISTS quota_usage (
    provider TEXT, key_id TEXT, window TEXT, requests INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,
    last_req_at TEXT, updated_at TEXT, PRIMARY KEY(provider, key_id, window)
);
CREATE TABLE IF NOT EXISTS quota_events (
    id TEXT PRIMARY KEY, provider TEXT, key_id TEXT, event TEXT, headers TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS cloud_models (
    provider TEXT, model_id TEXT, rank INTEGER DEFAULT 100, data TEXT, refreshed_at TEXT,
    PRIMARY KEY(provider, model_id)
);

CREATE TABLE IF NOT EXISTS oauth_states (state TEXT PRIMARY KEY, data TEXT, created_at TEXT);

CREATE TABLE IF NOT EXISTS arena_runs (
    id TEXT PRIMARY KEY, created_at TEXT, sample_size INTEGER, models TEXT, meta TEXT
);
CREATE TABLE IF NOT EXISTS arena_results (
    id TEXT PRIMARY KEY, run_id TEXT, model TEXT, accuracy REAL, importance_mae REAL,
    json_validity REAL, tool_success REAL, tps REAL, ram_mb REAL, vram_mb REAL, details TEXT
);

CREATE TABLE IF NOT EXISTS discovery_jobs (
    id TEXT PRIMARY KEY, source TEXT, country TEXT, status TEXT DEFAULT 'queued', started_at TEXT,
    finished_at TEXT, found INTEGER DEFAULT 0, error TEXT, cursor TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS daily_stats (
    day TEXT, account_id TEXT, sent INTEGER DEFAULT 0, replies INTEGER DEFAULT 0, bounces INTEGER DEFAULT 0,
    complaints INTEGER DEFAULT 0, PRIMARY KEY(day, account_id)
);

CREATE TABLE IF NOT EXISTS deliverability_checks (
    id TEXT PRIMARY KEY, domain TEXT, result TEXT, checked_at TEXT
);
CREATE TABLE IF NOT EXISTS ab_events (
    id TEXT PRIMARY KEY, campaign_id TEXT, draft_id TEXT, ab_group TEXT, subject TEXT, event TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS personas (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, full_name TEXT, email TEXT, phone TEXT, location TEXT,
    links TEXT DEFAULT '[]', skills TEXT DEFAULT '[]', pitch TEXT, resume_text TEXT,
    resume_path TEXT, tone_samples TEXT, do_not_say TEXT DEFAULT '[]', extra_files TEXT DEFAULT '[]',
    is_default INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS app_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, level TEXT, component TEXT, message TEXT, meta TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_app_logs_created ON app_logs(created_at);
"""

DEFAULT_SETTINGS: dict[str, Any] = {
    "onboarding_complete": False,
    "portable_mode": True,
    "dry_run": True,
    "auto_reply_categories": [],
    "kill_switch": False,
    "warmup_ramp": True,
    "send_window_start": 8,
    "send_window_end": 17,
    "send_window_mode": "recipient_local",
    "random_delay_min_s": 45,
    "random_delay_max_s": 180,
    "bounce_pause_threshold": 0.05,
    "poll_interval_s": 180,
    "quiet_hours_start": "22:00",
    "quiet_hours_end": "07:00",
    "quiet_hours_enabled": False,
    "vip_domains": [],
    "vip_emails": [],
    "daily_digest_time": "18:00",
    "alerts_toast": True,
    "alerts_spoken": True,
    "alerts_telegram": False,
    "alerts_ntfy": False,
    "telegram_chat_id": "",
    "ntfy_topic": "",
    "tts_voice": "af_heart",
    "tts_speed": 1.0,
    "tts_volume": 0.9,
    "tts_fallback_piper": True,
    "stt_engine": "faster-whisper",
    "stt_model": "small",
    "stt_compute_type": "int8",
    "stt_vad": True,
    "always_on_mic": False,
    "hotkey": "Ctrl+Alt+Space",
    "triage_model_id": "qwen3.5-4b",
    "assistant_model_id": "qwen3.5-4b",
    "suggested_assistant_model_id": "qwen3.5-4b",
    "gpu_layers": -1,
    "context_length": 8192,
    "assistant_thinking": False,
    "factcheck_thinking": True,
    "triage_thinking": False,
    "redact_cloud": False,
    "cloud_writing_enabled": True,
    "local_only": False,
    "auto_discovery": False,
    "discovery_countries": ["United States", "United Kingdom", "Germany", "India", "Singapore", "Canada", "Australia"],
    "discovery_sectors": ["AI/ML", "Fintech", "HealthTech", "Climate", "Developer Tools"],
    "target_roles": ["Founder", "CTO", "Head of Talent", "Recruiter", "Hiring Manager"],
    "discovery_interval_min": 360,
    "per_domain_delay_s": 2.0,
    "max_pages_per_domain": 12,
    "smtp_rcpt_check": False,
    "country_blocklist": [],
    "widget_dock": "none",
    "widget_collapsed": False,
    "widget_bounds": None,
    "window_bounds": None,
    "active_route": "dashboard",
    "searxng_url": "",
    "companies_house_key_ref": None,
    "opencorporates_key_ref": None,
    "github_token_ref": None,
    "producthunt_token_ref": None,
    "auto_backup": True,
    "log_retention_days": 30,
    "leak_audit_baseline": None,
    "last_daily_digest": None,
    "app_version": __version__,
}


def new_id(prefix: str = "") -> str:
    return (prefix + "_" if prefix else "") + uuid.uuid4().hex[:16]


def connect() -> sqlite3.Connection:
    p = get_paths()
    conn = sqlite3.connect(str(p.db_path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with _LOCK, db() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        _relocate_paths(conn)
        for k, v in DEFAULT_SETTINGS.items():
            conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, json.dumps(v)))
        conn.execute("UPDATE settings SET value=? WHERE key='app_version'", (json.dumps(__version__),))
    if os.environ.get("COLDPILOT_DEMO") == "1":
        seed_demo_if_empty()


def _relocate_paths(conn: sqlite3.Connection) -> None:
    """Rebase managed files after a verified move or a portable drive change."""
    from pathlib import Path
    root = get_paths().root
    saved = conn.execute("SELECT value FROM settings WHERE key='storage_root'").fetchone()
    if saved and json.loads(saved[0]) != str(root):
        old = Path(json.loads(saved[0]))
        def moved(value):
            if value and Path(value).is_relative_to(old):
                return str(get_paths().assert_inside(Path(value).relative_to(old)))
            return value
        for table, field in (("downloaded_models", "path"), ("personas", "resume_path"),
                             ("messages", "raw_path"), ("alerts", "spoken_path")):
            for row in conn.execute(f"SELECT id, {field} FROM {table} WHERE {field} IS NOT NULL").fetchall():
                conn.execute(f"UPDATE {table} SET {field}=? WHERE id=?", (moved(row[1]), row[0]))
        for row in conn.execute("SELECT id, extra_files FROM personas").fetchall():
            files = [moved(p) for p in json.loads(row[1] or "[]")]
            conn.execute("UPDATE personas SET extra_files=? WHERE id=?", (json.dumps(files), row[0]))
    conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('storage_root',?)", (json.dumps(str(root)),))


def _migrate(conn: sqlite3.Connection) -> None:
    """Additive migrations for databases created by earlier builds."""
    wanted = {
        "drafts": {"approved_by": "TEXT", "reply_source_id": "TEXT", "approved_email": "TEXT",
                   "include_files": "INTEGER DEFAULT 0"},
        "alerts": {"spoken_path": "TEXT", "context": "TEXT", "snoozed_until": "TEXT"},
        "messages": {"raw_path": "TEXT", "reply_notice": "INTEGER"},
        "leads": {"contacted_at": "TEXT"},
        "arena_results": {"tool_success": "REAL DEFAULT 0"},
    }
    for table, cols in wanted.items():
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col, decl in cols.items():
            if col not in existing:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                except sqlite3.OperationalError:
                    pass
    conn.execute("CREATE INDEX IF NOT EXISTS idx_reply_notice ON messages(reply_notice,created_at) WHERE reply_notice IS NOT NULL")


def seed_demo_if_empty() -> None:
    """Seed a small, clearly labelled demo dataset on a brand-new install.

    Real data replaces it as soon as accounts are connected.  The demo lets the
    UI and assistant be explored before any mailbox or model is configured.
    """
    with db() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM leads").fetchone()["c"]
        if count:
            return
        now = utcnow()
        leads = [
            ("lead_demo1", "Northstar Labs", "northstarlabs.example", "https://northstarlabs.example", "United States", "AI/ML",
             "Hacker News", "https://news.ycombinator.com/", now, "Seed", "2026-11-20", "Hiring 3 engineers", "Open-source evaluation toolkit for agentic workflows.", 92.0, "Strong fit: seed AI company hiring engineers, founder contact found"),
            ("lead_demo2", "LedgerLoop", "ledgerloop.example", "https://ledgerloop.example", "United Kingdom", "Fintech",
             "EU-Startups", "https://eu-startups.example/", now, "Series A", "2026-12-02", "", "Reconciliation infrastructure for European neobanks.", 81.0, "Recent Series A, relevant fintech infrastructure"),
            ("lead_demo3", "KlimaWorks", "klimaworks.example", "https://klimaworks.example", "Germany", "Climate",
             "TechCrunch", "https://techcrunch.example/", now, "Seed", "2026-12-09", "Expanding GTM team", "Carbon accounting for mid-market manufacturers.", 74.0, "Recent funding, hiring go-to-market"),
            ("lead_demo4", "Sora Health", "sorahealth.example", "https://sorahealth.example", "Singapore", "HealthTech",
             "Google News", "https://news.google.example/", now, "Pre-seed", "2026-11-11", "", "Remote patient monitoring for eldercare.", 66.0, "Early stage, less evidence of active hiring"),
        ]
        conn.executemany(
            "INSERT INTO leads(id, company, domain, website, country, sector, source, source_url, source_date, funding_stage, funding_date, hiring_signal, description, score, score_reason, stage, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [l + ("new", now, now) for l in leads],
        )
        contacts = [
            ("ct_demo1", "lead_demo1", "Maya Chen", "Co-founder & CEO", "Founder", "maya@northstarlabs.example", "found", 0.93, None, 1, None, "https://northstarlabs.example/about", now, 1, "Listed on team page"),
            ("ct_demo2", "lead_demo1", "", "Hiring", "Recruiter", "careers@northstarlabs.example", "verified", 0.88, None, 1, None, "https://northstarlabs.example/careers", now, 1, "Role mailbox on careers page"),
            ("ct_demo3", "lead_demo2", "Oliver Grant", "Head of People", "HR", "oliver.grant@ledgerloop.example", "inferred", 0.72, "first.last@", 1, None, "https://ledgerloop.example/team", now, 1, "Pattern inferred from two published addresses"),
            ("ct_demo4", "lead_demo3", "", "Founders", "Founder", "founders@klimaworks.example", "found", 0.9, None, 1, None, "https://klimaworks.example/imprint", now, 1, "Mailto on imprint page"),
            ("ct_demo5", "lead_demo4", "Priya Nair", "Founder", "Founder", "priya@sorahealth.example", "inferred", 0.64, "first@", 1, None, "https://sorahealth.example/", now, 1, "Inferred from first@ pattern"),
        ]
        conn.executemany(
            "INSERT INTO contacts(id, lead_id, name, title, role, email, email_label, confidence, pattern, mx_valid, catchall, source_url, source_date, is_role, note, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [c + (now,) for c in contacts],
        )
        persona = {
            "id": "persona_demo", "name": "My outreach persona", "full_name": "Alex Morgan",
            "email": "alex@example.com", "phone": "", "location": "Remote",
            "links": json.dumps(["https://github.com/alexmorgan", "https://alexmorgan.example"]),
            "skills": json.dumps(["Python", "FastAPI", "React", "LLM evaluation", "Developer tools"]),
            "pitch": "I build evaluation and automation tooling for LLM products. I shipped an open-source eval toolkit used by 40+ teams and cut inference costs 38% at my last role.",
            "resume_text": "Alex Morgan — Senior Software Engineer. 5 years building Python/React products, LLM evaluation pipelines and developer tooling.",
            "tone_samples": "Direct, warm, specific. Short sentences. No hype, no buzzwords, no exclamation marks.",
            "do_not_say": json.dumps(["revolutionary", "world-class", "synergy", "ninja", "rockstar", "cutting-edge", "game-changer"]),
            "extra_files": "[]", "is_default": 1, "created_at": now, "updated_at": now,
        }
        cols = ",".join(persona.keys())
        qs = ",".join("?" for _ in persona)
        conn.execute(f"INSERT INTO personas({cols}) VALUES ({qs})", list(persona.values()))
        conn.execute(
            "INSERT INTO campaigns(id, name, mode, goal, persona_id, account_id, status, daily_cap, auto_send, auto_send_threshold, sequence_days, countries, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("camp_demo", "Founder outreach — AI startups", "job", "Land a founding engineer / LLM engineer role at an early-stage AI company", "persona_demo", None, "draft", 30, 0, 85, "[0,3,7]", "[\"United States\",\"United Kingdom\"]", now, now),
        )
        conn.executemany(
            "INSERT INTO campaign_leads(id, campaign_id, lead_id, contact_id, status, current_step, next_send_at, score, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [("cl_demo1", "camp_demo", "lead_demo1", "ct_demo1", "queued", 0, None, 92, now, now),
             ("cl_demo2", "camp_demo", "lead_demo2", "ct_demo3", "queued", 0, None, 81, now, now),
             ("cl_demo3", "camp_demo", "lead_demo3", "ct_demo4", "queued", 0, None, 74, now, now)],
        )
        # Demo inbox threads & messages
        thread = ("thr_demo1", None, "Re: Founding engineer — evaluation tooling", "Northstar Labs", "lead_demo1", "ct_demo1", now, 1, "open", "question", 86,
                  "Maya asked whether you are free for a 20 minute call on Thursday and wants your earliest start date.", "Propose Thursday times and confirm start date", now)
        conn.execute("INSERT INTO threads(id, account_id, subject, company, lead_id, contact_id, last_message_at, unread, status, category, importance, summary, next_action, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", thread)
        msg = ("msg_demo_in1", "thr_demo1", None, "in", "<demo-in-1@northstarlabs.example>", None, "[]", "Maya Chen <maya@northstarlabs.example>", "[]",
               "Re: Founding engineer — evaluation tooling", "Hi Alex,\n\nThanks for the thoughtful note. We are indeed hiring a founding engineer to own our evaluation stack.\n\nAre you free for a 20 minute call on Thursday? Also, when could you start?\n\nBest,\nMaya", "", "Thanks for the thoughtful note. We are indeed hiring...", now, "INBOX", None, 1, now)
        conn.execute("INSERT INTO messages(id, thread_id, account_id, direction, message_id, in_reply_to, refs, from_addr, to_addrs, subject, body_text, body_html, snippet, date, folder, raw_path, is_read, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", msg)
        conn.execute("INSERT INTO classifications(id, message_id, thread_id, category, importance, summary, confidence, source, corrected_from, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     ("cls_demo1", "msg_demo_in1", "thr_demo1", "question", 86, "Maya asked for a Thursday call and your start date.", 0.92, "local", None, now))
        conn.execute("INSERT INTO alerts(id, kind, title, body, summary, next_action, company, thread_id, importance, channels, read, acknowledged, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("alt_demo1", "important", "New reply from Northstar Labs", "Maya Chen asked if you are free Thursday and when you could start.", "Question about a Thursday call and start date.", "Draft a reply proposing Thursday times.", "Northstar Labs", "thr_demo1", 86, "[\"toast\",\"widget\"]", 0, 0, now))
        draft_body = ("Hi Maya,\n\nThanks for getting back to me — glad the evaluation stack is a real priority for the team.\n\nThursday works well for me. I could do 10:00, 13:00 or 16:00 your time; happy to flex to whatever suits your calendar. On start date, I could join within four weeks of an offer.\n\nWould a 20 minute call make sense to dig into what you are building?\n\nBest,\nAlex")
        conn.execute(
            "INSERT INTO drafts(id, campaign_id, lead_id, contact_id, thread_id, account_id, kind, step, variant, subject, body, provider, model, status, fact_check, spam_check, ab_group, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("dr_demo1", None, "lead_demo1", "ct_demo1", "thr_demo1", None, "reply", 0, "A", "Re: Founding engineer — evaluation tooling", draft_body, "local-demo", "demo", "pending",
             json.dumps({"passed": True, "claims": [], "notes": ["All claims are grounded in persona or thread."]}),
             json.dumps({"risk": "low", "flags": []}), None, now, now))
        # Demo sent messages for stats
        for i in range(9):
            conn.execute(
                "INSERT INTO messages(id, thread_id, account_id, direction, message_id, in_reply_to, refs, from_addr, to_addrs, subject, body_text, snippet, date, folder, is_read, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"msg_demo_out{i}", None, None, "out", f"<demo-out-{i}@example.com>", None, "[]", "Alex Morgan <alex@example.com>", "[\"founder@example.com\"]",
                 "Quick question about your evaluation stack", "Hi, I noticed you are hiring...", "Hi, I noticed you are hiring...", now, "Sent", 1, now))
        conn.execute("INSERT INTO suppression(email, reason, source, created_at) VALUES (?,?,?,?)", ("privacy@example.com", "manual", "seed", now))


def rows(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def one(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> dict | None:
    r = conn.execute(sql, tuple(params)).fetchone()
    return dict(r) if r else None


def scalar(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> Any:
    r = conn.execute(sql, tuple(params)).fetchone()
    return r[0] if r else None


def get_setting(key: str, default: Any = None) -> Any:
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row["value"])
    except ValueError:
        return default


def set_setting(key: str, value: Any) -> None:
    with db() as conn:
        if key == "alerts_spoken" and not value:
            conn.execute("UPDATE messages SET reply_notice=0 WHERE reply_notice=1")
        conn.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )


def get_all_settings() -> dict[str, Any]:
    with db() as conn:
        return {r["key"]: json.loads(r["value"]) for r in conn.execute("SELECT key, value FROM settings").fetchall()}


def insert(table: str, data: dict[str, Any]) -> dict[str, Any]:
    keys = list(data.keys())
    placeholders = ",".join("?" for _ in keys)
    sql = f"INSERT INTO {table}({','.join(keys)}) VALUES ({placeholders})"
    with db() as conn:
        conn.execute(sql, [data[k] for k in keys])
    return data


def update(table: str, row_id: Any, data: dict[str, Any], id_col: str = "id") -> None:
    if not data:
        return
    sets = ",".join(f"{k}=?" for k in data)
    with db() as conn:
        conn.execute(f"UPDATE {table} SET {sets} WHERE {id_col}=?", [*data.values(), row_id])


def log_app(level: str, component: str, message: str, meta: dict | None = None) -> None:
    """Structured JSON log line in <root>/logs/coldpilot.log and the app_logs table."""
    import logging

    logging.getLogger("coldpilot").info(message)
    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO app_logs(level, component, message, meta, created_at) VALUES (?,?,?,?,?)",
                (level, component, message, json.dumps(meta or {}), utcnow()),
            )
            # keep table bounded
            conn.execute("DELETE FROM app_logs WHERE id NOT IN (SELECT id FROM app_logs ORDER BY id DESC LIMIT 5000)")
    except Exception:
        pass

