"""Leads, discovery jobs, contacts and deliverability API."""
from __future__ import annotations

import threading
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from . import deliverability as deliv
from .api_common import as_bool, as_float, as_int, ensure_dict
from .db import db, get_all_settings, one, rows
from .discovery import (FETCHERS, SCHEDULER, SOURCES, add_lead_manual, crawl_contacts, create_job, delete_contact, delete_lead, discovery_status,
                        get_job, get_lead, job_has_more, list_jobs, list_leads, llm_rescore_lead, rescore_lead, run_job, update_contact, update_lead)
from .discovery.contacts import get_contacts, validate_lead_domains_mx

router = APIRouter()
_ACTIVE_JOBS: dict[str, threading.Thread] = {}


# --------------------------------------------------------------------------- leads
@router.get("/api/leads")
def leads_list(status: str | None = None, source: str | None = None, min_score: float | None = None, country: str | None = None, q: str | None = None,
               with_contact: bool = False, limit: int = Query(200, ge=1, le=1000), offset: int = 0) -> dict[str, Any]:
    ls = list_leads(status=status, source=source, min_score=min_score, country=country, q=q, limit=min(1000, limit * (3 if with_contact else 1)), offset=offset)
    if with_contact:
        ls = [l for l in ls if l.get("contact_count")]
    ls = ls[:limit]
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM leads").fetchone()["n"]
        by_source = {r["source"]: r["n"] for r in rows(conn, "SELECT source, COUNT(*) AS n FROM leads GROUP BY source ORDER BY n DESC")}
        by_stage = {r["stage"]: r["n"] for r in rows(conn, "SELECT stage, COUNT(*) AS n FROM leads GROUP BY stage")}
    return {"total": total, "by_source": by_source, "by_stage": by_stage, "leads": ls}


