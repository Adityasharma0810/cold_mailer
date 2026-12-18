"""Polite HTTP fetching: robots.txt, per-domain rate limits, page caps and an on-disk cache."""
from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.parse
import urllib.robotparser
from typing import Any

import httpx

from ..config import get_paths
from ..db import get_all_settings, log_app

USER_AGENT = "ColdPilotBot/1.0 (local desktop research assistant; polite crawler; respects robots.txt)"
CACHE_TTL_S = 7 * 24 * 3600
ROBOTS_TTL_S = 24 * 3600
MAX_HTML_BYTES = 900_000
API_HOSTS_NO_ROBOTS = {"api.github.com", "hn.algolia.com", "hacker-news.firebaseio.com", "efts.sec.gov", "api.company-information.service.gov.uk", "api.opencorporates.com", "news.google.com"}
BLOCKED_DOMAINS = ("linkedin.com", "lnkd.in", "facebook.com", "fb.com", "twitter.com", "x.com", "instagram.com", "tiktok.com", "youtube.com", "pinterest.com", "reddit.com")


def domain_of(url: str) -> str:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower().strip(".")
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def registrable_domain(host: str) -> str:
    """Best-effort eTLD+1 without pulling in a public-suffix dependency (handles common 2-part suffixes)."""
    host = (host or "").lower().strip(".")
    if not host:
        return ""
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    two = {"co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.in", "org.in", "net.in", "com.sg", "com.br", "co.jp", "ne.jp", "com.de", "co.nz", "com.cn", "com.hk"}
    if ".".join(parts[-2:]) in two and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_blocked_domain(host: str) -> bool:
    h = (host or "").lower()
    return any(h == b or h.endswith("." + b) for b in BLOCKED_DOMAINS)


class RobotsDenied(Exception):
    pass


class FetchError(Exception):
    pass


