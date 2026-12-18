"""Sender-domain deliverability checks: SPF, DKIM, DMARC and DNSBL blacklists (pure DNS, no third-party APIs)."""
from __future__ import annotations

import ipaddress
import json
import re
import socket
from typing import Any

from .db import db, log_app, new_id, one, rows
from .util import utcnow

COMMON_DKIM_SELECTORS = ["default", "google", "selector1", "selector2", "k1", "s1", "s2", "mail", "dkim", "smtp", "mandrill", "amazonses", "protonmail", "zoho", "sendgrid", "mailchimp", "krs", "hs1", "hs2"]
DNSBL_ZONES = [
    ("zen.spamhaus.org", "Spamhaus ZEN"), ("bl.spamcop.net", "SpamCop"), ("b.barracudacentral.org", "Barracuda"),
    ("dnsbl.sorbs.net", "SORBS"), ("psbl.surriel.com", "PSBL"), ("dnsbl-1.uceprotect.net", "UCEPROTECT L1"),
    ("dnsbl-2.uceprotect.net", "UCEPROTECT L2"), ("all.s5h.net", "s5h.net"), ("ubl.unsubscore.com", "Lashback UBL"),
    ("spam.dnsbl.manitu.net", "Manitu"), ("truncate.gbudb.net", "GBUdb"), ("blackholes.mail-abuse.org", "Mail-abuse"),
]
MAX_SPF_LOOKUPS = 10


class DNSUnavailable(Exception):
    pass


def _resolver(timeout: float = 4.0):
    try:
        import dns.resolver

        r = dns.resolver.Resolver(configure=True)
        r.timeout = timeout
        r.lifetime = timeout
        return r
    except Exception as exc:  # pragma: no cover
        raise DNSUnavailable(str(exc))


def query_records(name: str, rdtype: str, timeout: float = 4.0) -> list[str]:
    """Return record strings; empty list if NODATA/NXDOMAIN; raises DNSUnavailable on transport failures."""
    import dns.exception
    import dns.resolver

    try:
        res = _resolver(timeout)
    except DNSUnavailable:
        raise
    try:
        ans = res.resolve(name, rdtype)
        out = []
        for r in ans:
            if rdtype == "TXT":
                out.append("".join(part.decode() if isinstance(part, bytes) else str(part) for part in getattr(r, "strings", []) or [str(r)]))
            elif rdtype == "MX":
                out.append(f"{r.preference} {str(r.exchange).rstrip('.')}")
            elif rdtype == "A":
                out.append(str(r))
            else:
                out.append(str(r).strip('"'))
        return out
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except (dns.resolver.NoNameservers, dns.resolver.LifetimeTimeout, dns.exception.Timeout) as exc:
        raise DNSUnavailable(f"DNS timeout for {name} {rdtype}") from exc


# --------------------------------------------------------------------------- SPF
_SPF_MECH = re.compile(r"^([+\-~?]?)(all|include|a|mx|ptr|ip4|ip6|exists|redirect)(?::(.*))?$", re.I)


def analyze_spf(records: list[str]) -> dict[str, Any]:
    spf = [r for r in records if r.strip().lower().startswith("v=spf1")]
    base: dict[str, Any] = {"found": bool(spf), "valid": False, "record": spf[0] if spf else "", "all": None, "lookups": 0, "lookup_limit_ok": True, "multiple": len(spf) > 1, "issues": [], "status": "fail"}
    if not spf:
        base["issues"].append("No SPF record found. Publish a TXT record like: v=spf1 include:<your mail provider> -all")
        return base
    if len(spf) > 1:
        base["issues"].append("Multiple SPF records exist; receivers treat this as a permanent SPF error. Merge them into one.")
    rec = spf[0].strip()
    terms = rec.split()[1:]
    lookups = 0
    for term in terms:
        m = _SPF_MECH.match(term)
        if not m:
            if term.lower() not in ("v=spf1",):
                base["issues"].append(f"Unrecognised SPF term: {term}")
            continue
        qual, mech, arg = m.group(1), m.group(2).lower(), m.group(3)
        if mech == "all":
            base["all"] = qual or "+"
        elif mech in ("include", "a", "mx", "ptr", "exists", "redirect"):
            lookups += 1
    base["lookups"] = lookups
    base["lookup_limit_ok"] = lookups <= MAX_SPF_LOOKUPS
    if lookups > MAX_SPF_LOOKUPS:
        base["issues"].append(f"SPF uses {lookups} DNS lookups (limit is {MAX_SPF_LOOKUPS}); receivers will return PermError.")
    if base["all"] is None:
        base["issues"].append("SPF has no 'all' mechanism; add '~all' (softfail) or '-all' (hardfail).")
    elif base["all"] == "+":
        base["issues"].append("SPF ends with '+all', which lets anyone send as your domain. Use '~all' or '-all'.")
    elif base["all"] == "?":
        base["issues"].append("SPF uses '?all' (neutral), which gives receivers no guidance. Use '~all' or '-all'.")
    elif base["all"] == "~":
        pass  # softfail is acceptable; note below
    # Decide overall status
    hard_fail = any("permanent SPF error" in i or "DNS lookups" in i or "+all" in i or "Unrecognised" in i for i in base["issues"])
    if not base["multiple"] and not hard_fail and base["all"] in ("-", "~", "?"):
        base["valid"] = base["all"] in ("-", "~")
        base["status"] = "pass" if base["all"] == "-" else ("warn" if base["all"] == "~" else "warn")
    else:
        base["status"] = "fail"
        if len(spf) > 1:
            base["valid"] = False
    return base


