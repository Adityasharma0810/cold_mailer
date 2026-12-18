"""Free-tier cloud LLM router for writing tasks only (Groq + Gemini + local fallback).

- Model names are discovered at runtime from each provider's list-models endpoint,
  ranked with generic heuristics and cached for one day.  No model names are hard-coded.
- Per-key/per-provider quota tracking (RPM/RPD/TPM/TPD) is learned from response
  headers and 429 error bodies, persisted inside the root.
- Failover: Groq keys -> Gemini keys -> local llama.cpp (assistant slot).
"""
from __future__ import annotations

import json
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

import httpx

from .config import get_paths
from .db import db, get_all_settings, log_app
from .util import read_json, utcnow, write_json
from .vault import VAULT, VaultError

GROQ_BASE = "https://api.groq.com/openai/v1"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
WRITING_TASKS = {"cold_email", "followup", "subject", "reply_draft", "rewrite", "variants"}
DISCOVERY_TTL_S = 24 * 3600

DEFAULT_LIMITS: dict[str, dict[str, int]] = {
    "groq": {"rpm": 25, "rpd": 900, "tpm": 5500, "tpd": 18000},
    "gemini": {"rpm": 10, "rpd": 200, "tpm": 200000, "tpd": 1000000},
}

# Generic exclusions for non-writing / non-chat models (not model names).
_GROQ_EXCLUDE = ("whisper", "tts", "guard", "embed", "rerank", "moderation", "audio", "realtime", "diarization")
_GEMINI_EXCLUDE = ("embed", "aqa", "imagen", "veo", "tts", "audio", "live", "learnlm", "bidi", "image", "video", "robotics")


class AllProvidersExhausted(Exception):
    pass


def _parse_duration(value: str | None) -> float | None:
    if not value:
        return None
    s = str(value).strip().lower()
    try:
        if s.endswith("ms"):
            return float(s[:-2]) / 1000.0
        if s.endswith("s"):
            return float(s[:-1])
        if s.endswith("m"):
            return float(s[:-1]) * 60
        if s.endswith("h"):
            return float(s[:-1]) * 3600
        if s.endswith("d"):
            return float(s[:-1]) * 86400
        return float(s)
    except ValueError:
        return None


def rank_groq_models(ids: list[str]) -> list[str]:
    def score(mid: str) -> tuple:
        low = mid.lower()
        s = 0.0
        m = re.search(r"(\d+(?:\.\d+)?)\s*b(?![a-z])", low)
        if m:
            s += min(12.0, float(m.group(1)) ** 0.55) * 2.0
        if "versatile" in low:
            s += 2.0
        if "instruct" in low:
            s += 1.0
        if "preview" in low or "experimental" in low:
            s -= 2.0
        if "compound" in low:
            s += 0.5
        return (s, mid)
    return sorted([m for m in ids if not any(x in m.lower() for x in _GROQ_EXCLUDE)], key=score, reverse=True)


def rank_gemini_models(ids: list[str]) -> list[str]:
    def score(mid: str) -> tuple:
        short = mid.split("/")[-1]
        low = short.lower()
        s = 0.0
        if "flash" in low:
            s += 6.0
        elif "pro" in low:
            s += 2.0
        if "lite" in low:
            s += 3.5
        if "preview" in low or "-exp" in low or "experimental" in low:
            s -= 1.5
        if re.search(r"-\d{3}$", low) and "preview" not in low and "exp" not in low:
            s += 2.0  # stable versioned releases are preferable
        if "latest" in low:
            s -= 0.5
        return (s, short)
    out = []
    for m in ids:
        low = m.lower()
        if not any(x in low for x in _GEMINI_EXCLUDE):
            out.append(m)
    return sorted(out, key=score, reverse=True)


