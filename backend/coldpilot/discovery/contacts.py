"""Contact discovery: polite crawling of a lead's own website, email extraction, pattern inference and validation."""
from __future__ import annotations

import json
import random
import re
import smtplib
import threading
import time
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup

from ..db import db, get_all_settings, log_app, new_id, one, rows
from ..mail.mime import EMAIL_RE
from ..util import utcnow
from .net import FETCHER, FetchError, RobotsDenied, domain_of, registrable_domain

TARGET_PATHS = ["", "/contact", "/contact-us", "/about", "/about-us", "/team", "/people", "/careers", "/jobs", "/press", "/company", "/imprint", "/legal"]
LINK_HINTS = ("contact", "about", "team", "people", "career", "job", "press", "founder", "company", "leadership", "who-we-are", "impressum", "imprint", "legal", "mentions")
ROLE_LOCALS = {
    "hello": "General", "hi": "General", "info": "General", "contact": "General", "team": "General", "office": "General", "enquiries": "General", "inquiries": "General",
    "careers": "Recruiter", "career": "Recruiter", "jobs": "Recruiter", "job": "Recruiter", "recruiting": "Recruiter", "recruitment": "Recruiter", "talent": "Recruiter", "people": "HR", "hr": "HR",
    "press": "PR", "media": "PR", "pr": "PR", "investors": "Investor Relations", "ir": "Investor Relations", "fundraising": "Investor Relations",
    "founders": "Founder", "founder": "Founder", "ceo": "Founder", "leadership": "Executive", "exec": "Executive", "management": "Executive", "admin": "General",
    "support": "General", "sales": "Sales", "partnerships": "Partnerships", "partners": "Partnerships", "bd": "Partnerships", "business": "Partnerships",
    "marketing": "Marketing", "engineering": "Engineering", "eng": "Engineering", "dev": "Engineering", "developers": "Engineering", "security": "Security", "legal": "Legal", "privacy": "Legal", "billing": "Finance", "finance": "Finance",
}
FREE_MAIL = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "proton.me", "protonmail.com", "aol.com", "gmx.com", "live.com", "me.com", "yandex.com"}
IGNORE_LOCALS = {"noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster", "abuse", "webmaster", "notifications", "notification", "bounce", "bounces", "example", "test", "sentry", "wordpress", "u003e", "wixpress", "cdn", "assets", "static"}

TITLE_WORDS = r"(?:founder|co[-\s]?founder|ceo|cto|coo|cfo|cmo|chief [a-z ]+|vp|vice president|head of [a-z ]+|director|manager|lead|recruiter|talent|people|partner|principal|engineer|president|owner|managing director|hiring manager|hr)"
NAME_RE = re.compile(r"\b([A-Z][a-zÀ-ÿ'`-]{1,20}(?:\s+[A-Z][a-zÀ-ÿ'`-]{1,20}){1,2})\b")
TITLE_RE = re.compile(r"(?i)\b(" + TITLE_WORDS + r")\b")

_mx_cache: dict[str, tuple[float, bool | None, list[str]]] = {}
_mx_lock = threading.Lock()


# --------------------------------------------------------------------------- email extraction
def deobfuscate(text: str) -> str:
    t = text or ""
    t = t.replace("&#64;", "@").replace("&#046;", ".").replace("&commat;", "@").replace("(at)", "@").replace("[at]", "@").replace("(dot)", ".").replace("[dot]", ".")
    t = re.sub(r"(?i)\s*\[\s*at\s*\]\s*|\s+at\s+|\s*\(\s*at\s*\)\s*", "@", t) if "@" not in t else t
    t = re.sub(r"(?i)\s*\[\s*dot\s*\]\s*|\s*\(\s*dot\s*\)\s*", ".", t)
    # "name at example dot com"
    t = re.sub(r"(?i)\b([a-z0-9._%+-]+)\s+at\s+([a-z0-9-]+)\s+dot\s+([a-z.]{2,})\b", r"\1@\2.\3", t)
    t = re.sub(r"(?i)\b([a-z0-9._%+-]+)\s+at\s+([a-z0-9-]+)\s*\.\s*([a-z]{2,})\b", r"\1@\2.\3", t)
    # Cloudflare email protection: data-cfemail="hex"
    return t