# --------------------------------------------------------------------------- DKIM
def analyze_dkim(domain: str, selectors: list[str] | None = None, extra_selectors: list[str] | None = None) -> dict[str, Any]:
    sels = list(dict.fromkeys((selectors or []) + COMMON_DKIM_SELECTORS + (extra_selectors or [])))
    found: list[dict[str, Any]] = []
    unknown = 0
    for sel in sels:
        name = f"{sel}._domainkey.{domain}"
        try:
            recs = query_records(name, "TXT")
        except DNSUnavailable:
            unknown += 1
            continue
        for rec in recs:
            low = rec.lower().replace(" ", "")
            if "v=dkim1" in low or "p=" in low:
                p = ""
                mp = re.search(r"(?:^|;)p=([^;]*)", rec.replace(" ", ""), re.I)
                if mp:
                    p = mp.group(1)
                bits = 0
                if p:
                    try:
                        import base64

                        der = base64.b64decode(p)
                        # SubjectPublicKeyInfo: last 3 bytes; RSA modulus length in bits ≈ (len(der)-38)*8 for 2048-bit keys, approximate via DER header.
                        bits = _rsa_bits_from_spki(der)
                    except Exception:
                        bits = 0
                found.append({"selector": sel, "record": rec[:300], "key_bits": bits, "revoked": p == "", "valid": bool(p) and "v=dkim1" in low.replace("v=dkim1", "v=dkim1")})
                break
    valid = [f for f in found if f["valid"] and not f["revoked"]]
    issues: list[str] = []
    if not valid:
        issues.append("No DKIM key found at common selectors. Enable DKIM signing in your mail provider and publish the TXT record (<selector>._domainkey." + domain + ").")
    for f in valid:
        if f["key_bits"] and f["key_bits"] < 1024:
            issues.append(f"DKIM selector '{f['selector']}' uses a weak {f['key_bits']}-bit key; rotate to 2048-bit.")
        elif f["key_bits"] == 0:
            pass
    status = "pass" if valid and not any("weak" in i for i in issues) else ("warn" if valid else ("unknown" if unknown == len(sels) else "fail"))
    return {"found": found, "valid": bool(valid), "status": status, "issues": issues, "checked_selectors": len(sels), "unknown": unknown}


def _rsa_bits_from_spki(der: bytes) -> int:
    # Try cryptography for an exact answer; fall back to a length heuristic.
    try:
        from cryptography.hazmat.primitives import serialization

        key = serialization.load_der_public_key(der)
        return int(getattr(key, "key_size", 0) or 0)
    except Exception:
        pass
    # DER of an RSA SPKI is roughly key_bytes + 38 bytes of header/parameters.
    return max(0, (len(der) - 38) * 8) if len(der) > 100 else 0


