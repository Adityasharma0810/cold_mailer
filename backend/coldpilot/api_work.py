"""Campaigns, personas, drafts and the approval queue API."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from .api_common import as_bool, as_float, as_int, ensure_dict, require_unlocked
from .campaigns import (ENGINE, add_leads_to_campaign, approve_draft, campaign_leads, campaign_stats, create_campaign, create_persona, delete_campaign,
                        delete_persona, generate_for_campaign, generate_variants, get_campaign, get_draft, get_persona, list_campaigns, list_drafts,
                        list_personas, pause_campaign, process_campaigns_once, reject_draft, remove_campaign_lead, resume_campaign, send_draft,
                        update_campaign, update_draft, update_persona)
from .db import db, get_all_settings, one, rows
from .mail.sender import check_send_policy

router = APIRouter()


# --------------------------------------------------------------------------- personas
@router.get("/api/personas")
def personas_list() -> dict[str, Any]:
    return {"personas": list_personas()}


@router.post("/api/personas")
def personas_create(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"persona": create_persona(ensure_dict(payload))}


@router.get("/api/personas/{persona_id}")
def personas_get(persona_id: str) -> dict[str, Any]:
    p = get_persona(persona_id)
    if not p:
        raise HTTPException(404, "Persona not found")
    return {"persona": p}


@router.put("/api/personas/{persona_id}")
def personas_update(persona_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"persona": update_persona(persona_id, ensure_dict(payload))}


@router.delete("/api/personas/{persona_id}")
def personas_delete(persona_id: str) -> dict[str, Any]:
    return {"deleted": delete_persona(persona_id)}


# --------------------------------------------------------------------------- campaigns
def _campaign_with_stats(c: dict[str, Any]) -> dict[str, Any]:
    with db() as conn:
        c["lead_count"] = conn.execute("SELECT COUNT(*) AS n FROM campaign_leads WHERE campaign_id=?", (c["id"],)).fetchone()["n"]
    c["stats"] = campaign_stats(c["id"])
    return c


@router.get("/api/campaigns")
def campaigns_list() -> dict[str, Any]:
    cs = [_campaign_with_stats(c) for c in list_campaigns()]
    return {"campaigns": cs, "engine": ENGINE.status() if hasattr(ENGINE, "status") else {"running": bool(getattr(ENGINE, "_thread", None) and ENGINE._thread.is_alive())}}


@router.post("/api/campaigns")
def campaigns_create(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    if payload.get("auto_send"):
        if payload.get("status") == "active" or payload.get("activate"):
            pass
    c = create_campaign(payload)
    if payload.get("activate"):
        c = update_campaign(c["id"], {"status": "active"})
    return {"campaign": _campaign_with_stats(c)}


@router.get("/api/campaigns/{campaign_id}")
def campaigns_get(campaign_id: str) -> dict[str, Any]:
    c = get_campaign(campaign_id)
    if not c:
        raise HTTPException(404, "Campaign not found")
    c = _campaign_with_stats(c)
    c["leads"] = campaign_leads(campaign_id)
    with db() as conn:
        c["drafts"] = [dict(d) for d in rows(conn, "SELECT id, kind, status, variant, ab_group, subject, step, created_at, sent_at FROM drafts WHERE campaign_id=? ORDER BY created_at DESC LIMIT 100", (campaign_id,))]
    return {"campaign": c}


@router.put("/api/campaigns/{campaign_id}")
def campaigns_update(campaign_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"campaign": _campaign_with_stats(update_campaign(campaign_id, ensure_dict(payload)))}


@router.delete("/api/campaigns/{campaign_id}")
def campaigns_delete(campaign_id: str) -> dict[str, Any]:
    return {"deleted": delete_campaign(campaign_id)}


@router.post("/api/campaigns/{campaign_id}/pause")
def campaigns_pause(campaign_id: str) -> dict[str, Any]:
    return {"campaign": _campaign_with_stats(pause_campaign(campaign_id))}


@router.post("/api/campaigns/{campaign_id}/resume")
def campaigns_resume(campaign_id: str) -> dict[str, Any]:
    if get_all_settings().get("kill_switch"):
        raise HTTPException(409, "The global kill switch is ON. Turn it off in Settings before resuming campaigns.")
    return {"campaign": _campaign_with_stats(resume_campaign(campaign_id))}


@router.post("/api/campaigns/{campaign_id}/start")
def campaigns_start(campaign_id: str) -> dict[str, Any]:
    c = get_campaign(campaign_id)
    if not c:
        raise HTTPException(404, "Campaign not found")
    if get_all_settings().get("kill_switch"):
        raise HTTPException(409, "The global kill switch is ON. Turn it off in Settings before starting campaigns.")
    return {"campaign": _campaign_with_stats(update_campaign(campaign_id, {"status": "active"}))}


@router.post("/api/campaigns/{campaign_id}/leads")
def campaigns_add_leads(campaign_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    res = add_leads_to_campaign(campaign_id, lead_ids=payload.get("lead_ids") or None, contact_ids=payload.get("contact_ids") or None, limit=as_int(payload.get("limit") or 50))
    return {"result": res, "leads": campaign_leads(campaign_id)}


@router.get("/api/campaigns/{campaign_id}/leads")
def campaigns_leads_get(campaign_id: str) -> dict[str, Any]:
    return {"leads": campaign_leads(campaign_id)}


@router.delete("/api/campaigns/{campaign_id}/leads/{campaign_lead_id}")
def campaigns_lead_remove(campaign_id: str, campaign_lead_id: str) -> dict[str, Any]:
    return {"deleted": remove_campaign_lead(campaign_lead_id)}


@router.post("/api/campaigns/{campaign_id}/variants")
def campaigns_variants(campaign_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    contact_id = str(payload.get("contact_id") or "")
    if not contact_id:
        raise HTTPException(400, "contact_id is required")
    drafts = generate_variants(campaign_id, contact_id, update_status=as_bool(payload.get("update_status", False)))
    return {"drafts": drafts}


@router.post("/api/campaigns/{campaign_id}/generate")
def campaigns_generate(campaign_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    res = generate_for_campaign(campaign_id, limit=as_int(payload.get("limit") or 3))
    return res


@router.post("/api/campaigns/{campaign_id}/tick")
def campaigns_tick(campaign_id: str) -> dict[str, Any]:
    res = process_campaigns_once(generate=True, send=True, limit=2)
    return res


@router.get("/api/campaigns/{campaign_id}/stats")
def campaigns_stats(campaign_id: str) -> dict[str, Any]:
    if not get_campaign(campaign_id):
        raise HTTPException(404, "Campaign not found")
    return campaign_stats(campaign_id)


@router.get("/api/stats/ab")
def stats_ab(campaign_id: str | None = None) -> dict[str, Any]:
    return campaign_stats(campaign_id)


# --------------------------------------------------------------------------- drafts / approval queue
def _queue_counts() -> dict[str, int]:
    with db() as conn:
        out = {r["status"]: r["n"] for r in rows(conn, "SELECT status, COUNT(*) AS n FROM drafts GROUP BY status")}
        out["needs_attention_replies"] = conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE status='pending' AND kind='reply'").fetchone()["n"]
    return out


@router.get("/api/drafts")
def drafts_list(status: str | None = None, campaign_id: str | None = None, thread_id: str | None = None, limit: int = Query(200, ge=1, le=500)) -> dict[str, Any]:
    ds = list_drafts(status=status, campaign_id=campaign_id, thread_id=thread_id, limit=limit)
    out = []
    for d in ds:
        extra = get_draft(d["id"])
        if extra:
            extra.pop("body", None)
            out.append(extra)
        else:
            out.append(d)
    return {"drafts": out, "counts": _queue_counts()}


@router.get("/api/drafts/{draft_id}")
def drafts_get(draft_id: str) -> dict[str, Any]:
    d = get_draft(draft_id)
    if not d:
        raise HTTPException(404, "Draft not found")
    # Dry-run preview of policy checks without changing state.
    try:
        acct_row = None
        with db() as conn:
            if d.get("account_id"):
                acct_row = one(conn, "SELECT * FROM accounts WHERE id=?", (d["account_id"],))
            elif d.get("campaign_id"):
                camp = one(conn, "SELECT account_id FROM campaigns WHERE id=?", (d["campaign_id"],))
                if camp and camp.get("account_id"):
                    acct_row = one(conn, "SELECT * FROM accounts WHERE id=?", (camp["account_id"],))
            if not acct_row:
                r = one(conn, "SELECT * FROM accounts ORDER BY created_at ASC LIMIT 1")
                acct_row = r
        lead = one_row(d.get("lead_id")) if d.get("lead_id") else None
        d["policy_preview"] = check_send_policy(acct_row, d.get("contact_email") or "", country=(lead or {}).get("country"), enforce_window=False) if acct_row and d.get("contact_email") else ("No sender account configured" if not acct_row else None)
    except Exception as exc:
        d["policy_preview"] = f"Policy check failed: {type(exc).__name__}"
    return {"draft": d}


def one_row(lead_id: str | None) -> dict[str, Any] | None:
    if not lead_id:
        return None
    with db() as conn:
        return one(conn, "SELECT * FROM leads WHERE id=?", (lead_id,))


@router.put("/api/drafts/{draft_id}")
def drafts_update(draft_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    payload = ensure_dict(payload)
    d = update_draft(draft_id, payload.get("subject"), payload.get("body"), recheck=as_bool(payload.get("recheck", True)),
                     run_llm=as_bool(payload.get("run_llm", True)),
                     include_files=as_bool(payload["include_files"]) if "include_files" in payload else None)
    return {"draft": d}


@router.post("/api/drafts/{draft_id}/fact-check")
def drafts_fact_check(draft_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    d = get_draft(draft_id)
    if not d:
        raise HTTPException(404, "Draft not found")
    d = update_draft(draft_id, d["subject"], d["body"], recheck=True, run_llm=as_bool(payload.get("run_llm", True)))
    return {"draft": d}


@router.post("/api/drafts/{draft_id}/approve")
def drafts_approve(draft_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    send_now = as_bool(payload.get("send_now", False))
    if send_now:
        require_unlocked()
    res = approve_draft(draft_id, send_now=send_now, actor="user")
    return {"result": res, "draft": get_draft(draft_id)}


@router.post("/api/drafts/{draft_id}/reject")
def drafts_reject(draft_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    return {"draft": reject_draft(draft_id, str(payload.get("reason") or "Rejected by reviewer"))}


@router.post("/api/drafts/{draft_id}/send")
def drafts_send(draft_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    payload = ensure_dict(payload or {})
    require_unlocked()
    res = send_draft(draft_id, enforce_window=as_bool(payload.get("enforce_window", False)))
    return {"result": res, "draft": get_draft(draft_id)}


@router.post("/api/drafts/{draft_id}/unreject")
def drafts_unreject(draft_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    d = get_draft(draft_id)
    if not d:
        raise HTTPException(404, "Draft not found")
    if d["status"] != "rejected":
        return {"draft": d}
    d = update_draft(draft_id, d["subject"], d["body"], recheck=True, run_llm=True)
    return {"draft": d}