@router.post("/api/leads")
def leads_create(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    try:
        lead = add_lead_manual(payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"lead": lead}


@router.get("/api/leads/queue")
def leads_queue(min_score: float = 0.0, require_contact: bool = False, limit: int = Query(50, ge=1, le=500)) -> dict[str, Any]:
    ls = list_leads(min_score=min_score, limit=500)
    if require_contact:
        ls = [l for l in ls if l.get("contact_count")]
    return {"queue": ls[:limit], "count": len(ls)}


@router.get("/api/leads/{lead_id}")
def leads_get(lead_id: str) -> dict[str, Any]:
    lead = get_lead(lead_id)
    if not lead:
        raise HTTPException(404, "Lead not found")
    return {"lead": lead}


@router.patch("/api/leads/{lead_id}")
def leads_update(lead_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    if "score" in payload and payload["score"] is not None:
        payload["score"] = max(0.0, min(100.0, as_float(payload["score"])))
    lead = update_lead(lead_id, payload)
    if not lead:
        raise HTTPException(404, "Lead not found")
    return {"lead": lead}


@router.delete("/api/leads/{lead_id}")
def leads_delete(lead_id: str) -> dict[str, Any]:
    return {"deleted": delete_lead(lead_id)}


@router.post("/api/leads/{lead_id}/crawl")
def leads_crawl(lead_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    lead = get_lead(lead_id)
    if not lead:
        raise HTTPException(404, "Lead not found")
    try:
        res = crawl_contacts(lead_id, max_pages=as_int(payload.get("max_pages")) if payload.get("max_pages") else None, test_only=as_bool(payload.get("test_only", False)))
    except KeyError:
        raise HTTPException(404, "Lead not found")
    lead = rescore_lead(lead_id)
    return {"result": res, "lead": get_lead(lead_id)}


@router.post("/api/leads/{lead_id}/rescore")
def leads_rescore(lead_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    if as_bool(payload.get("use_llm", False)):
        lead = llm_rescore_lead(lead_id)
    else:
        lead = rescore_lead(lead_id)
    if not lead:
        raise HTTPException(404, "Lead not found")
    return {"lead": get_lead(lead_id)}


# --------------------------------------------------------------------------- contacts
@router.get("/api/contacts")
def contacts_list(lead_id: str | None = None) -> dict[str, Any]:
    with db() as conn:
        if lead_id:
            cs = rows(conn, "SELECT * FROM contacts WHERE lead_id=? ORDER BY confidence DESC, created_at ASC", (lead_id,))
        else:
            cs = rows(conn, """SELECT c.*, l.company AS company, l.domain AS lead_domain, l.country AS lead_country FROM contacts c LEFT JOIN leads l ON l.id=c.lead_id
                               ORDER BY c.created_at DESC LIMIT 500""")
        provs = rows(conn, "SELECT * FROM provenance ORDER BY created_at DESC LIMIT 1000")
    by_email: dict[str, list[dict[str, Any]]] = {}
    for p in provs:
        by_email.setdefault((p.get("email") or "").lower(), []).append(p)
    for c in cs:
        c["provenance"] = by_email.get((c.get("email") or "").lower(), [])
    return {"contacts": cs}


@router.patch("/api/contacts/{contact_id}")
def contacts_update(contact_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    c = update_contact(contact_id, payload)
    if not c:
        raise HTTPException(404, "Contact not found")
    with db() as conn:
        provs = rows(conn, "SELECT * FROM provenance WHERE lower(email)=lower(?) ORDER BY created_at DESC", (c["email"],))
    c["provenance"] = provs
    return {"contact": c}


@router.delete("/api/contacts/{contact_id}")
def contacts_delete(contact_id: str) -> dict[str, Any]:
    return {"deleted": delete_contact(contact_id)}


@router.post("/api/contacts/validate-mx")
def contacts_validate_mx() -> dict[str, Any]:
    return validate_lead_domains_mx()


# --------------------------------------------------------------------------- discovery
def _run_job_bg(job_id: str) -> None:
    def worker() -> None:
        try:
            run_job(job_id)
        finally:
            _ACTIVE_JOBS.pop(job_id, None)

    _ACTIVE_JOBS[job_id] = threading.Thread(target=worker, name=f"discovery-{job_id}", daemon=True)
    _ACTIVE_JOBS[job_id].start()


@router.get("/api/discovery/status")
def discovery_get_status() -> dict[str, Any]:
    st = discovery_status()
    st["active_jobs"] = list(_ACTIVE_JOBS.keys())
    st["jobs"] = list_jobs(20)
    st["country_options"] = ["United States", "United Kingdom", "Germany", "France", "Netherlands", "India", "Singapore", "Canada", "Australia"]
    return st


@router.get("/api/discovery/jobs")
def discovery_jobs(limit: int = 50) -> dict[str, Any]:
    js = list_jobs(limit)
    for j in js:
        j["has_more"] = job_has_more(j)
        j["active"] = j["id"] in _ACTIVE_JOBS
    return {"jobs": js, "active_jobs": list(_ACTIVE_JOBS.keys())}


@router.post("/api/discovery/jobs")
def discovery_create(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    source = str(payload.get("source") or "")
    if source not in FETCHERS:
        raise HTTPException(400, f"Unknown source. Valid sources: {', '.join(SOURCES)}")
    job = create_job(source, country=str(payload.get("country") if payload.get("country") is not None else ""), sector=str(payload.get("sector") or ""), status="queued")
    if as_bool(payload.get("run", True)):
        _run_job_bg(job["id"])
    job = get_job(job["id"]) or job
    job["active"] = job["id"] in _ACTIVE_JOBS
    return {"job": job}


@router.post("/api/discovery/jobs/{job_id}/run")
def discovery_run_job(job_id: str) -> dict[str, Any]:
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job_id in _ACTIVE_JOBS:
        return {"job": job, "active": True}
    _run_job_bg(job_id)
    job = get_job(job_id) or job
    job["active"] = True
    return {"job": job}


@router.get("/api/discovery/jobs/{job_id}")
def discovery_get_job(job_id: str) -> dict[str, Any]:
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    job["has_more"] = job_has_more(job)
    job["active"] = job_id in _ACTIVE_JOBS
    return {"job": job}


@router.delete("/api/discovery/jobs/{job_id}")
def discovery_delete_job(job_id: str) -> dict[str, Any]:
    with db() as conn:
        cur = conn.execute("DELETE FROM discovery_jobs WHERE id=?", (job_id,))
    return {"deleted": cur.rowcount > 0}


@router.post("/api/discovery/trigger")
def discovery_trigger() -> dict[str, Any]:
    SCHEDULER.trigger()
    return {"triggered": True, "status": discovery_status()}


@router.post("/api/discovery/scheduler")
def discovery_scheduler(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    if "paused" in payload:
        SCHEDULER.set_paused(as_bool(payload["paused"]))
    return {"status": discovery_status()}


# --------------------------------------------------------------------------- deliverability
@router.get("/api/deliverability/domains")
def deliverability_domains() -> dict[str, Any]:
    return {"domains": deliv.sender_domains()}


@router.post("/api/deliverability/check")
def deliverability_check(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    run_dnsbl = as_bool(payload.get("run_dnsbl", True))
    selectors = payload.get("dkim_selectors") or None
    if payload.get("account_id"):
        acct = one_account(str(payload["account_id"]))
        if not acct:
            raise HTTPException(404, "Account not found")
        domain = acct["email"].split("@")[-1]
        res = deliv.check_domain(domain, account_id=acct["id"], extra_selectors=selectors, run_dnsbl=run_dnsbl)
        return {"result": res}
    domain = str(payload.get("domain") or "").strip().lower()
    if not domain:
        raise HTTPException(400, "domain or account_id is required")
    res = deliv.check_domain(domain, extra_selectors=selectors, run_dnsbl=run_dnsbl)
    return {"result": res}


def one_account(account_id: str) -> dict[str, Any] | None:
    with db() as conn:
        return one(conn, "SELECT * FROM accounts WHERE id=?", (account_id,))


@router.post("/api/deliverability/check-accounts")
def deliverability_check_accounts() -> dict[str, Any]:
    return {"results": deliv.check_all_accounts()}


@router.get("/api/deliverability/history")
def deliverability_history(limit: int = 25) -> dict[str, Any]:
    return {"history": deliv.history(limit)}


@router.get("/api/deliverability/latest")
def deliverability_latest(domain: str) -> dict[str, Any]:
    return {"result": deliv.latest_check(domain)}