def _decode_cfemail(hexstr: str) -> str:
    try:
        r = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ r) for i in range(2, len(hexstr), 2))
    except Exception:
        return ""


def _clean_email(email: str) -> str:
    e = (email or "").strip().strip(".,;:()[]<>\"'").lower()
    if e.startswith("mailto:"):
        e = e[7:]
    e = e.split("?")[0]
    if "%40" in e:
        e = urllib.parse.unquote(e)
    return e


def is_valid_email_syntax(email: str) -> bool:
    if not EMAIL_RE.fullmatch(email or ""):
        return False
    local, _, host = email.partition("@")
    if local in IGNORE_LOCALS or local.startswith(("noreply", "no-reply", "donotreply", "bounce")):
        return False
    if host.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".js", ".css", ".pdf")):
        return False
    if any(x in email for x in ("example.com", "example.org", "domain.com", "yourdomain", "email.com", "sentry.io", "wixpress.com", "u003e")):
        return False
    return True


def _name_from_local(local: str) -> str:
    toks = [t for t in re.split(r"[._+-]+", local) if t and not t.isdigit()]
    if len(toks) >= 2 and all(t.isalpha() for t in toks):
        return " ".join(t.capitalize() for t in toks[:2])
    return ""


def _nearest_name(soup: BeautifulSoup, anchor_or_text: Any) -> tuple[str, str]:
    """Pick a nearby person name/title for an email anchor (mailto) inside a team card."""
    node = anchor_or_text
    for _ in range(4):
        if node is None or getattr(node, "name", None) in ("body", "html", "[document]"):
            break
        parent = getattr(node, "parent", None)
        if parent is None:
            break
        txt = " ".join(parent.get_text(" ", strip=True).split())[:300]
        # If the card is too big, stop climbing.
        if len(txt) > 320:
            break
        names = [n for n in NAME_RE.findall(txt) if not any(w in n.lower().split() for w in ("new", "york", "san", "francisco", "london", "united", "states", "privacy", "policy", "terms", "service", "cookie", "contact", "about", "read", "more", "learn"))]
        title_m = TITLE_RE.search(txt)
        if names:
            title = title_m.group(0).strip() if title_m else ""
            # Prefer the name closest to the title keyword.
            return names[0][:60], title[:60]
        node = parent
    return "", ""


def extract_from_html(html: str, base_url: str) -> list[dict[str, Any]]:
    """Extract emails and person hints from one HTML page."""
    out: list[dict[str, Any]] = []
    soup = BeautifulSoup(html or "", "html.parser")
    page_host = registrable_domain(domain_of(base_url))
    found: dict[str, dict[str, Any]] = {}

    def add(email: str, *, via: str, name: str = "", title: str = "", url: str = "") -> None:
        e = _clean_email(email)
        if not is_valid_email_syntax(e):
            return
        host = e.split("@", 1)[1]
        if page_host and host != page_host and not host.endswith("." + page_host) and host in FREE_MAIL:
            return
        if e in found:
            if name and not found[e].get("name"):
                found[e]["name"], found[e]["title"] = name[:60], (title or "")[:60]
            return
        found[e] = {"email": e, "via": via, "name": name[:60], "title": (title or "")[:60], "source_url": url or base_url}

    # JSON-LD structured data
    for sc in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = sc.string or sc.get_text() or ""
        for m in re.finditer(r'"email"\s*:\s*"([^"]+)"', raw):
            add(m.group(1), via="json-ld", url=base_url)
        for m in re.finditer(r'"name"\s*:\s*"([^"]{2,60})"[^{}]*?"email"\s*:\s*"([^"]+)"', raw, re.S):
            add(m.group(2), via="json-ld", name=m.group(1), url=base_url)
        for m in re.finditer(r'"email"\s*:\s*"([^"]+)"[^{}]*?"name"\s*:\s*"([^"]{2,60})"', raw, re.S):
            add(m.group(1), via="json-ld", name=m.group(2), url=base_url)

    # Cloudflare-protected emails
    for el in soup.select("[data-cfemail]"):
        dec = _decode_cfemail(el.get("data-cfemail") or "")
        if "@" in dec:
            add(dec, via="cloudflare-obfuscated", url=base_url)

    # mailto links
    for a in soup.select('a[href^="mailto:" i]'):
        href = a.get("href") or ""
        raw = urllib.parse.unquote(href[7:]).split("?")[0]
        for e in re.split(r"[,;\s]+", raw):
            if not e:
                continue
            nm, ti = _nearest_name(soup, a)
            add(e, via="mailto", name=nm, title=ti, url=base_url)

    # Visible text + obfuscated forms
    text = soup.get_text(" ", strip=True)
    deob = deobfuscate(text)
    for m in EMAIL_RE.finditer(deob):
        e = _clean_email(m.group(0))
        if is_valid_email_syntax(e) and e not in found:
            ctx = deob[max(0, m.start() - 160):m.start()]
            nm = ""
            for cand in NAME_RE.findall(ctx):
                if not any(w in cand.lower() for w in ("privacy", "policy", "terms", "cookie")):
                    nm = cand
            ti = TITLE_RE.search(ctx[-90:])
            add(e, via="text", name=nm, title=ti.group(0) if ti else "", url=base_url)

    # mailto with no emails but "email us" anchors inside text
    for e, d in found.items():
        local = e.split("@")[0]
        if not d.get("title") and local in ROLE_LOCALS:
            d["title"] = ROLE_LOCALS[local]
        if not d.get("name") and local in ROLE_LOCALS:
            d["name"] = ""
        out.append(d)
    return out