class QuotaTracker:
    """Thread-safe quota ledger persisted to <root>/config/quota_state.json."""

    def __init__(self, state_path: str | None = None) -> None:
        self._path_override = state_path
        self._lock = threading.RLock()
        self._state: dict[str, Any] | None = None
        self._clock: Callable[[], float] = time.time

    @property
    def path(self):
        return get_paths().config / "quota_state.json" if not self._path_override else __import__("pathlib").Path(self._path_override)

    def reset_cache(self) -> None:
        with self._lock:
            self._state = None

    def _load(self) -> dict[str, Any]:
        if self._state is None:
            data = read_json(self.path, None) or {}
            data.setdefault("limits", {})
            data.setdefault("keys", {})
            for prov, lim in DEFAULT_LIMITS.items():
                cur = data["limits"].setdefault(prov, {"rpm": lim["rpm"], "rpd": lim["rpd"], "tpm": lim["tpm"], "tpd": lim["tpd"]})
                for k, v in lim.items():
                    cur.setdefault(k, v)
            self._state = data
        return self._state

    def _save(self) -> None:
        write_json(self.path, self._load())

    def _now(self, now: float | None = None) -> float:
        return float(self._clock() if now is None else now)

    @staticmethod
    def _day(now: float) -> str:
        return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")

    def _key_state(self, state: dict[str, Any], provider: str, key_id: str, now: float) -> dict[str, Any]:
        keys = state["keys"].setdefault(provider, {})
        ks = keys.setdefault(key_id, {})
        ks.setdefault("requests", [])   # timestamps in last minute
        ks.setdefault("tokens", [])     # [timestamp, tokens] in last minute
        ks.setdefault("day", self._day(now))
        ks.setdefault("req_day", 0)
        ks.setdefault("tok_day", 0)
        ks.setdefault("cooldown_until", 0.0)
        ks.setdefault("remaining", {})
        # Roll the day over.
        if ks["day"] != self._day(now):
            ks["day"] = self._day(now)
            ks["req_day"] = 0
            ks["tok_day"] = 0
        # Prune minute windows.
        cutoff = now - 60.0
        ks["requests"] = [t for t in ks["requests"] if float(t) > cutoff]
        ks["tokens"] = [[t, n] for t, n in ks["tokens"] if float(t) > cutoff]
        return ks

    def _minute(self, ks: dict[str, Any], now: float) -> tuple[int, int]:
        cutoff = now - 60.0
        reqs = [t for t in ks["requests"] if float(t) > cutoff]
        toks = [[t, n] for t, n in ks["tokens"] if float(t) > cutoff]
        return len(reqs), sum(int(n) for _, n in toks)

    def limits(self, provider: str) -> dict[str, int]:
        with self._lock:
            self._load()
            lim = get_all_settings().get("quota_limits") if False else None
            cur = dict(self._load()["limits"].get(provider, DEFAULT_LIMITS.get(provider, {})))
            override = (get_all_settings().get("quota_limits") or {}).get(provider) if True else None
            if isinstance(override, dict):
                cur.update({k: int(v) for k, v in override.items() if k in ("rpm", "rpd", "tpm", "tpd")})
            return {k: int(cur.get(k, 0)) for k in ("rpm", "rpd", "tpm", "tpd")}

    def can_use(self, provider: str, key_id: str, est_tokens: int = 0, now: float | None = None) -> tuple[bool, str]:
        now = self._now(now)
        with self._lock:
            state = self._load()
            lim = self.limits(provider)
            ks = self._key_state(state, provider, key_id, now)
            if ks["cooldown_until"] > now:
                return False, f"cooling down for {int(ks['cooldown_until'] - now)}s"
            r_min, t_min = self._minute(ks, now)
            if r_min >= lim["rpm"]:
                return False, "requests per minute exhausted"
            if ks["req_day"] >= lim["rpd"]:
                return False, "requests per day exhausted"
            if t_min + est_tokens > lim["tpm"]:
                return False, "tokens per minute exhausted"
            if ks["tok_day"] + est_tokens > lim["tpd"]:
                return False, "tokens per day exhausted"
            # Header-observed remaining values with an active reset window.
            rem = ks.get("remaining") or {}
            if rem.get("requests") == 0 and float(rem.get("reset_at", 0)) > now:
                return False, "provider reported zero requests remaining"
            if rem.get("tokens") is not None and float(rem.get("reset_at", 0)) > now and int(rem["tokens"]) < est_tokens:
                return False, "provider reported insufficient tokens remaining"
            return True, "ok"

    def reserve(self, provider: str, key_id: str, est_tokens: int = 0, now: float | None = None) -> bool:
        now = self._now(now)
        with self._lock:
            ok, _ = self.can_use(provider, key_id, est_tokens, now)
            if not ok:
                return False
            state = self._load()
            ks = self._key_state(state, provider, key_id, now)
            ks["requests"].append(now)
            if est_tokens:
                ks["tokens"].append([now, int(est_tokens)])
            ks["req_day"] += 1
            ks["tok_day"] += int(est_tokens)
            self._save()
            return True

    def reconcile(self, provider: str, key_id: str, reserved_tokens: int, actual_tokens: int, now: float | None = None) -> None:
        """Adjust estimated tokens after the response reports actual usage."""
        now = self._now(now)
        delta = int(actual_tokens) - int(reserved_tokens)
        if not delta:
            return
        with self._lock:
            state = self._load()
            ks = self._key_state(state, provider, key_id, now)
            ks["tok_day"] = max(0, ks["tok_day"] + delta)
            # The last token estimate is the most recent reservation; adjust it.
            if ks["tokens"]:
                ks["tokens"][-1][1] = max(0, int(ks["tokens"][-1][1]) + delta)
            self._save()

    def set_limits(self, provider: str, **limits: int) -> dict[str, int]:
        with self._lock:
            state = self._load()
            cur = state["limits"].setdefault(provider, dict(DEFAULT_LIMITS.get(provider, {})))
            for k in ("rpm", "rpd", "tpm", "tpd"):
                if k in limits and limits[k] is not None and int(limits[k]) > 0:
                    cur[k] = int(limits[k])
            self._save()
            return self.limits(provider)

    def set_cooldown(self, provider: str, key_id: str, seconds: float, now: float | None = None) -> None:
        now = self._now(now)
        with self._lock:
            state = self._load()
            ks = self._key_state(state, provider, key_id, now)
            ks["cooldown_until"] = max(float(ks.get("cooldown_until", 0)), now + max(0.0, float(seconds)))
            self._save()

    def learn_from_headers(self, provider: str, key_id: str, headers: Any, now: float | None = None) -> dict[str, int]:
        now = self._now(now)
        low = {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}
        learned: dict[str, int] = {}
        with self._lock:
            state = self._load()
            lim = state["limits"].setdefault(provider, dict(DEFAULT_LIMITS.get(provider, {})))
            ks = self._key_state(state, provider, key_id, now)
            # OpenAI-style headers (Groq): x-ratelimit-limit-requests / -tokens / -remaining-*
            for hk, short in (("x-ratelimit-limit-requests", "rpm"), ("x-ratelimit-limit-tokens", "tpm")):
                if hk in low:
                    try:
                        val = int(float(low[hk]))
                        if 0 < val <= 10_000_000:
                            lim[short] = val
                            learned[short] = val
                    except ValueError:
                        pass
            # Explicit per-day headers if a provider ever adds them.
            for hk, short in (("x-ratelimit-limit-requests-day", "rpd"), ("x-ratelimit-limit-tokens-day", "tpd")):
                if hk in low:
                    try:
                        val = int(float(low[hk]))
                        if 0 < val <= 100_000_000:
                            lim[short] = val
                            learned[short] = val
                    except ValueError:
                        pass
            reset_at = 0.0
            for rk in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens", "retry-after"):
                if rk in low:
                    secs = _parse_duration(low[rk])
                    if secs is not None:
                        reset_at = max(reset_at, now + secs)
            rem: dict[str, Any] = ks.setdefault("remaining", {})
            if "x-ratelimit-remaining-requests" in low:
                try:
                    rem["requests"] = int(float(low["x-ratelimit-remaining-requests"]))
                    rem["reset_at"] = reset_at or now + 60.0
                except ValueError:
                    pass
            if "x-ratelimit-remaining-tokens" in low:
                try:
                    rem["tokens"] = int(float(low["x-ratelimit-remaining-tokens"]))
                    rem["reset_at"] = reset_at or now + 60.0
                except ValueError:
                    pass
            state["limits"][provider] = lim
            self._save()
            return learned

    def learn_from_429(self, provider: str, key_id: str, body: str, headers: Any = None, now: float | None = None) -> dict[str, Any]:
        """Learn limits/reset windows from a 429 body (Groq and Gemini formats) and cool the key down."""
        now = self._now(now)
        text = body or ""
        low = text.lower()
        learned: dict[str, Any] = {}
        found: dict[str, int] = {}
        # Groq style: "Limit 1000, Used 1000, Requested 1" near RPD/TPD/RPM/TPM wording.
        for kind, pat in (("rpd", r"requests? per day"), ("rpm", r"requests? per minute"), ("tpd", r"tokens? per day"), ("tpm", r"tokens? per minute")):
            if re.search(pat, low):
                m = re.search(r"limit\s+(\d+)", low) or re.search(r"limit[:=]\s*(\d+)", low)
                if m:
                    found[kind] = int(m.group(1))
        # Gemini style: metric "...per_minute..." / "...per_day..." with "limit: N" / "limit: N".
        if provider == "gemini":
            # Gemini 429s name the quota in prose ("... requests per minute"), by quotaId
            # (GenerateContentRequestsPerMinutePerProjectPerModel-FreeTier) with a "quotaValue",
            # or as "metric: ..._requests, limit: 15".
            for m in re.finditer(r"(requests?|tokens?)(?:\s+per\s+|\s*per_?|per)(minute|day|min|minuteper)", low):
                kind_word, period = m.group(1), m.group(2)
                window = low[max(0, m.start() - 120): min(len(low), m.end() + 500)]
                lm = re.search(r"(?:limit[\"']?\s*[:=]?\s*[\"']?|quotavalue[\"']?\s*:\s*[\"']?)(\d+)", window)
                if not lm:
                    continue
                key = ("r" if kind_word.startswith("request") else "t") + ("pm" if period.startswith("min") else "pd")
                found.setdefault(key, int(lm.group(1)))
            if not found:
                # "Quota exceeded for metric: <metric>, limit: 15" — infer the window from the metric name.
                for m in re.finditer(r"(requests?|tokens?)[^.\n]{0,80}?limit\s*[:=]\s*(\d+)", low):
                    kind_word = m.group(1)
                    metric = low[max(0, m.start() - 100): m.start()]
                    period = "pm" if ("minute" in metric or "per_min" in metric) else "pd"
                    key = ("r" if kind_word.startswith("request") else "t") + period
                    found.setdefault(key, int(m.group(2)))
        if found:
            with self._lock:
                state = self._load()
                lim = state["limits"].setdefault(provider, dict(DEFAULT_LIMITS.get(provider, {})))
                for k, v in found.items():
                    if 0 < v <= 100_000_000:
                        lim[k] = v
                self._save()
            learned["limits"] = found
        # Cooldown: retryDelay / retry-after / default exponential hint.
        cooldown = 60.0
        low_headers = {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}
        if "retry-after" in low_headers:
            cooldown = _parse_duration(low_headers["retry-after"]) or cooldown
        rd = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', text) or re.search(r"retry(?:\s+in)?\s*(\d+(?:\.\d+)?)\s*s", low)
        if rd:
            cooldown = float(rd.group(1))
        elif found and found.get("rpd") or found.get("tpd"):
            # daily limit hit: cool down until the next UTC midnight (capped at 24h)
            dt = datetime.fromtimestamp(now, tz=timezone.utc)
            tomorrow = dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() + 86400
            cooldown = max(1.0, tomorrow - now)
        self.set_cooldown(provider, key_id, cooldown, now=now)
        learned["cooldown_s"] = round(cooldown, 1)
        return learned

    def record_event(self, provider: str, key_id: str, event: str, **meta: Any) -> None:
        with db() as conn:
            conn.execute("INSERT INTO quota_events(id, provider, key_id, event, headers, created_at) VALUES (?,?,?,?,?,?)",
                         (f"qe_{int(time.time() * 1e6)}_{threading.get_ident()}", provider, key_id, event, json.dumps(meta), utcnow()))

    def snapshot(self, provider: str, key_ids: list[str], now: float | None = None) -> dict[str, Any]:
        now = self._now(now)
        with self._lock:
            state = self._load()
            lim = self.limits(provider)
            keys = []
            for kid in key_ids:
                ks = self._key_state(state, provider, kid, now)
                r_min, t_min = self._minute(ks, now)
                keys.append({
                    "key_id": kid, "rpm": {"used": r_min, "limit": lim["rpm"], "remaining": max(0, lim["rpm"] - r_min)},
                    "rpd": {"used": ks["req_day"], "limit": lim["rpd"], "remaining": max(0, lim["rpd"] - ks["req_day"])},
                    "tpm": {"used": t_min, "limit": lim["tpm"], "remaining": max(0, lim["tpm"] - t_min)},
                    "tpd": {"used": ks["tok_day"], "limit": lim["tpd"], "remaining": max(0, lim["tpd"] - ks["tok_day"])},
                    "cooldown_remaining_s": max(0, round(ks["cooldown_until"] - now, 1)),
                    "remaining_headers": ks.get("remaining") or {},
                })
            # aggregate for the provider
            agg = {}
            for k in ("rpm", "rpd", "tpm", "tpd"):
                agg[k] = {"used": sum(x[k]["used"] for x in keys), "limit": sum(x[k]["limit"] for x in keys),
                          "remaining": sum(x[k]["remaining"] for x in keys)}
            return {"provider": provider, "limits": lim, "keys": keys, "total": agg, "updated_at": utcnow()}


