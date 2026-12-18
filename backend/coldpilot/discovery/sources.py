"""Polite public lead sources.  Each fetcher returns (candidates, next_cursor) and records problems in ``notes``.

Sources never scraped: LinkedIn or any login-walled/captcha-protected service.  API keys (GitHub token,
Companies House key, OpenCorporates key) are optional and only raise rate limits / enable the source.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup

from ..db import get_all_settings, log_app
from ..security import clean_text
from ..vault import VAULT, VaultLocked
from .net import FETCHER, FetchError, domain_of, is_blocked_domain, registrable_domain

AGGREGATORS = {
    "crunchbase.com", "pitchbook.com", "tracxn.com", "glassdoor.com", "indeed.com", "bloomberg.com", "forbes.com", "reuters.com",
    "wikipedia.org", "ycombinator.com", "producthunt.com", "github.com", "medium.com", "substack.com", "eu-startups.com",
    "techcrunch.com", "startupindia.gov.in", "sec.gov", "gov.uk", "company-information.service.gov.uk", "opencorporates.com",
    "news.google.com", "google.com", "youtube.com", "facebook.com", "twitter.com", "x.com", "linkedin.com", "instagram.com",
    "reddit.com", "glassdoor.co.uk", "wellfound.com", "angel.co", "builtin.com", "ziprecruiter.com", "lensa.com", "startupjobs.com",
    "f6s.com", "g2.com", "capterra.com", "owler.com", "cbinsights.com", "dealroom.co", "himalayas.app", "remoteok.com",
}

SOURCE_LABELS = {
    "hackernews": "Hacker News", "producthunt": "Product Hunt", "ycombinator": "Y Combinator", "github": "GitHub orgs",
    "funding_rss": "Funding RSS", "google_news": "Google News RSS", "sec_edgar": "SEC EDGAR Form D",
    "companies_house": "Companies House", "opencorporates": "OpenCorporates", "startup_india": "Startup India",
    "eu_startups": "EU-Startups", "duckduckgo": "DuckDuckGo", "searxng": "SearXNG", "regional": "Regional lists",
}
SOURCES = list(SOURCE_LABELS.keys())


def _provider_key(name: str) -> str:
    try:
        return (VAULT.get(f"setting:{name}") or "").strip()
    except VaultLocked:
        return ""


def _company_link(post: BeautifulSoup) -> str:
    """Keep the actual destination when the anchor text is a label or truncated."""
    for anchor in post.select("a[href]"):
        url = anchor["href"].strip()
        host = domain_of(url)
        if not re.match(r"^https?://", url, re.I) or "." not in host:
            continue
        if is_blocked_domain(host) or registrable_domain(host) in AGGREGATORS | {
            "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "notion.site",
            "bit.ly", "forms.gle", "calendly.com", "applytojob.com",
        }:
            continue
        if not re.fullmatch(r"[a-z0-9.-]+", host) or re.fullmatch(r"[0-9.]+", host):
            continue
        return "https://" + host
    return ""


def _clean_name(name: str) -> str:
    n = re.sub(r"\s+", " ", clean_text(name or "", 120)).strip(" -|–—:.,")
    n = re.sub(r"(?i)\s+(?:is hiring|hiring|jobs|careers|official site|official website|home|homepage)$", "", n).strip(" -|–—:.,")
    return n[:100]


def _mk(company: str, *, source: str, source_label: str, website: str = "", domain: str = "", country: str = "", sector: str = "",
        description: str = "", source_url: str = "", funding_stage: str = "", funding_date: str = "", hiring_signal: str = "",
        source_date: str | None = None) -> dict[str, Any] | None:
    company = _clean_name(company)
    if not company or len(company) < 2:
        return None
    host = domain or (domain_of(website) if website else "")
    host = registrable_domain(host) if host else ""
    if host and (is_blocked_domain(host) or host in AGGREGATORS):
        host = ""
        website = ""
    return {
        "company": company, "domain": host, "website": website or (f"https://{host}" if host else ""),
        "country": country, "sector": sector, "description": clean_text(description, 500), "source": source_label,
        "source_url": source_url, "funding_stage": funding_stage, "funding_date": funding_date,
        "hiring_signal": hiring_signal, "source_date": source_date or _dt.date.today().isoformat(),
    }


# --------------------------------------------------------------------------- meta-search
def _ddg_search(query: str, limit: int = 8) -> list[dict[str, str]]:
    url = "https://html.duckduckgo.com/html/"
    html = FETCHER.get(url, params={"q": query, "kl": "us-en"}, robots=True)
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict[str, str]] = []
    for res in soup.select("div.result"):
        a = res.select_one("a.result__a")
        if not a:
            continue
        href = a.get("href") or ""
        if "uddg=" in href:
            try:
                href = urllib.parse.unquote(urllib.parse.parse_qs(urllib.parse.urlsplit(href).query).get("uddg", [href])[0])
            except Exception:
                pass
        sn = res.select_one(".result__snippet")
        out.append({"title": a.get_text(" ", strip=True), "url": href, "snippet": sn.get_text(" ", strip=True) if sn else ""})
        if len(out) >= limit:
            break
    return out


def _searx_search(query: str, limit: int = 8) -> list[dict[str, str]]:
    base = (get_all_settings().get("searxng_url") or "").strip().rstrip("/")
    if not base:
        raise FetchError("SearXNG URL is not configured in Settings")
    data = FETCHER.get_json(base + "/search", params={"q": query, "format": "json"}, robots=False, ttl=3600)
    out = []
    for r in (data.get("results") or [])[:limit]:
        out.append({"title": str(r.get("title") or ""), "url": str(r.get("url") or ""), "snippet": str(r.get("content") or "")})
    return out


def meta_search(query: str, limit: int = 8) -> list[dict[str, str]]:
    """DuckDuckGo HTML first; if it fails and SearXNG is configured, try SearXNG."""
    errs: list[str] = []
    for fn in (_ddg_search, _searx_search):
        try:
            res = fn(query, limit)
            if res:
                return res
        except Exception as exc:
            errs.append(f"{fn.__name__}: {str(exc)[:100]}")
    if errs:
        raise FetchError("; ".join(errs))
    return []


def _company_from_title(title: str, fallback_domain: str = "") -> tuple[str, str]:
    parts = re.split(r"\s+[|–—:-]\s+", title or "")
    name = parts[0] if parts else ""
    if len(name.strip()) < 2 and fallback_domain:
        name = fallback_domain.split(".")[0]
    if len(name) > 60:
        name = name[:60]
    return _clean_name(name), ""


def resolve_domain(company: str, country: str = "", notes: list[str] | None = None) -> tuple[str, str]:
    """Find the official website/domain for a company name via meta-search. Returns (website, domain) or ('','')."""
    try:
        results = meta_search(f'"{company}" official website', limit=6)
    except Exception as exc:
        if notes is not None:
            notes.append(f"domain lookup failed for {company}: {str(exc)[:80]}")
        return "", ""
    for r in results:
        host = registrable_domain(domain_of(r.get("url", "")))
        if not host or host in AGGREGATORS or is_blocked_domain(host) or host.endswith(".gov") or host.endswith(".edu"):
            continue
        # Avoid obvious directories / listicles.
        title = (r.get("title") or "").lower()
        if any(w in title for w in ("top ", "best ", "list of", "directory", "jobs", "careers at")):
            continue
        return f"https://{host}", host
    return "", ""


# --------------------------------------------------------------------------- RSS helpers
def _parse_feed(url: str, notes: list[str] | None = None) -> list[dict[str, Any]]:
    import feedparser

    try:
        txt = FETCHER.get(url, robots=False, count_page=False, max_bytes=1_500_000)
    except Exception as exc:
        if notes is not None:
            notes.append(f"feed {domain_of(url)}: {str(exc)[:90]}")
        return []
    parsed = feedparser.parse(txt)
    out = []
    for e in parsed.entries[:40]:
        summary = BeautifulSoup(getattr(e, "summary", "") or "", "html.parser")
        out.append({
            "title": clean_text(getattr(e, "title", "") or "", 240),
            "link": getattr(e, "link", "") or "",
            "summary": clean_text(summary.get_text(" ", strip=True), 600),
            "company_link": _company_link(summary),
            "published": getattr(e, "published", "") or getattr(e, "updated", "") or "",
        })
    return out


_RAISE_RE = re.compile(
    r"^(.{2,70}?)\s+(?:raises?|raised|secures?|secured|closes?|closed|lands?|landed|bags?|bagged|scores?|scored|gets?|got|nabs?|nabbed|attracts?|receives?|wins?|sweeps?)\s+"
    r"[\$€£₹]?\s?[\d.,]+\s*(?:m|million|b|billion|k|cr|crore)?", re.I)
_STAGE_RE = re.compile(r"\b(pre[-\s]?seed|seed|series\s+[a-e]|angel|growth|late[-\s]stage|venture)\b", re.I)


def _stage_from_text(text: str) -> str:
    m = _STAGE_RE.search(text or "")
    if not m:
        return ""
    s = re.sub(r"\s+", " ", m.group(1).lower())
    return "Pre-seed" if s.startswith("pre") else (s.title() if s.startswith("series") else s.capitalize())


def _date_from_struct(struct: Any) -> str:
    try:
        t = struct.tm_year, struct.tm_mon, struct.tm_mday
        if t[0] >= 2015:
            return f"{t[0]:04d}-{t[1]:02d}-{t[2]:02d}"
    except Exception:
        pass
    return ""


def _google_news_rss(query: str, country: str, notes: list[str] | None, sector: str = "") -> list[dict[str, Any]]:
    q = query
    if country and country.lower() in ("united states", "united kingdom", "india", "singapore", "germany", "canada", "australia", "france", "netherlands"):
        pass  # Google News RSS already localised via hl/gl/ceid below
    url = "https://news.google.com/rss/search?q=" + urllib.parse.quote_plus(q + ' when:45d') + "&hl=en-US&gl=US&ceid=US:en"
    return _parse_feed(url, notes)


def _news_to_candidates(entries: list[dict[str, Any]], *, source_label: str, country: str, sector: str, limit: int, notes: list[str] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for e in entries:
        title = e.get("title") or ""
        m = _RAISE_RE.search(title)
        if not m and source_label == "Funding RSS":
            continue
        name = _clean_name(m.group(1)) if m else _clean_name(re.split(r"\s+[|–—:-]\s+", title)[0])
        # Trim leading clauses like "Exclusive: ", "Report: ".
        name = re.sub(r"(?i)^(?:exclusive|report|breaking|update|startup|funding|fintech|climate tech)\s*:?\s*", "", name).strip()
        key = name.lower()
        if len(name) < 2 or key in seen:
            continue
        seen.add(key)
        website, host = resolve_domain(name, country, notes)
        if not website:
            continue
        stage = _stage_from_text(title + " " + (e.get("summary") or ""))
        c = _mk(name, source=source_label.lower().replace(" ", "_"), source_label=source_label, website=website, domain=host, country=country, sector=sector,
                description=e.get("summary") or title, source_url=e.get("link") or "", funding_stage=stage, funding_date=_date_from_struct(e.get("published_parsed")),
                source_date=_date_from_struct(e.get("published_parsed")) or None)
        if c:
            out.append(c)
        if len(out) >= limit:
            break
    return out


def _funding_stage_for_country(country: str) -> str:
    return "Seed" if country in ("United States", "United Kingdom", "India", "Germany", "France", "Netherlands", "Canada", "Australia", "Singapore", "") else ""


# --------------------------------------------------------------------------- source fetchers
def fetch_hackernews(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 15, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    """Latest 'Ask HN: Who is hiring?' thread → comment hits via Algolia (public API, no key)."""
    tag = f"hiring-{_dt.date.today().isoformat()}"
    if cursor and cursor.startswith("page:"):
        page = int(cursor.split(":")[1])
        story_id = cursor.split(":")[2] if cursor.count(":") > 2 else ""
        if not story_id:
            cursor = None
    else:
        page = 0
        story_id = ""
    if not story_id:
        # Search recent stories, newest first; pick the latest who-is-hiring thread.
        data = FETCHER.get_json("https://hn.algolia.com/api/v1/search_by_date", params={"query": "Ask HN: Who is hiring", "tags": "story", "hitsPerPage": 10}, ttl=6 * 3600, robots=False, count_page=False)
        hits = [h for h in data.get("hits") or [] if "who is hiring" in str(h.get("title") or "").lower()]
        if not hits:
            return [], None
        story_id = str(hits[0]["objectID"])
        page = 0
    data = FETCHER.get_json("https://hn.algolia.com/api/v1/search", params={"tags": f"comment,story_{story_id}", "hitsPerPage": 40, "page": page}, ttl=3 * 3600, robots=False, count_page=False)
    out: list[dict[str, Any]] = []
    for h in data.get("hits") or []:
        post = BeautifulSoup(str(h.get("comment_text") or ""), "html.parser")
        text = post.get_text("\n", strip=True)
        if not text or len(text) < 30:
            continue
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        head = lines[0][:160]
        # Typical format: "Company | Role | Location | Remote | Website"
        segs = [s.strip() for s in re.split(r"\s*[|•·]\s*|\s+[-–—]\s+", head) if s.strip()]
        if not segs:
            continue
        name = _clean_name(segs[0])
        name = re.sub(r"(?i)\s*\(.*?\)\s*$", "", name).strip()
        if not name or len(name) < 2 or len(name) > 70 or name.lower() in ("location", "company"):
            continue
        country_hit = country and country.lower() in text.lower()
        hiring = _clean_name(head, )[:150]
        website = _company_link(post)
        m = re.search(r"https?://[^\s\)\]>]+", head)
        if not website and m:
            website = m.group(0).rstrip(".,;)")
        # A company domain often appears in the header segment.
        host = domain_of(website)
        if not host:
            for s in segs[1:]:
                sm = re.search(r"\b([a-z0-9][a-z0-9-]{1,40}\.(?:com|io|ai|co|app|dev|org|net|health|tech|cloud|xyz|so|in|uk|de|eu|sg|ca|au))\b", s.lower())
                if sm and sm.group(1) not in AGGREGATORS:
                    host = sm.group(1)
                    website = "https://" + host
                    break
        if not host and not country_hit and country:
            # No location signal: keep anyway only if the post text mentions the country.
            continue
        if host and registrable_domain(host) in AGGREGATORS:
            host, website = "", ""
        if not host and name:
            website, host = resolve_domain(name, country, notes)
        if not host:
            continue
        stage = _stage_from_text(text)
        c = _mk(name, source="hackernews", source_label="Hacker News", website=website, domain=host, country=country, sector=sector,
                description=clean_text(text, 450), source_url=f"https://news.ycombinator.com/item?id={h.get('objectID') or story_id}",
                funding_stage=stage, funding_date="", hiring_signal=hiring[:140], source_date=(str(h.get("created_at") or ""))[:10] or None)
        if c:
            out.append(c)
        if len(out) >= limit:
            break
    nb = int(data.get("nbPages") or 0)
    next_cursor = f"page:{page + 1}:{story_id}" if page + 1 < min(nb, 5) else None
    return out, next_cursor


def fetch_producthunt(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 12, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    entries = _parse_feed("https://www.producthunt.com/feed", notes)
    out: list[dict[str, Any]] = []
    for e in entries:
        title = e.get("title") or ""
        tagline = re.split(r"\s+[—–-]\s+", title, maxsplit=1)
        name = _clean_name(re.sub(r"(?i)\s*\(.*?\)\s*$", "", tagline[0]))
        desc = tagline[1] if len(tagline) > 1 else e.get("summary") or ""
        # Product Hunt links often point to the product website via a redirect param or the launch page.
        link = e.get("link") or ""
        website, host = "", ""
        m = re.search(r"producthunt\.com/redirect\?url=([^&\s]+)", link)
        if m:
            website = urllib.parse.unquote(m.group(1))
            host = domain_of(website)
        if not host and e.get("company_link"):
            website = e["company_link"]
            host = domain_of(website)
        if not host:
            website, host = resolve_domain(name, country, notes)
        if not host:
            continue
        if sector and sector.lower() not in (name + " " + desc).lower() and len(out) > 0 and len(out) >= limit // 2:
            continue
        c = _mk(name, source="producthunt", source_label="Product Hunt", website=website, domain=host, country=country, sector=sector,
                description=desc or title, source_url=link, source_date=_date_from_struct(e.get("published_parsed")) or None,
                hiring_signal="New product launch")
        if c:
            out.append(c)
        if len(out) >= limit:
            break
    return out, None


def fetch_ycombinator(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 12, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    """YC public company directory (paginated HTML)."""
    page = int(cursor.split(":")[1]) if cursor and cursor.startswith("page:") else 1
    url = "https://www.ycombinator.com/companies"
    try:
        html = FETCHER.get(url, params={"page": page} if page > 1 else None, robots=True)
    except Exception as exc:
        if notes is not None:
            notes.append(f"ycombinator: {str(exc)[:100]}")
        return [], None
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    # Links look like /companies/<slug>; nearby text has the name, one-liner and batch.
    for a in soup.select('a[href^="/companies/"]'):
        href = a.get("href") or ""
        slug = href.split("/companies/")[-1].split("/")[0].split("?")[0]
        if not slug or slug in seen or slug in ("founders", "industries", "locations", "stages"):
            continue
        seen.add(slug)
        txt = clean_text(a.get_text(" ", strip=True), 500)
        if len(txt) < 3:
            name = slug.replace("-", " ").title()
            desc = ""
        else:
            # Card text: "Name\nBatch\nOne-liner\nTagline ..."
            parts = [p.strip() for p in re.split(r"\n+|\s{2,}", a.get_text("\n", strip=True)) if p.strip()]
            name = _clean_name(parts[0]) if parts else slug.replace("-", " ").title()
            desc = " ".join(parts[1:])[:300]
        if sector and sector.lower() not in (txt + slug).lower() and sector.lower() not in ("ai/ml",):
            # Sector data on the card is patchy; keep AI/ML as broad default filter for others.
            if any(w in sector.lower() for w in ("fintech", "health", "climate")) and not any(k in (txt + slug).lower() for k in (sector.lower().split("/")[0][:5],)):
                continue
        if country and not any(k in txt.lower() for k in (country.lower(), "remote", "worldwide")):
            # YC cards do not always show location; do not drop, just don't claim the country.
            pass
        c = _mk(name, source="ycombinator", source_label="Y Combinator", website=f"https://www.ycombinator.com/companies/{slug}", domain="",
                country=country, sector=sector, description=desc, source_url=f"https://www.ycombinator.com/companies/{slug}",
                source_date=_dt.date.today().isoformat(), hiring_signal="")
        if c:
            c["domain"] = ""
            c["website"] = ""
            out.append(c)
        if len(out) >= limit:
            break
    next_cursor = f"page:{page + 1}" if len(out) >= limit and page < 10 else None
    return out, next_cursor


def fetch_github(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 10, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    page = int(cursor.split(":")[1]) if cursor and cursor.startswith("page:") else 1
    token = _provider_key("github_token")
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    q = "type:org"
    if country:
        q += f' location:"{country}"'
    q += " followers:>10"
    data = FETCHER.get_json("https://api.github.com/search/users", params={"q": q, "per_page": 15, "page": page}, headers=headers, ttl=12 * 3600, robots=False, count_page=False)
    out: list[dict[str, Any]] = []
    for u in (data.get("items") or [])[:limit]:
        login = str(u.get("login") or "")
        if not login:
            continue
        try:
            org = FETCHER.get_json(f"https://api.github.com/orgs/{login}", headers=headers, ttl=3 * 24 * 3600, robots=False, count_page=False)
        except Exception:
            org = {"login": login, "description": "", "blog": ""}
        blog = str(org.get("blog") or "").strip()
        if blog and not blog.startswith("http"):
            blog = "https://" + blog.lstrip("/")
        host = registrable_domain(domain_of(blog)) if blog else ""
        if not host or host in AGGREGATORS or "github.com" in host:
            blog, host = "", ""
        name = _clean_name(org.get("name") or login)
        c = _mk(name, source="github", source_label="GitHub orgs", website=blog or f"https://github.com/{login}", domain=host, country=(org.get("location") or country or "").strip()[:60],
                sector=sector, description=org.get("description") or "", source_url=f"https://github.com/{login}", source_date=_dt.date.today().isoformat())
        if c:
            c["github_login"] = login
            if not c["domain"]:
                # Keep GitHub-hosted orgs but they cannot be crawled for contacts until a domain is known.
                c["website"] = f"https://github.com/{login}"
            out.append(c)
    total = int(data.get("total_count") or 0)
    next_cursor = f"page:{page + 1}" if page * 15 < min(total, 90) and len(data.get("items") or []) >= 15 else None
    return out, next_cursor


def fetch_funding_rss(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 10, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    feeds = ["https://www.eu-startups.com/feed/", "https://techcrunch.com/category/venture/feed/", "https://news.crunchbase.com/feed/"]
    entries: list[dict[str, Any]] = []
    for f in feeds:
        entries.extend(_parse_feed(f, notes))
    entries.sort(key=lambda e: e.get("published_parsed") or (), reverse=True)
    cands = _news_to_candidates(entries, source_label="Funding RSS", country=country, sector=sector, limit=limit, notes=notes)
    return cands, None


def fetch_google_news(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 10, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    bits = ['("raises seed" OR "raises pre-seed" OR "raises Series A" OR "seed funding" OR "backs" OR "launches")']
    if sector:
        bits.append(f'"{sector.split("/")[0]}"')
    if country:
        bits.append(f'"{country}"')
    entries = _google_news_rss(" ".join(bits), country, notes)
    cands = _news_to_candidates(entries, source_label="Google News", country=country, sector=sector, limit=limit, notes=notes)
    return cands, None


def fetch_eu_startups(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 10, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    entries = _parse_feed("https://www.eu-startups.com/feed/", notes)
    cands = _news_to_candidates(entries, source_label="EU-Startups", country=country or "Europe", sector=sector, limit=limit, notes=notes)
    return cands, None


def fetch_sec_edgar(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 12, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    """Recent Form D filings via EDGAR full-text search (JSON)."""
    if country and country not in ("United States", "USA", "US"):
        return [], None
    start = _dt.date.today() - _dt.timedelta(days=30)
    page = int(cursor.split(":")[1]) if cursor and cursor.startswith("from:") else 0
    url = "https://efts.sec.gov/LATEST/search-index"
    q = sector or "technology"
    data = FETCHER.get_json(url, params={"q": q, "forms": "D", "dateRange": "custom", "startdt": start.isoformat(), "enddt": _dt.date.today().isoformat(), "from": page * 10}, headers={"Accept": "application/json", "User-Agent": "ColdPilot research research@example.com"}, ttl=6 * 3600, robots=False, count_page=False)
    hits = ((data.get("hits") or {}).get("hits")) or []
    out: list[dict[str, Any]] = []
    for h in hits:
        src = h.get("_source") or {}
        names = src.get("display_names") or []
        if not names:
            continue
        raw = str(names[0])
        name = _clean_name(re.sub(r"\s*\(CIK\s*\d+\)\s*$", "", raw))
        cik = re.sub(r"\D", "", re.search(r"CIK\s*(\d+)", raw).group(1)) if re.search(r"CIK\s*(\d+)", raw) else ""
        if not name or len(name) < 3:
            continue
        website, host = resolve_domain(name, "United States", notes)
        if not host:
            continue
        state = str(src.get("biz_locations") or [""])[0] if isinstance(src.get("biz_locations"), list) else ""
        c = _mk(name, source="sec_edgar", source_label="SEC EDGAR Form D", website=website, domain=host, country="United States", sector=sector,
                description=f"Form D filing {src.get('file_date') or ''} (CIK {cik})", source_url=f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type=D" if cik else "https://www.sec.gov/edgar/search/",
                funding_stage="Form D (private placement)", funding_date=str(src.get("file_date") or ""), source_date=str(src.get("file_date") or ""), hiring_signal="")
        if c:
            c["location"] = state
            out.append(c)
        if len(out) >= limit:
            break
    total = int(((data.get("hits") or {}).get("total") or {}).get("value") or 0)
    next_cursor = f"from:{page + 1}" if (page + 1) * 10 < min(total, 50) and hits else None
    return out, next_cursor


def fetch_companies_house(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 12, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    if country and country not in ("United Kingdom", "UK", "Great Britain"):
        return [], None
    key = _provider_key("companies_house_key")
    if not key:
        if notes is not None:
            notes.append("Companies House skipped. Unlock the vault and add an API key under Settings.")
        return [], None
    since = (_dt.date.today() - _dt.timedelta(days=45)).isoformat()
    data = FETCHER.get_json("https://api.company-information.service.gov.uk/advanced-search/companies",
                            params={"incorporated_from": since, "size": 20, "sic_codes": "62012,62020,62090"}, auth=(key, ""), ttl=6 * 3600, robots=False, count_page=False)
    out: list[dict[str, Any]] = []
    for it in (data.get("items") or [])[:limit]:
        name = _clean_name(str(it.get("company_name") or ""))
        if not name or str(it.get("company_status") or "") not in ("active", "Active"):
            continue
        website, host = resolve_domain(name, "United Kingdom", notes)
        if not host:
            continue
        addr = str(it.get("registered_office_address") or "")
        c = _mk(name, source="companies_house", source_label="Companies House", website=website, domain=host, country="United Kingdom", sector=sector,
                description=f"Active UK company {it.get('company_number') or ''} incorporated {it.get('date_of_creation') or ''}. {addr}"[:400],
                source_url=f"https://find-and-update.company-information.service.gov.uk/company/{it.get('company_number') or ''}",
                source_date=str(it.get("date_of_creation") or ""), funding_stage="", hiring_signal="")
        if c:
            out.append(c)
    return out, None


def fetch_opencorporates(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 12, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    jur = {"United States": "us_de,us_ca,us_ny", "United Kingdom": "gb", "Germany": "de", "India": "in", "Singapore": "sg", "Canada": "ca_on,ca_bc", "Australia": "au"}.get(country, "")
    if not jur:
        return [], None
    key = _provider_key("opencorporates_key")
    params: dict[str, Any] = {"q": sector or "software", "jurisdiction_code": jur.split(",")[0], "per_page": 20}
    if key:
        params["api_token"] = key
    data = FETCHER.get_json("https://api.opencorporates.com/v0.4/companies/search", params=params, ttl=12 * 3600, robots=False, count_page=False)
    out: list[dict[str, Any]] = []
    for it in ((data.get("results") or {}).get("companies") or [])[:limit]:
        co = it.get("company") or {}
        name = _clean_name(str(co.get("name") or ""))
        if not name or str(co.get("current_status") or "").lower() not in ("active", "in good standing", ""):
            continue
        if str(co.get("company_type") or "").lower().find("public") >= 0:
            continue
        website, host = resolve_domain(name, country, notes)
        if not host:
            continue
        c = _mk(name, source="opencorporates", source_label="OpenCorporates", website=website, domain=host, country=country, sector=sector,
                description=f"{co.get('company_type') or 'Company'} registered {co.get('incorporation_date') or ''} in {co.get('jurisdiction_code') or ''}",
                source_url=str(co.get("opencorporates_url") or ""), source_date=str(co.get("incorporation_date") or ""))
        if c:
            out.append(c)
    return out, None


def fetch_startup_india(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 10, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    """DPIIT-recognised startups mentioned on startupindia.gov.in and Indian startup directories (via meta-search)."""
    if country not in ("India", ""):
        return [], None
    queries = [f'site:startupindia.gov.in startup {sector or "technology"}', f'"{sector or "SaaS"}" startup India "founded" {_dt.date.today().year - 1}']
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for q in queries:
        try:
            results = meta_search(q, limit=10)
        except Exception as exc:
            if notes is not None:
                notes.append(f"startup_india: {str(exc)[:90]}")
            continue
        for r in results:
            host = registrable_domain(domain_of(r.get("url", "")))
            if not host or host in AGGREGATORS or host.endswith(".gov.in") or host.endswith(".nic.in") or host in seen:
                continue
            seen.add(host)
            name, _ = _company_from_title(r.get("title") or "", host)
            if len(name) < 2 or name.lower() in ("startup india", "home"):
                name = host.split(".")[0].replace("-", " ").title()
            c = _mk(name, source="startup_india", source_label="Startup India", website=f"https://{host}", domain=host, country="India", sector=sector,
                    description=r.get("snippet") or "", source_url=r.get("url") or "", source_date=_dt.date.today().isoformat())
            if c:
                out.append(c)
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break
    return out, None


def fetch_duckduckgo(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 10, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    q = f'"{sector or "technology"}" startup {country or ""} "about us" "our team"'.strip()
    try:
        results = meta_search(q, limit=25)
    except Exception as exc:
        if notes is not None:
            notes.append(f"duckduckgo: {str(exc)[:100]}")
        return [], None
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in results:
        host = registrable_domain(domain_of(r.get("url") or ""))
        if not host or host in AGGREGATORS or is_blocked_domain(host) or host in seen:
            continue
        seen.add(host)
        name, _ = _company_from_title(r.get("title") or "", host)
        if len(name) < 2:
            name = host.split(".")[0].replace("-", " ").title()
        c = _mk(name, source="duckduckgo", source_label="DuckDuckGo", website=f"https://{host}", domain=host, country=country, sector=sector,
                description=r.get("snippet") or "", source_url=r.get("url") or "", source_date=_dt.date.today().isoformat())
        if c:
            out.append(c)
        if len(out) >= limit:
            break
    return out, None


def fetch_searxng(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 10, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    base = (get_all_settings().get("searxng_url") or "").strip()
    if not base:
        if notes is not None:
            notes.append("SearXNG skipped: set the SearXNG URL in Settings")
        return [], None
    q = f'{sector or "technology"} startup {country or ""} team contact'.strip()
    try:
        results = _searx_search(q, limit=25)
    except Exception as exc:
        if notes is not None:
            notes.append(f"searxng: {str(exc)[:100]}")
        return [], None
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in results:
        host = registrable_domain(domain_of(r.get("url") or ""))
        if not host or host in AGGREGATORS or is_blocked_domain(host) or host in seen:
            continue
        seen.add(host)
        name, _ = _company_from_title(r.get("title") or "", host)
        c = _mk(name or host.split(".")[0].title(), source="searxng", source_label="SearXNG", website=f"https://{host}", domain=host, country=country, sector=sector,
                description=r.get("snippet") or "", source_url=r.get("url") or "", source_date=_dt.date.today().isoformat())
        if c:
            out.append(c)
        if len(out) >= limit:
            break
    return out, None


def fetch_regional(country: str = "", sector: str = "", cursor: str | None = None, limit: int = 10, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    """Regional startup lists: EU-Startups + country-specific Google News RSS queries."""
    cands: list[dict[str, Any]] = []
    if country in ("Germany", "France", "Netherlands", "Spain", "Sweden", "Europe", ""):
        try:
            c2, _ = fetch_eu_startups(country, sector, None, limit, notes)
            cands.extend(c2)
        except Exception as exc:
            if notes is not None:
                notes.append(f"regional eu-startups: {str(exc)[:80]}")
    queries = {
        "India": 'startup funding India ("seed round" OR "pre-seed" OR "Series A")',
        "Singapore": 'Singapore startup ("seed round" OR "Series A" OR "pre-seed")',
        "United States": 'US startup ("seed round" OR "Series A") hiring',
        "United Kingdom": 'UK startup ("seed round" OR "pre-seed" OR "Series A")',
    }
    q = queries.get(country)
    if q:
        entries = _google_news_rss(q, country, notes)
        cands.extend(_news_to_candidates(entries, source_label="Regional lists", country=country, sector=sector, limit=limit, notes=notes))
    seen: set[str] = set()
    out = []
    for c in cands:
        key = (c.get("domain") or c.get("company", "").lower()).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
        if len(out) >= limit:
            break
    return out, None


FETCHERS = {
    "hackernews": fetch_hackernews, "producthunt": fetch_producthunt, "ycombinator": fetch_ycombinator, "github": fetch_github,
    "funding_rss": fetch_funding_rss, "google_news": fetch_google_news, "sec_edgar": fetch_sec_edgar, "companies_house": fetch_companies_house,
    "opencorporates": fetch_opencorporates, "startup_india": fetch_startup_india, "eu_startups": fetch_eu_startups,
    "duckduckgo": fetch_duckduckgo, "searxng": fetch_searxng, "regional": fetch_regional,
}


def fetch_source(source: str, country: str = "", sector: str = "", cursor: str | None = None, limit: int = 12, notes: list[str] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    fn = FETCHERS.get(source)
    if not fn:
        raise FetchError(f"Unknown source: {source}")
    return fn(country=country, sector=sector, cursor=cursor, limit=limit, notes=notes)