def extract_people(html: str) -> list[dict[str, str]]:
    """Heuristic named-person extraction from team/about markup (headings/cards with titles)."""
    soup = BeautifulSoup(html or "", "html.parser")
    people: dict[str, dict[str, str]] = {}
    # 1) Repeated card-like blocks: find title text, take name from nearby heading/strong text.
    for el in soup.find_all(string=TITLE_RE):
        txt = " ".join(el.strip().split())
        if len(txt) > 90:
            continue
        title = TITLE_RE.search(txt)
        if not title:
            continue
        card = el.parent
        for _ in range(3):
            if card is None or card.name in ("body", "html", "[document]"):
                break
            card_txt = " ".join(card.get_text(" ", strip=True).split())
            if len(card_txt) > 260:
                break
            names = [n for n in NAME_RE.findall(card_txt) if n != txt and len(n.split()) in (2, 3) and not any(w in n.lower() for w in ("our ", "the ", "we ", "our", "join", "read", "learn", "meet", "contact", "san ", "new ", "los ", "united "))]
            if names:
                nm = names[0]
                if nm.lower() not in people:
                    people[nm.lower()] = {"name": nm, "title": txt[:60], "role": _role_from_title(title.group(0))}
                break
            card = card.parent
    # 2) Headings with a name and an adjacent <p> with a title
    for h in soup.select("h1,h2,h3,h4,h5,strong,b"):
        nm = " ".join(h.get_text(" ", strip=True).split())
        if not (2 <= len(nm) <= 45 and re.fullmatch(r"[A-Z][A-Za-zÀ-ÿ'`.-]+(?:\s+[A-Z][A-Za-zÀ-ÿ'`.-]+){1,2}", nm)):
            continue
        nxt = h.find_next(["p", "span", "div", "small"])
        if not nxt:
            continue
        ttxt = " ".join(nxt.get_text(" ", strip=True).split())[:90]
        tm = TITLE_RE.search(ttxt)
        if tm and nm.lower() not in people:
            people[nm.lower()] = {"name": nm, "title": ttxt[:60], "role": _role_from_title(tm.group(0))}
    return list(people.values())[:25]


def _role_from_title(title: str) -> str:
    t = (title or "").lower()
    if "founder" in t or "ceo" in t or "owner" in t or "president" in t:
        return "Founder"
    if "recruit" in t or "talent" in t or "hiring" in t:
        return "Recruiter"
    if "people" in t or re.search(r"\bhr\b|human resources", t):
        return "HR"
    if "cto" in t or "engineer" in t or "technical" in t or "vp engineering" in t or "head of engineering" in t:
        return "CTO"
    if "marketing" in t or "growth" in t or "cmo" in t:
        return "Marketing"
    if "sales" in t or "partnership" in t or "business" in t or "bd" in t:
        return "Sales"
    if "product" in t or "design" in t:
        return "Product"
    if "operating" in t or "coo" in t or "operations" in t:
        return "Operations"
    if "press" in t:
        return "PR"
    return "Other"