class PoliteFetcher:
    """Serialized-ish fetcher with robots.txt handling, delay per domain, page caps and cache."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._last_hit: dict[str, float] = {}
        self._pages: dict[str, int] = {}
        self._robots: dict[str, tuple[float, urllib.robotparser.RobotFileParser | None]] = {}
        self._mem: dict[str, tuple[float, str]] = {}
        self._client: httpx.Client | None = None

    def reset_budget(self) -> None:
        with self._lock:
            self._pages.clear()

    def _client_get(self) -> httpx.Client:
        if self._client is None or self._client.is_closed:
            self._client = httpx.Client(timeout=httpx.Timeout(18.0, connect=10.0), follow_redirects=True, headers={"User-Agent": USER_AGENT})
        return self._client

    def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            self._client.close()

    # ---- cache --------------------------------------------------------------------------
    def _cache_path(self, key: str):
        d = get_paths().cache / "http"
        d.mkdir(parents=True, exist_ok=True)
        return d / (hashlib.sha1(key.encode("utf-8")).hexdigest() + ".txt")

    def _cache_get(self, key: str, ttl: float) -> str | None:
        now = time.time()
        hit = self._mem.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        p = self._cache_path(key)
        try:
            if p.exists() and now - p.stat().st_mtime < ttl:
                txt = p.read_text(encoding="utf-8", errors="replace")
                self._mem[key] = (p.stat().st_mtime, txt)
                return txt
        except OSError:
            pass
        return None

    def _cache_put(self, key: str, text: str) -> None:
        self._mem[key] = (time.time(), text)
        try:
            self._cache_path(key).write_text(text, encoding="utf-8")
        except OSError:
            pass

    # ---- robots -------------------------------------------------------------------------
    def _robots_for(self, scheme: str, host: str) -> urllib.robotparser.RobotFileParser | None:
        now = time.time()
        with self._lock:
            cached = self._robots.get(host)
            if cached and now - cached[0] < ROBOTS_TTL_S:
                return cached[1]
        url = f"{scheme}://{host}/robots.txt"
        rp: urllib.robotparser.RobotFileParser | None = None
        try:
            key = "robots:" + url
            txt = self._cache_get(key, ROBOTS_TTL_S)
            if txt is None:
                r = self._client_get().get(url)
                if r.status_code == 200 and len(r.text) < 500_000:
                    txt = r.text
                    self._cache_put(key, txt)
                elif r.status_code in (401, 403):
                    rp = urllib.robotparser.RobotFileParser()
                    rp.parse(["User-agent: *", "Disallow: /"])
                else:
                    txt = ""  # 404 / other: no restrictions
                    self._cache_put(key, txt)
            if rp is None:
                rp = urllib.robotparser.RobotFileParser()
                rp.parse((txt or "").splitlines())
        except Exception as exc:  # network failure: be conservative for crawling
            log_app("DEBUG", "discovery", "robots.txt fetch failed", {"host": host, "error": str(exc)[:160]})
            rp = None
        with self._lock:
            self._robots[host] = (now, rp)
        return rp

    def allowed(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        if not host or host in API_HOSTS_NO_ROBOTS or host.endswith(".sec.gov"):
            return True
        rp = self._robots_for(parts.scheme or "https", host)
        if rp is None:
            return False
        try:
            return rp.can_fetch(USER_AGENT, url)
        except Exception:
            return False

    # ---- fetch --------------------------------------------------------------------------
    def _throttle(self, host: str) -> None:
        delay = float(get_all_settings().get("per_domain_delay_s") or 2.0)
        with self._lock:
            last = self._last_hit.get(host)
            wait = 0.0 if last is None else max(0.0, delay - (time.time() - last))
            self._last_hit[host] = time.time() + wait
        if wait > 0:
            time.sleep(min(wait, 15.0))

    def get(self, url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None,
            ttl: float = CACHE_TTL_S, robots: bool = True, max_bytes: int = MAX_HTML_BYTES,
            count_page: bool = True, max_pages: int | None = None, auth: tuple[str, str] | None = None) -> str:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if not host:
            raise FetchError("Invalid URL")
        if is_blocked_domain(host):
            raise FetchError(f"{host} is excluded from discovery (no scraping of social/login-walled sites)")
        full = url + ("?" + urllib.parse.urlencode(params) if params else "")
        key = hashlib.sha256(json.dumps([full, headers or {}, auth], sort_keys=True).encode()).hexdigest()
        cached = self._cache_get(key, ttl)
        if cached is not None:
            return cached
        if robots and not self.allowed(full):
            raise RobotsDenied(f"robots.txt disallows {url}")
        if count_page:
            limits = get_all_settings()
            cap = int(max_pages if max_pages is not None else (limits.get("max_pages_per_domain") or 12))
            with self._lock:
                if self._pages.get(host, 0) >= cap:
                    raise FetchError(f"Page cap reached for {host} ({cap})")
                self._pages[host] = self._pages.get(host, 0) + 1
        self._throttle(host)
        try:
            r = self._client_get().get(url, params=params, headers=headers, auth=auth)
        except Exception as exc:
            raise FetchError(f"Network error fetching {host}: {type(exc).__name__}") from None
        if r.status_code >= 400:
            raise FetchError(f"HTTP {r.status_code} from {host}")
        text = r.text
        if len(text.encode("utf-8", errors="ignore")) > max_bytes:
            text = text.encode("utf-8", errors="ignore")[:max_bytes].decode("utf-8", errors="ignore")
        self._cache_put(key, text)
        return text

    def get_json(self, url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None,
                 ttl: float = CACHE_TTL_S, robots: bool = True, count_page: bool = True, auth: tuple[str, str] | None = None) -> Any:
        txt = self.get(url, params=params, headers=headers, ttl=ttl, robots=robots, count_page=count_page, auth=auth)
        try:
            return json.loads(txt)
        except ValueError as exc:
            raise FetchError(f"Invalid JSON from {domain_of(url)}") from exc


FETCHER = PoliteFetcher()