# --------------------------------------------------------------------------- DMARC
def analyze_dmarc(records: list[str]) -> dict[str, Any]:
    dm = [r for r in records if r.strip().lower().startswith("v=dmarc1")]
    base: dict[str, Any] = {"found": bool(dm), "valid": False, "record": dm[0] if dm else "", "policy": None, "subdomain_policy": None, "pct": 100, "rua": "", "issues": [], "status": "fail"}
    if not dm:
        base["issues"].append("No DMARC record at _dmarc.<domain>. Publish: v=DMARC1; p=none; rua=mailto:dmarc@<domain> (start with p=none, then tighten to quarantine/reject).")
        return base
    if len(dm) > 1:
        base["issues"].append("Multiple DMARC records found; receivers will ignore all of them.")
    rec = dm[0].strip()
    tags: dict[str, str] = {}
    for part in rec.split(";"):
        if "=" in part:
            k, _, v = part.partition("=")
            tags[k.strip().lower()] = v.strip()
    p = (tags.get("p") or "").lower()
    sp = (tags.get("sp") or "").lower()
    base["policy"] = p or None
    base["subdomain_policy"] = sp or None
    base["rua"] = tags.get("rua") or tags.get("ruf") or ""
    try:
        base["pct"] = int(tags.get("pct") or 100)
    except ValueError:
        base["pct"] = 100
    if p not in ("none", "quarantine", "reject"):
        base["issues"].append("DMARC record has no valid 'p=' policy (must be none, quarantine or reject).")
        base["status"] = "fail"
        return base
    if len(dm) > 1:
        base["status"] = "fail"
        return base
    if p == "none":
        base["issues"].append("DMARC policy is 'p=none' (monitor only). Move to 'quarantine' or 'reject' once reports look clean.")
        base["status"] = "warn"
    elif p == "quarantine":
        base["issues"].append("DMARC policy is 'quarantine'; 'reject' gives the strongest protection once you are confident.")
        base["status"] = "warn"
    else:
        base["status"] = "pass"
    if not base["rua"]:
        base["issues"].append("DMARC has no rua= reporting address, so you will not receive aggregate reports.")
    if base["pct"] < 100:
        base["issues"].append(f"DMARC pct={base['pct']} applies the policy to only part of your mail.")
    if sp and sp == "none" and p != "none":
        base["issues"].append("Subdomain policy sp=none weakens protection for subdomains.")
    base["valid"] = p in ("none", "quarantine", "reject") and len(dm) == 1
    return base


# --------------------------------------------------------------------------- blacklists
def _to_ip(host: str) -> str | None:
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    try:
        return socket.gethostbyname(host)
    except OSError:
        return None


def check_blacklists(ip: str | None, *, timeout: float = 3.0) -> dict[str, Any]:
    out: dict[str, Any] = {"ip": ip, "checked": 0, "listed_on": [], "clean": None, "errors": [], "zones": len(DNSBL_ZONES)}
    if not ip:
        out["errors"].append("Could not resolve a sending IP for the domain's MX host")
        return out
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        out["errors"].append(f"Invalid IP: {ip}")
        return out
    if addr.version != 4:
        out["errors"].append("IPv6 blacklist lookup is not supported")
        return out
    rev = ".".join(reversed(ip.split(".")))
    for zone, label in DNSBL_ZONES:
        try:
            res = query_records(f"{rev}.{zone}", "A", timeout=timeout)
            out["checked"] += 1
            if res:
                out["listed_on"].append({"zone": zone, "label": label, "answer": res[0]})
        except DNSUnavailable as exc:
            out["errors"].append(str(exc)[:100])
        except Exception as exc:
            out["errors"].append(f"{zone}: {type(exc).__name__}")
    out["clean"] = out["checked"] > 0 and not out["listed_on"]
    return out