# --------------------------------------------------------------------------- validation
def resolve_mx(domain: str, timeout: float = 4.0) -> tuple[bool | None, list[str]]:
    """MX lookup with a small cache.  Returns (has_mx | None on lookup failure, mx hosts sorted by preference)."""
    domain = (domain or "").lower().strip(".")
    if not domain or "." not in domain:
        return False, []
    now = time.time()
    with _mx_lock:
        hit = _mx_cache.get(domain)
        if hit and now - hit[0] < 24 * 3600:
            return hit[1], hit[2]
    has: bool | None
    hosts: list[str] = []
    try:
        import dns.resolver

        resolver = dns.resolver.Resolver(configure=True)
        resolver.timeout = timeout
        resolver.lifetime = timeout
        try:
            ans = resolver.resolve(domain, "MX")
            pairs = sorted(((int(r.preference), str(r.exchange).rstrip(".")) for r in ans), key=lambda x: x[0])
            hosts = [h for _, h in pairs if h and h != "."]
            has = bool(hosts)
        except dns.resolver.NXDOMAIN:
            has = False
        except dns.resolver.NoAnswer:
            # Domain exists without MX but may still receive on its A record (null MX "." also lands here sometimes).
            try:
                a = resolver.resolve(domain, "A")
                has = len(list(a)) > 0
                hosts = [domain] if has else []
            except Exception:
                has = False
        except (dns.resolver.NoNameservers, dns.resolver.LifetimeTimeout, dns.exception.Timeout):
            has = None
        except Exception:
            has = None
    except Exception:
        has = None
    with _mx_lock:
        _mx_cache[domain] = (now, has, hosts)
    return has, hosts


def validate_lead_domains_mx() -> dict[str, Any]:
    """One-off MX check for every stored contact; updates mx_valid flags."""
    checked = valid = unknown = 0
    with db() as conn:
        cs = rows(conn, "SELECT id, email FROM contacts")
    for c in cs:
        dom = c["email"].split("@")[-1]
        ok, _ = resolve_mx(dom)
        checked += 1
        if ok is None:
            unknown += 1
            continue
        if ok:
            valid += 1
        with db() as conn:
            conn.execute("UPDATE contacts SET mx_valid=? WHERE id=?", (1 if ok else 0, c["id"]))
    return {"checked": checked, "valid": valid, "unknown": unknown}


def smtp_rcpt_probe(email: str, mx_hosts: list[str], *, helo_domain: str = "localhost", timeout: float = 6.0) -> dict[str, Any]:
    """Optional mailbox verification via SMTP RCPT (no message is sent).  Only call when 'smtp_rcpt_check' is enabled."""
    domain = email.split("@")[-1]
    result: dict[str, Any] = {"rcpt": None, "catchall": None, "detail": ""}
    if not mx_hosts:
        result["detail"] = "no MX host"
        return result
    for host in mx_hosts[:2]:
        try:
            with smtplib.SMTP(host, 25, timeout=timeout, local_hostname=helo_domain) as s:
                s.ehlo_or_helo_if_needed()
                s.mail("verify@" + helo_domain)
                code, _ = s.rcpt(email)
                if code in (250, 251):
                    result["rcpt"] = True
                elif code in (550, 551, 552, 553, 450, 451, 452):
                    result["rcpt"] = False
                else:
                    result["detail"] = f"RCPT {code}"
                # Catch-all: a random mailbox at the domain must be rejected for a specific answer.
                rnd = f"zz-coldpilot-{random.randint(10**8, 10**9 - 1)}@{domain}"
                c2, _ = s.rcpt(rnd)
                if c2 in (250, 251):
                    result["catchall"] = True
                elif c2 in (550, 551, 553):
                    result["catchall"] = False
                try:
                    s.quit()
                except Exception:
                    pass
            return result
        except Exception as exc:
            result["detail"] = f"{type(exc).__name__}: {str(exc)[:80]}"
            continue
    return result


# --------------------------------------------------------------------------- patterns
def split_name(name: str) -> tuple[str, str]:
    parts = [re.sub(r"[^a-z]", "", p.lower()) for p in (name or "").split() if re.sub(r"[^a-z]", "", p.lower())]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], parts[-1]


def pattern_key(pattern: str) -> str:
    return (pattern or "").replace("{first}", "first").replace("{last}", "last").replace("{f}", "f").replace("{l}", "l")