class LLMRouter:
    def __init__(self, tracker: QuotaTracker | None = None) -> None:
        self.tracker = tracker or QuotaTracker()
        self._lock = threading.RLock()
        self._client: httpx.Client | None = None
        self.base_backoff = 0.4
        self._sleep: Callable[[float], None] = time.sleep

    # ---- test hooks ---------------------------------------------------
    def set_client(self, client: httpx.Client | None) -> None:
        self._client = client

    @contextmanager
    def _http(self) -> Iterator[httpx.Client]:
        if self._client is not None:
            yield self._client
        else:
            with httpx.Client(timeout=httpx.Timeout(connect=20, read=90, write=30, pool=10)) as c:
                yield c

    # ---- keys -----------------------------------------------------------
    def _keys(self, provider: str) -> list[tuple[str, str]]:
        name = f"{provider}_keys"
        try:
            keys = VAULT.get(name, []) or []
        except VaultError:
            return []
        if isinstance(keys, str):
            keys = [keys]
        return [(f"k{i + 1}", str(k)) for i, k in enumerate(keys) if str(k).strip()]

    def _model_for(self, provider: str) -> str | None:
        models = self._cached_models(provider)
        return models[0]["model_id"] if models else None

    def add_key(self, provider: str, key: str) -> int:
        provider = provider.lower().strip()
        if provider not in ("groq", "gemini"):
            raise ValueError("provider must be groq or gemini")
        key = key.strip()
        if len(key) < 10:
            raise ValueError("That API key looks too short")
        name = f"{provider}_keys"
        try:
            keys = list(VAULT.get(name, []) or [])
        except VaultError as exc:
            raise VaultError("Unlock the vault before adding API keys") from exc
        if key not in keys:
            keys.append(key)
            VAULT.set(name, keys)
        self._clear_model_cache(provider)
        return len(keys)

    def remove_key(self, provider: str, key_id: str) -> int:
        keys = list(VAULT.get(f"{provider}_keys", []) or [])
        m = re.fullmatch(r"k(\d+)", key_id)
        if not m or not (1 <= int(m.group(1)) <= len(keys)):
            return len(keys)
        keys.pop(int(m.group(1)) - 1)
        VAULT.set(f"{provider}_keys", keys)
        self._clear_model_cache(provider)
        return len(keys)

    def key_summaries(self) -> dict[str, list[dict[str, str]]]:
        out: dict[str, list[dict[str, str]]] = {}
        for prov in ("groq", "gemini"):
            items = []
            for kid, secret in self._keys(prov):
                tail = secret[-4:] if len(secret) >= 4 else ""
                items.append({"key_id": kid, "hint": f"…{tail}", "configured": True})
            out[prov] = items
        return out

    # ---- model discovery -------------------------------------------------
    def _clear_model_cache(self, provider: str | None = None) -> None:
        with db() as conn:
            if provider:
                conn.execute("DELETE FROM cloud_models WHERE provider=?", (provider,))
            else:
                conn.execute("DELETE FROM cloud_models")

    def _cached_models(self, provider: str) -> list[dict[str, Any]]:
        with db() as conn:
            rows = conn.execute("SELECT * FROM cloud_models WHERE provider=? ORDER BY rank ASC, model_id ASC", (provider,)).fetchall()
        out = []
        for r in rows:
            try:
                data = json.loads(r["data"])
            except ValueError:
                data = {}
            out.append({"model_id": r["model_id"], "rank": r["rank"], "refreshed_at": r["refreshed_at"], **data})
        return out

    def _cache_is_fresh(self, provider: str) -> bool:
        with db() as conn:
            row = conn.execute("SELECT MAX(refreshed_at) AS ts FROM cloud_models WHERE provider=?", (provider,)).fetchone()
        if not row or not row["ts"]:
            return False
        try:
            ts = datetime.fromisoformat(row["ts"]).timestamp()
        except ValueError:
            return False
        return (time.time() - ts) < DISCOVERY_TTL_S

    def _list_models(self, provider: str, key: str) -> list[str]:
        with self._http() as c:
            if provider == "groq":
                r = c.get(f"{GROQ_BASE}/models", headers={"Authorization": f"Bearer {key}", "User-Agent": "ColdPilot/1.0"})
                r.raise_for_status()
                data = r.json()
                return [str(m.get("id")) for m in (data.get("data") or []) if m.get("id") and m.get("active", True) is not False]
            r = c.get(f"{GEMINI_BASE}/models", params={"pageSize": 1000}, headers={"x-goog-api-key": key, "User-Agent": "ColdPilot/1.0"})
            r.raise_for_status()
            data = r.json()
            out = []
            for m in data.get("models") or []:
                name = str(m.get("name", "")).replace("models/", "")
                methods = m.get("supportedGenerationMethods") or []
                # Support both camelCase (API) and snake_case variants.
                if not methods:
                    methods = m.get("supported_generation_methods") or []
                if name and "generateContent" in methods:
                    out.append(name)
            return out

    def refresh_models(self, force: bool = False) -> dict[str, Any]:
        """Discover and rank cloud writing models; cache for 24h."""
        result: dict[str, Any] = {}
        for prov in ("groq", "gemini"):
            keys = self._keys(prov)
            cached = self._cached_models(prov)
            if not keys:
                result[prov] = {"configured": False, "models": cached, "selected": cached[0]["model_id"] if cached else None, "error": None}
                continue
            if not force and cached and self._cache_is_fresh(prov):
                result[prov] = {"configured": True, "models": cached, "selected": cached[0]["model_id"], "error": None, "cached": True}
                continue
            last_err = None
            ids: list[str] = []
            used_key = keys[0][0]
            for kid, key in keys:
                try:
                    ids = self._list_models(prov, key)
                    used_key = kid
                    last_err = None
                    break
                except Exception as exc:
                    last_err = f"{type(exc).__name__}: {exc}"
                    continue
            if last_err:
                result[prov] = {"configured": True, "models": cached, "selected": cached[0]["model_id"] if cached else None, "error": last_err}
                continue
            ranked = rank_groq_models(ids) if prov == "groq" else rank_gemini_models(ids)
            now = utcnow()
            with db() as conn:
                conn.execute("DELETE FROM cloud_models WHERE provider=?", (prov,))
                for i, mid in enumerate(ranked):
                    conn.execute("INSERT INTO cloud_models(provider, model_id, rank, data, refreshed_at) VALUES (?,?,?,?,?)",
                                 (prov, mid, i, json.dumps({"free_tier": True, "discovered_from": used_key}), now))
            models = self._cached_models(prov)
            log_app("INFO", "llm", f"Discovered {len(models)} {prov} writing models", {"top": models[0]["model_id"] if models else None})
            result[prov] = {"configured": True, "models": models, "selected": models[0]["model_id"] if models else None, "error": None if models else "No usable text models returned"}
        return result

    def ensure_models(self) -> dict[str, Any]:
        cached_groq = self._cached_models("groq")
        cached_gem = self._cached_models("gemini")
        need = (self._keys("groq") and not self._cache_is_fresh("groq")) or (self._keys("gemini") and not self._cache_is_fresh("gemini"))
        if need or not (cached_groq or cached_gem):
            return self.refresh_models(force=False)
        return self.models_summary()

    def models_summary(self) -> dict[str, Any]:
        out = {}
        for prov in ("groq", "gemini"):
            cached = self._cached_models(prov)
            out[prov] = {"configured": bool(self._keys(prov)), "models": cached, "selected": cached[0]["model_id"] if cached else None,
                         "error": None, "cached": bool(cached)}
        return out

    # ---- request helpers ---------------------------------------------------
    @staticmethod
    def _usage_from_groq(data: dict[str, Any]) -> int:
        u = data.get("usage") or {}
        return int(u.get("total_tokens") or (int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0)) or 0)

    @staticmethod
    def _usage_from_gemini(data: dict[str, Any]) -> int:
        u = data.get("usageMetadata") or {}
        return int(u.get("totalTokenCount") or (int(u.get("promptTokenCount") or 0) + int(u.get("candidatesTokenCount") or 0)) or 0)

    def _call_groq(self, key: str, model: str, messages: list[dict[str, str]], max_tokens: int, temperature: float,
                   schema: dict[str, Any] | None, json_mode: bool, timeout: float = 90.0) -> httpx.Response:
        payload: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
        if schema:
            payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "coldpilot_output", "schema": schema, "strict": True}}
        elif json_mode:
            payload["response_format"] = {"type": "json_object"}
        with self._http() as c:
            return c.post(f"{GROQ_BASE}/chat/completions", headers={"Authorization": f"Bearer {key}", "User-Agent": "ColdPilot/1.0"},
                          json=payload, timeout=timeout)

    def _call_gemini(self, key: str, model: str, messages: list[dict[str, str]], max_tokens: int, temperature: float,
                     schema: dict[str, Any] | None, timeout: float = 90.0) -> httpx.Response:
        system_parts, contents = [], []
        for m in messages:
            role, text = m.get("role", "user"), str(m.get("content", ""))
            if role == "system":
                system_parts.append({"text": text})
            else:
                contents.append({"role": "model" if role == "assistant" else "user", "parts": [{"text": text}]})
        if not contents:
            contents = [{"role": "user", "parts": [{"text": ""}]}]
        gen: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": max_tokens}
        if schema:
            gen["responseMimeType"] = "application/json"
            gen["responseJsonSchema"] = schema
        payload: dict[str, Any] = {"contents": contents, "generationConfig": gen}
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}
        with self._http() as c:
            return c.post(f"{GEMINI_BASE}/models/{model}:generateContent",
                          headers={"x-goog-api-key": key, "User-Agent": "ColdPilot/1.0"}, json=payload, timeout=timeout)

    # ---- generation -----------------------------------------------------------
    def generate(self, task: str, messages: list[dict[str, str]], *, schema: dict[str, Any] | None = None,
                 max_tokens: int = 900, temperature: float = 0.7, allow_cloud: bool = True, json_mode: bool = False,
                 est_tokens: int | None = None, allow_local: bool = True) -> dict[str, Any]:
        settings = get_all_settings()
        cloud_ok = allow_cloud and task in WRITING_TASKS and bool(settings.get("cloud_writing_enabled", True)) and not settings.get("local_only", False)
        if cloud_ok and not schema and json_mode:
            # Ask for JSON via prompt when only a loose JSON object is needed.
            json_mode = True
        est = int(est_tokens or (sum(len(str(m.get("content", ""))) for m in messages) // 4 + max_tokens))
        errors: list[str] = []
        used_cloud = False
        if cloud_ok:
            self.ensure_models()
            for prov in ("groq", "gemini"):
                keys = self._keys(prov)
                if not keys:
                    continue
                model = self._model_for(prov)
                if not model:
                    errors.append(f"{prov}: no writing model discovered")
                    continue
                for kid, secret in keys:
                    ok, why = self.tracker.can_use(prov, kid, est)
                    if not ok:
                        errors.append(f"{prov}/{kid}: {why}")
                        continue
                    reserved = est
                    if not self.tracker.reserve(prov, kid, reserved):
                        errors.append(f"{prov}/{kid}: quota reserve failed")
                        continue
                    used_cloud = True
                    try:
                        if prov == "groq":
                            resp = self._call_groq(secret, model, messages, max_tokens, temperature, schema, json_mode)
                        else:
                            resp = self._call_gemini(secret, model, messages, max_tokens, temperature, schema)
                        self.tracker.learn_from_headers(prov, kid, resp.headers)
                        if resp.status_code == 429:
                            learned = self.tracker.learn_from_429(prov, kid, resp.text, resp.headers)
                            self.tracker.record_event(prov, kid, "429", learned=learned, model=model)
                            errors.append(f"{prov}/{kid}: 429 rate limited ({learned})")
                            continue
                        if resp.status_code in (401, 403):
                            self.tracker.record_event(prov, kid, "auth_error", status=resp.status_code)
                            errors.append(f"{prov}/{kid}: authentication failed ({resp.status_code}); check the API key")
                            continue
                        if resp.status_code >= 500 or resp.status_code == 408:
                            errors.append(f"{prov}/{kid}: server error {resp.status_code}")
                            self._sleep(self.base_backoff * (2 ** min(3, len(errors))))
                            continue
                        if resp.status_code >= 400:
                            errors.append(f"{prov}/{kid}: HTTP {resp.status_code}: {resp.text[:240]}")
                            continue
                        data = resp.json()
                        if prov == "groq":
                            text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
                            actual = self._usage_from_groq(data)
                        else:
                            cand = (data.get("candidates") or [{}])[0]
                            parts = ((cand.get("content") or {}).get("parts") or [])
                            text = "".join(str(p.get("text", "")) for p in parts if not p.get("thought"))
                            actual = self._usage_from_gemini(data)
                        if not text.strip():
                            errors.append(f"{prov}/{kid}: empty response")
                            continue
                        self.tracker.reconcile(prov, kid, reserved, actual or reserved)
                        self.tracker.record_event(prov, kid, "success", model=model, tokens=actual)
                        return {"text": text, "provider": prov, "key_id": kid, "model": model, "usage_tokens": actual, "local": False, "task": task}
                    except (httpx.TimeoutException, httpx.TransportError) as exc:
                        errors.append(f"{prov}/{kid}: {type(exc).__name__}: {exc}")
                        self.tracker.set_cooldown(prov, kid, 15.0)
                        self._sleep(self.base_backoff)
                        continue
                    except ValueError as exc:
                        errors.append(f"{prov}/{kid}: invalid JSON response: {exc}")
                        continue
        # Local fallback: only the assistant slot, only if cloud wasn't prohibited by task type.
        if allow_local:
            try:
                from .llama import LLAMA

                rf = self.schema_format(task or "output", schema) if schema else ({"type": "json_object"} if json_mode else None)
                res = LLAMA.chat("assistant", messages, temperature=temperature, max_tokens=max_tokens, response_format=rf)
                return {"text": res["content"], "provider": "local", "key_id": None, "model": res["model"], "usage_tokens": int((res.get("usage") or {}).get("total_tokens") or 0),
                        "local": True, "task": task, "tps": res.get("tps"), "cloud_errors": errors}
            except Exception as exc:
                errors.append(f"local: {type(exc).__name__}: {exc}")
        raise AllProvidersExhausted("No LLM provider could write this draft. " + " | ".join(errors[-6:]))

    def quota(self) -> dict[str, Any]:
        out: dict[str, Any] = {"providers": {}, "updated_at": utcnow()}
        for prov in ("groq", "gemini"):
            keys = self._keys(prov)
            snap = self.tracker.snapshot(prov, [kid for kid, _ in keys])
            snap["configured"] = bool(keys)
            snap["key_summaries"] = [{"key_id": kid, "hint": f"…{sec[-4:]}"} for kid, sec in keys]
            out["providers"][prov] = snap
        return out

    def status(self) -> dict[str, Any]:
        summary = self.ensure_models()
        quota = self.quota()
        settings = get_all_settings()
        return {
            "models": summary, "quota": quota,
            "cloud_writing_enabled": bool(settings.get("cloud_writing_enabled", True)),
            "local_only": bool(settings.get("local_only", False)),
            "redact_cloud": bool(settings.get("redact_cloud", False)),
            "writing_tasks": sorted(WRITING_TASKS),
        }


ROUTER = LLMRouter()