# --------------------------------------------------------------------------- orchestration
def check_domain(domain: str, *, account_id: str | None = None, extra_selectors: list[str] | None = None, run_dnsbl: bool = True) -> dict[str, Any]:
    domain = (domain or "").strip().lower().removeprefix("www.")
    if not domain or "." not in domain:
        raise ValueError("A valid sender domain is required")
    result: dict[str, Any] = {"domain": domain, "checked_at": utcnow(), "account_id": account_id, "score": 0, "grade": "F", "warnings": [], "recommendations": []}
    try:
        txt = query_records(domain, "TXT")
        result["spf"] = analyze_spf(txt)
    except DNSUnavailable as exc:
        result["spf"] = {"found": False, "valid": False, "status": "unknown", "issues": [f"DNS lookup failed: {exc}"], "all": None, "lookups": 0, "record": ""}
    mx: list[str] = []
    try:
        mx = query_records(domain, "MX")
    except DNSUnavailable:
        pass
    mx_hosts = [m.split()[-1] for m in mx if m.split()]
    result["mx_hosts"] = mx_hosts
    result["dkim"] = analyze_dkim(domain, None, extra_selectors)
    try:
        result["dmarc"] = analyze_dmarc(query_records("_dmarc." + domain, "TXT"))
    except DNSUnavailable as exc:
        result["dmarc"] = {"found": False, "valid": False, "status": "unknown", "issues": [f"DNS lookup failed: {exc}"], "policy": None}
    ip = None
    ip_source = ""
    for h in mx_hosts[:3]:
        cand = _to_ip(h)
        if cand:
            ip, ip_source = cand, f"MX host {h}"
            break
    if not ip:
        cand = _to_ip(domain)
        if cand:
            ip, ip_source = cand, f"Domain A record {domain}"
    result["sending_ip"] = ip
    result["ip_source"] = ip_source
    result["blacklists"] = check_blacklists(ip) if run_dnsbl else {"ip": ip, "checked": 0, "listed_on": [], "clean": None, "errors": []}
    # Score: SPF 30, DKIM 30, DMARC 25, blacklist 15
    score = 0
    spf, dkim, dmarc, bl = result["spf"], result["dkim"], result["dmarc"], result["blacklists"]
    score += 30 if spf.get("status") == "pass" else (18 if spf.get("found") and spf.get("status") == "warn" else 0)
    score += 30 if dkim.get("status") == "pass" else (18 if dkim.get("valid") else 0)
    score += 25 if dmarc.get("status") == "pass" else (15 if dmarc.get("valid") and dmarc.get("status") == "warn" else 0)
    if bl.get("clean") is True:
        score += 15
    elif bl.get("listed_on"):
        score += 0
    else:
        score += 8 if bl.get("checked") else 0
    if bl.get("listed_on"):
        score = max(0, score - 30)
    result["score"] = score
    result["grade"] = "A" if score >= 90 else "B" if score >= 75 else "C" if score >= 55 else "D" if score >= 35 else "F"
    for k in ("spf", "dkim", "dmarc"):
        result["warnings"].extend(result[k].get("issues") or [])
    if bl.get("listed_on"):
        result["warnings"].append("Sending IP is listed on: " + ", ".join(x["label"] for x in bl["listed_on"]) + ". Request delisting and fix underlying complaints before sending.")
    elif bl.get("errors"):
        result["warnings"].append("Some blacklist zones could not be checked: " + "; ".join(bl["errors"][:2]))
    if not spf.get("found"):
        result["recommendations"].append("Add an SPF TXT record listing your mail provider and ending in ~all.")
    if not dkim.get("valid"):
        result["recommendations"].append("Turn on DKIM signing in your mailbox provider and publish its selector record.")
    if not dmarc.get("found"):
        result["recommendations"].append("Publish a DMARC record starting at p=none with a rua= reporting address, then tighten to quarantine/reject.")
    if not result["recommendations"]:
        result["recommendations"].append("Authentication looks good. Keep volume low, warm up gradually and honour opt-outs.")
    rid = new_id("del")
    with db() as conn:
        conn.execute("INSERT INTO deliverability_checks(id, domain, result, checked_at) VALUES (?,?,?,?)", (rid, domain, json.dumps(result), result["checked_at"]))
    log_app("INFO", "deliverability", "Deliverability check finished", {"domain": domain, "score": score, "grade": result["grade"]})
    result["id"] = rid
    return result


def latest_check(domain: str) -> dict[str, Any] | None:
    with db() as conn:
        r = one(conn, "SELECT * FROM deliverability_checks WHERE domain=? ORDER BY checked_at DESC, rowid DESC LIMIT 1", (domain.lower(),))
    if not r:
        return None
    try:
        res = json.loads(r["result"])
    except ValueError:
        return None
    res["id"] = r["id"]
    return res


def history(limit: int = 20) -> list[dict[str, Any]]:
    with db() as conn:
        rs = rows(conn, "SELECT * FROM deliverability_checks ORDER BY checked_at DESC, rowid DESC LIMIT ?", (limit,))
    out = []
    for r in rs:
        try:
            d = json.loads(r["result"])
        except ValueError:
            d = {}
        out.append({"id": r["id"], "domain": r["domain"], "checked_at": r["checked_at"], "score": d.get("score"), "grade": d.get("grade"), "listed": bool((d.get("blacklists") or {}).get("listed_on"))})
    return out


def sender_domains() -> list[dict[str, str]]:
    with db() as conn:
        accts = rows(conn, "SELECT id, name, email, provider FROM accounts")
    out, seen = [], set()
    for a in accts:
        dom = (a.get("email") or "").split("@")[-1].lower()
        if dom and dom not in seen:
            seen.add(dom)
            out.append({"domain": dom, "account_id": a["id"], "account_name": a.get("name") or a.get("email")})
    return out


def check_all_accounts(extra_selectors: dict[str, list[str]] | None = None) -> list[dict[str, Any]]:
    results = []
    for d in sender_domains():
        try:
            res = check_domain(d["domain"], account_id=d["account_id"], extra_selectors=(extra_selectors or {}).get(d["domain"]))
            res["account_name"] = d.get("account_name")
            results.append(res)
        except Exception as exc:
            results.append({"domain": d["domain"], "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    return results