def detect_pattern(local: str, first: str, last: str) -> str | None:
    local = (local or "").lower()
    if not first:
        return None
    if last:
        f, l = first[:1], last[:1]
        table = {
            f"{first}.{last}": "first.last", f"{first}{last}": "firstlast", f"{first}_{last}": "first_last", f"{first}-{last}": "first-last",
            f"{f}{last}": "flast", f"{first}{l}": "firstl", f"{f}.{last}": "f.last", f"{first}.{l}": "first.l", f"{first}": "first", f"{last}": "last",
        }
        exact = table.get(local)
        if exact:
            return exact
        for k, v in table.items():
            if k == local:
                return v
    elif local == first:
        return "first"
    return None


PATTERN_FORMATS = {
    "first.last": "{first}.{last}", "firstlast": "{first}{last}", "first_last": "{first}_{last}", "first-last": "{first}-{last}",
    "flast": "{f}{last}", "firstl": "{first}{l}", "f.last": "{f}.{last}", "first.l": "{first}.{l}", "first": "{first}", "last": "{last}",
}


def apply_pattern(pattern: str, first: str, last: str) -> str:
    fmt = PATTERN_FORMATS.get(pattern)
    if not fmt:
        return ""
    return fmt.format(first=first, last=last, f=first[:1], l=last[:1]) if "{last}" in fmt or "{l}" in fmt else fmt.format(first=first, last=last, f=first[:1], l=last[:1])


def infer_patterns(known: list[tuple[str, str]], first: str, last: str) -> list[str]:
    """known = [(local_part, 'First Last')] found on the site.  Returns ordered pattern keys."""
    counts: dict[str, int] = {}
    for local, full in known:
        f, l = split_name(full)
        if not f and first:
            f, l = first, last or l
        key = detect_pattern(local, f, l or last)
        if key:
            counts[key] = counts.get(key, 0) + 1
    if counts:
        return [k for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], list(PATTERN_FORMATS).index(kv[0]) if kv[0] in PATTERN_FORMATS else 99))]
    return ["first.last", "first", "flast", "firstl"]


# --------------------------------------------------------------------------- crawler
def _crawl_urls(website: str, max_pages: int) -> list[str]:
    base = website if "://" in website else "https://" + website
    parts = urllib.parse.urlsplit(base)
    root = f"{parts.scheme}://{parts.netloc}"
    host = registrable_domain(parts.hostname or "")
    urls = [root + "/"]
    for p in TARGET_PATHS[1:]:
        urls.append(root + p)
    extra: list[str] = []
    try:
        html = FETCHER.get(root + "/", robots=True)
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            full = urllib.parse.urljoin(root + "/", a["href"])
            try:
                u = urllib.parse.urlsplit(full)
            except ValueError:
                continue
            if not u.netloc or registrable_domain(u.hostname or "") != host:
                continue
            hay = (u.path + " " + (a.get_text(" ", strip=True) or "")).lower()
            if any(h in hay for h in LINK_HINTS) and full.split("#")[0] not in urls and full.split("#")[0] not in extra:
                if not re.search(r"\.(pdf|jpg|jpeg|png|gif|svg|zip|mp4|webp|docx?|xlsx?)(\?|$)", u.path, re.I):
                    extra.append(full.split("#")[0])
    except (FetchError, RobotsDenied):
        pass
    except Exception:
        pass
    for e in extra[:8]:
        if e not in urls:
            urls.append(e)
    return urls[:max(1, max_pages)]


def get_contacts(lead_id: str) -> list[dict[str, Any]]:
    with db() as conn:
        return rows(conn, "SELECT * FROM contacts WHERE lead_id=? ORDER BY confidence DESC, created_at ASC", (lead_id,))


def _contact_confidence(label: str, is_role: bool) -> float:
    if label == "verified":
        return 0.97
    if is_role:
        return 0.86
    return 0.9 if label == "found" else 0.6


def crawl_contacts(lead_id: str, *, max_pages: int | None = None, test_only: bool = False) -> dict[str, Any]:
    """Crawl one lead's website for contacts.  Adds new contacts, never deletes existing ones."""
    s = get_all_settings()
    with db() as conn:
        lead = one(conn, "SELECT * FROM leads WHERE id=?", (lead_id,))
    if not lead:
        raise KeyError("Lead not found")
    website = (lead.get("website") or "").strip()
    domain = (lead.get("domain") or domain_of(website) or "").strip().lower()
    if website and not domain:
        domain = domain_of(website)
    if not website and domain:
        website = "https://" + domain
    result: dict[str, Any] = {"lead_id": lead_id, "pages_fetched": 0, "new_contacts": 0, "errors": [], "notes": [], "crawled_at": utcnow()}
    if not website or not domain:
        result["errors"].append("Lead has no website/domain to crawl")
        return result
    FETCHER.reset_budget()
    pages = 1 if test_only else int(max_pages or s.get("max_pages_per_domain") or 12)
    urls = [website] if test_only else _crawl_urls(website, pages)
    root_host = registrable_domain(domain)
    found_emails: dict[str, dict[str, Any]] = {}
    people: dict[str, dict[str, str]] = {}
    for url in urls:
        try:
            html = FETCHER.get(url, robots=True)
        except (FetchError, RobotsDenied) as exc:
            result["errors"].append(str(exc)[:160])
            continue
        except Exception as exc:
            result["errors"].append(f"{type(exc).__name__}: {str(exc)[:100]}")
            continue
        result["pages_fetched"] += 1
        for d in extract_from_html(html, url):
            host = d["email"].split("@")[-1]
            if host != root_host and not host.endswith("." + root_host):
                continue
            if d["email"] not in found_emails:
                found_emails[d["email"]] = d
        if result["pages_fetched"] <= max(1, pages // 2):
            for p in extract_people(html):
                people.setdefault(p["name"].lower(), p)
    # MX validation per unique domain (usually one)
    domain_mx: dict[str, tuple[bool | None, list[str]]] = {}
    rcpt_enabled = bool(s.get("smtp_rcpt_check"))
    known: list[tuple[str, str]] = []
    all_email_domains: set[str] = set()
    rows_to_insert: list[dict[str, Any]] = []
    for e, d in found_emails.items():
        local, _, host = e.partition("@")
        if local in ROLE_LOCALS:
            is_role = 1
            role = ROLE_LOCALS[local]
            name = ""
            title = role
        else:
            is_role = 0
            name = d.get("name") or _name_from_local(local)
            title = d.get("title") or ""
            if name:
                known.append((local, name))
            role = _role_from_title(title) if title else ("Other" if name else "")
        rows_to_insert.append({"email": e, "label": "found", "is_role": is_role, "name": name, "title": title, "role": role,
                               "pattern": None, "confidence": 0.0, "via": d.get("via") or "page", "source_url": d.get("source_url") or website, "note": ""})
        all_email_domains.add(host)
    # Pattern inference for named people without a published address
    primary_first, primary_last = ("", "")
    inferred: list[dict[str, Any]] = []
    if root_host and domain not in (root_host,):
        pass
    # Names to infer for: people with titles, prioritising target roles (if no direct email exists for them)
    targets = [t.lower() for t in (s.get("target_roles") or [])]
    direct_names = {r["name"].lower() for r in rows_to_insert if r["name"]}
    for p in people.values():
        if p["name"].lower() in direct_names:
            continue
        f, l = split_name(p["name"])
        if not f:
            continue
        pats = infer_patterns(known, f, l)
        pat = pats[0]
        local = apply_pattern(pat, f, l)
        if not local:
            continue
        e = f"{local}@{root_host}"
        if not is_valid_email_syntax(e) or e in found_emails:
            continue
        pr = 0.66 if len(known) >= 2 else (0.58 if len(known) == 1 else 0.5)
        if any(t and t in (p.get("title") or "").lower() for t in targets):
            pr += 0.04
        inferred.append({"email": e, "label": "inferred", "is_role": 0, "name": p["name"], "title": p.get("title") or "", "role": p.get("role") or "Other",
                         "pattern": pat, "confidence": min(0.78, pr), "via": "pattern", "source_url": website,
                         "note": f"Inferred with pattern {pat} from {len(known)} published address(es)"
                                 + ("" if len(known) >= 2 else " (weak evidence — verify before sending)")})
        all_email_domains.add(root_host)
        if len(inferred) >= 12:
            break
    # Fallback: if nothing at all was found and the site blocks crawling, try likely role mailboxes? No — do not guess blindly.
    rows_to_insert.extend(inferred)
    # Validate + insert
    with db() as conn:
        existing = {r["email"].lower() for r in rows(conn, "SELECT email FROM contacts WHERE lead_id=?", (lead_id,))}
    for r in rows_to_insert:
        dom = r["email"].split("@")[-1]
        if dom not in domain_mx:
            domain_mx[dom] = resolve_mx(dom)
        has_mx, hosts = domain_mx[dom]
        r["mx_valid"] = None if has_mx is None else (1 if has_mx else 0)
        r["catchall"] = None
        if has_mx is False:
            r["note"] = (r["note"] + " " if r["note"] else "") + "Domain has no MX record"
            r["confidence"] = 0.05
            if r["is_role"]:
                r["label"] = "inferred"
        elif rcpt_enabled and has_mx and hosts and r["label"] != "inferred":
            probe = smtp_rcpt_probe(r["email"], hosts)
            if probe.get("rcpt") is True and probe.get("catchall") is False:
                r["label"] = "verified"
                r["note"] = (r["note"] + " " if r["note"] else "") + "SMTP RCPT accepted; domain is not catch-all"
            elif probe.get("catchall") is True:
                r["catchall"] = 1
                r["note"] = (r["note"] + " " if r["note"] else "") + "Domain is catch-all; RCPT cannot confirm the mailbox"
                if r["is_role"]:
                    r["label"] = "inferred"
            elif probe.get("rcpt") is False and r["is_role"]:
                r["note"] = (r["note"] + " " if r["note"] else "") + "SMTP RCPT rejected the role mailbox"
                r["confidence"] = 0.3
        if not r["confidence"]:
            r["confidence"] = _contact_confidence(r["label"], bool(r["is_role"]))
        elif r["label"] == "verified":
            r["confidence"] = 0.97
        r["confidence"] = round(float(r["confidence"]), 2)
        if r["email"].lower() in existing:
            if r["label"] in ("found", "verified"):
                with db() as conn:
                    conn.execute("UPDATE contacts SET email_label=?, confidence=MAX(confidence, ?), mx_valid=COALESCE(?, mx_valid), catchall=COALESCE(catchall, ?), source_url=COALESCE(source_url, ?) WHERE lead_id=? AND lower(email)=?",
                                 (r["label"], r["confidence"], r["mx_valid"], r["catchall"], r["source_url"], lead_id, r["email"].lower()))
            continue
        cid = new_id("ct")
        now = utcnow()
        with db() as conn:
            conn.execute(
                "INSERT INTO contacts(id, lead_id, name, title, role, email, email_label, confidence, pattern, mx_valid, catchall, source_url, source_date, is_role, note, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, lead_id, r["name"], r["title"], r["role"], r["email"], r["label"], r["confidence"], r["pattern"], r["mx_valid"], r["catchall"], r["source_url"], now,
                 1 if r["is_role"] else 0, r["note"][:300], now))
            conn.execute("INSERT INTO provenance(id, email, source_url, source_date, snippet, created_at) VALUES (?,?,?,?,?,?)",
                         (new_id("prov"), r["email"], r["source_url"], now, f"{r['via']} on {root_host}: {r['note'] or ('role mailbox' if r['is_role'] else 'published address')}"[:300], now))
        existing.add(r["email"].lower())
        result["new_contacts"] += 1
    if not found_emails and not inferred:
        result["notes"].append("No public email addresses or named people were found on the crawled pages (robots.txt may block crawling).")
    log_app("INFO", "discovery", "Contact crawl finished", {"lead_id": lead_id, "domain": domain, "pages": result["pages_fetched"], "new": result["new_contacts"]})
    return result


def delete_contact(contact_id: str) -> bool:
    with db() as conn:
        cur = conn.execute("DELETE FROM contacts WHERE id=?", (contact_id,))
    return cur.rowcount > 0


def update_contact(contact_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    allowed = {"name", "title", "role", "email", "email_label", "confidence", "is_role", "note", "mx_valid", "catchall"}
    sets, vals = [], []
    for k, v in patch.items():
        if k in allowed:
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return None
    vals.append(contact_id)
    with db() as conn:
        conn.execute(f"UPDATE contacts SET {', '.join(sets)} WHERE id=?", vals)
        return one(conn, "SELECT * FROM contacts WHERE id=?", (contact_id,))
