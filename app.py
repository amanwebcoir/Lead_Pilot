import csv
import io
import json
import os
from pathlib import Path
from urllib.parse import urlencode

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# Validate encryption key early - before any credential operations
from backend.core.security import validate_encryption_on_startup
_encryption_valid, _encryption_error = validate_encryption_on_startup()
if not _encryption_valid:
    import sys
    import logging as _logging
    _logger = _logging.getLogger(__name__)
    _logger.critical(
        "Encryption Key Validation Failed:\n%s\n\n"
        "This is a critical error. The application cannot start without a valid encryption key.\n"
        "Please fix the LEADPILOT_ENCRYPTION_KEY in your .env file and restart.",
        _encryption_error
    )
    # Print to stderr for immediate visibility
    print(f"CRITICAL: {_encryption_error}", file=sys.stderr)
    sys.exit(1)

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError

from backend.core.db import (
    Campaign,
    IntelligenceReport,
    Lead,
    LeadQualityScore,
    PipelineJob,
    RejectedLead,
    ScrapeJob,
    Session,
    initialize_database,
)
from backend.admin.admin_safety import admin_access_error, maintenance_operation
from backend.core.runner import (
    AI_WORKERS,
    MAX_WORKERS,
    launch_pipeline_job,
    launch_scrape_jobs,
    mark_stale_jobs_failed,
    pause_pipeline_job,
    resume_pipeline_job,
    resume_queued_jobs,
    save_intelligence_report,
    stop_scrape_job,
    stop_pipeline_job,
)
from backend.services.services import (
    _normalize_url,
    audit_site,
    build_maps_query,
    enrich_site,
    generate_outreach_email,
    get_model,
)

(BASE_DIR / "data").mkdir(exist_ok=True)

app = FastAPI(title="LeadPilot In-house")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

NAV = [
    ("/", "Dashboard"),
    ("/sources", "Find Leads"),
    ("/intelligence", "Lead Intelligence"),
    ("/outreach", "Outreach Studio"),
    ("/inbox", "Unified Inbox"),
    ("/settings", "Settings"),
]
TITLES = {
    **dict(NAV),
    "/campaigns": "Campaigns",
    "/leads": "Lead Database",
    "/enrichment": "Lead Intelligence",
}
VALID_STATUSES = {"NEW", "ANALYZED", "QUALIFIED", "CONTACTED", "WON", "LOST"}
MODE_LABELS = {
    "enrich": "AI Enrichment",
    "intelligence": "AI Audit & Intelligence",
    "outreach": "AI Outreach Drafts",
    "full": "Full AI Pipeline (Enrich + Audit + Outreach)",
}

templates.env.filters["safe_url"] = _normalize_url


def redirect_with(path: str, error: str = "", msg: str = "", **params) -> RedirectResponse:
    query = {k: v for k, v in params.items() if v not in (None, "", 0)}
    if error:
        query["error"] = error
    if msg:
        query["msg"] = msg
    target = f"{path}?{urlencode(query)}" if query else path
    return RedirectResponse(target, status_code=303)


def page(request: Request, name: str, title: str = "", **kw):
    path = request.url.path
    resolved_title = title or TITLES.get(path, "Overview")
    company = (os.getenv("COMPANY_NAME") or "").strip() or "Your Company"
    return templates.TemplateResponse(
        request=request,
        name=name,
        context={
            "nav": NAV,
            "path": path,
            "title": resolved_title,
            "company": company,
            "max_workers": MAX_WORKERS,
            "ai_workers": AI_WORKERS,
            "mode_labels": MODE_LABELS,
            **kw,
        },
    )


def db():
    return Session()


def get_campaigns(s):
    return s.scalars(select(Campaign).order_by(Campaign.id.desc())).all()


def get_leads(s, cid: int | None = None):
    q = select(Lead).order_by(Lead.id.desc())
    if cid:
        q = q.where(Lead.campaign_id == cid)
    return s.scalars(q).all()


def get_recent_jobs(s, limit: int = 25):
    return s.scalars(
        select(ScrapeJob)
        .order_by(ScrapeJob.id.desc())
        .limit(limit)
    ).all()


def get_recent_pipelines(s, limit: int = 10):
    return s.scalars(
        select(PipelineJob)
        .order_by(PipelineJob.id.desc())
        .limit(limit)
    ).all()


def get_latest_job_by_campaign(s):
    jobs = s.scalars(select(ScrapeJob).order_by(ScrapeJob.id.desc())).all()
    latest: dict[int, ScrapeJob] = {}
    for j in jobs:
        if j.campaign_id not in latest:
            latest[j.campaign_id] = j
    return latest


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    from backend.ai.ai_models import AIHealthCheck, AICostLog, AIRequestLog
    from backend.email.email_models import EmailCampaign, EmailQueue, EmailSender

    with db() as s:
        cs = get_campaigns(s)
        ls = s.scalars(select(Lead).order_by(Lead.id.desc()).limit(8)).all()
        jobs = get_recent_jobs(s, limit=10)
        pipes = get_recent_pipelines(s, limit=5)
        active_scrapes = s.scalar(
            select(func.count(ScrapeJob.id)).where(ScrapeJob.status.in_(("queued", "running")))
        ) or 0
        active_pipes = s.scalar(
            select(func.count(PipelineJob.id)).where(PipelineJob.status.in_(("queued", "running")))
        ) or 0
        total_leads = s.scalar(select(func.count(Lead.id))) or 0
        lead_status_counts = dict(s.execute(select(Lead.status, func.count(Lead.id)).group_by(Lead.status)).all())
        queue_status_counts = dict(s.execute(select(EmailQueue.status, func.count(EmailQueue.id)).group_by(EmailQueue.status)).all())
        rejected_count = s.scalar(select(func.count(RejectedLead.id))) or 0
        duplicate_count = s.scalar(select(func.count(RejectedLead.id)).where(RejectedLead.rejection_category == "DUPLICATE")) or 0
        failed_jobs = (s.scalar(select(func.count(ScrapeJob.id)).where(ScrapeJob.status == "failed")) or 0) + (s.scalar(select(func.count(PipelineJob.id)).where(PipelineJob.status == "failed")) or 0)
        completed_jobs = (s.scalar(select(func.count(ScrapeJob.id)).where(ScrapeJob.status == "completed")) or 0) + (s.scalar(select(func.count(PipelineJob.id)).where(PipelineJob.status == "completed")) or 0)
        ai_health = s.scalars(select(AIHealthCheck).order_by(AIHealthCheck.provider_name)).all()
        ai_request_count = s.scalar(select(func.count(AIRequestLog.id))) or 0
        ai_cost = s.scalar(select(func.sum(AICostLog.estimated_cost_usd))) or 0
        senders = s.scalars(select(EmailSender).order_by(EmailSender.priority, EmailSender.id)).all()
        active_email_campaigns = s.scalar(select(func.count(EmailCampaign.id)).where(EmailCampaign.status.in_(("running", "active")))) or 0
        stats = {
            "campaigns": len(cs),
            "leads": total_leads,
            "analysed": sum(count for status, count in lead_status_counts.items() if status in ("ANALYZED", "QUALIFIED", "CONTACTED", "WON")),
            "drafts": s.scalar(select(func.count(Lead.id)).where(Lead.email_body != "")) or 0,
            "successful": sum(count for status, count in lead_status_counts.items() if status in ("QUALIFIED", "CONTACTED", "WON")),
            "pending": sum(count for status, count in lead_status_counts.items() if status in ("NEW", "PENDING")),
            "rejected": rejected_count,
            "duplicates": duplicate_count,
            "failed": lead_status_counts.get("FAILED", 0),
        }
        return page(
            request,
            "dashboard.html",
            stats=stats,
            recent=ls[:8],
            campaigns=cs,
            active_jobs=active_scrapes,
            active_pipelines=active_pipes,
            operational={
                "completed_jobs": completed_jobs,
                "failed_jobs": failed_jobs,
                "smtp_queue": queue_status_counts,
                "smtp_failures": queue_status_counts.get("failed", 0),
                "active_email_campaigns": active_email_campaigns,
                "senders": senders,
                "ai_health": ai_health,
                "ai_requests": ai_request_count,
                "ai_cost": float(ai_cost),
            },
        )


@app.get("/api/jobs", response_class=JSONResponse)
def api_jobs():
    with db() as s:
        jobs = get_recent_jobs(s, limit=25)
        payload = [
            {
                "id": j.id,
                "campaign_id": j.campaign_id,
                "campaign_name": j.campaign.name if j.campaign else f"Campaign #{j.campaign_id}",
                "query": j.query,
                "target_count": j.target_count,
                "status": j.status,
                "scraper_source": j.scraper_source,
                "found_count": j.found_count,
                "saved_count": j.saved_count,
                "skipped_count": j.skipped_count,
                "error": j.error,
                "created_at": j.created_at.strftime("%Y-%m-%d %H:%M:%S") if j.created_at else "",
                "finished_at": j.finished_at.strftime("%Y-%m-%d %H:%M:%S") if j.finished_at else "",
            }
            for j in jobs
        ]
        active = sum(1 for j in payload if j["status"] in ("queued", "running"))
        counts = dict(
            s.execute(select(Lead.campaign_id, func.count(Lead.id)).group_by(Lead.campaign_id)).all()
        )
        return {"jobs": payload, "active_count": active, "campaign_counts": counts, "max_workers": MAX_WORKERS}


@app.post("/api/jobs/{job_id}/stop", response_class=JSONResponse)
def api_stop_scrape_job(job_id: int):
    ok, message = stop_scrape_job(job_id)
    return JSONResponse({"ok": ok, "message": message}, status_code=200 if ok else 409)


@app.get("/api/operations", response_class=JSONResponse)
def api_operations():
    """Return bounded, database-backed operational metrics without secrets."""
    from backend.ai.ai_models import AIHealthCheck, AICostLog, AIRequestLog
    from backend.email.email_models import EmailCampaign, EmailQueue, EmailSender

    with db() as s:
        lead_statuses = dict(s.execute(select(Lead.status, func.count(Lead.id)).group_by(Lead.status)).all())
        queue_statuses = dict(s.execute(select(EmailQueue.status, func.count(EmailQueue.id)).group_by(EmailQueue.status)).all())
        scrape_statuses = dict(s.execute(select(ScrapeJob.status, func.count(ScrapeJob.id)).group_by(ScrapeJob.status)).all())
        pipeline_statuses = dict(s.execute(select(PipelineJob.status, func.count(PipelineJob.id)).group_by(PipelineJob.status)).all())
        health = s.scalars(select(AIHealthCheck).order_by(AIHealthCheck.provider_name)).all()
        senders = s.scalars(select(EmailSender).order_by(EmailSender.priority, EmailSender.id)).all()
        return {
            "leads": {
                "total": sum(lead_statuses.values()),
                "processed": sum(count for status, count in lead_statuses.items() if status in ("ANALYZED", "QUALIFIED", "CONTACTED", "WON")),
                "successful": sum(count for status, count in lead_statuses.items() if status in ("QUALIFIED", "CONTACTED", "WON")),
                "pending": sum(count for status, count in lead_statuses.items() if status in ("NEW", "PENDING")),
                "failed": lead_statuses.get("FAILED", 0),
                "rejected": s.scalar(select(func.count(RejectedLead.id))) or 0,
                "duplicates": s.scalar(select(func.count(RejectedLead.id)).where(RejectedLead.rejection_category == "DUPLICATE")) or 0,
            },
            "jobs": {
                "scrape": scrape_statuses,
                "pipeline": pipeline_statuses,
                "completed": scrape_statuses.get("completed", 0) + pipeline_statuses.get("completed", 0),
                "failed": scrape_statuses.get("failed", 0) + pipeline_statuses.get("failed", 0),
            },
            "smtp": {
                "queue": queue_statuses,
                "failures": queue_statuses.get("failed", 0),
                "active_campaigns": s.scalar(select(func.count(EmailCampaign.id)).where(EmailCampaign.status.in_(("running", "active")))) or 0,
                "senders": [{"email": sender.sender_email, "health": sender.health_status, "sent": sender.total_sent, "failed": sender.total_failed} for sender in senders],
            },
            "ai": {
                "health": [{"provider": item.provider_name, "status": item.health_status, "success_rate": item.success_rate, "checked_at": item.last_check_at.isoformat() if item.last_check_at else None} for item in health],
                "requests": s.scalar(select(func.count(AIRequestLog.id))) or 0,
                "estimated_cost_usd": float(s.scalar(select(func.sum(AICostLog.estimated_cost_usd))) or 0),
            },
        }


def _pipeline_remaining(p: PipelineJob) -> int:
    try:
        all_ids = json.loads(p.lead_ids_json or "[]")
        done_ids = set(json.loads(p.completed_ids_json or "[]"))
        return max(0, len([i for i in all_ids if i not in done_ids]))
    except Exception:
        return max(0, p.total_count - p.done_count)


@app.get("/api/pipeline", response_class=JSONResponse)
def api_pipeline():
    with db() as s:
        pipes = get_recent_pipelines(s, limit=15)
        payload = []
        for p in pipes:
            rem = _pipeline_remaining(p)
            payload.append({
                "id": p.id,
                "campaign_id": p.campaign_id,
                "campaign_name": p.campaign.name if p.campaign else "All campaigns",
                "mode": p.mode,
                "mode_label": MODE_LABELS.get(p.mode, p.mode),
                "status": p.status,
                "total_count": p.total_count,
                "done_count": p.done_count,
                "remaining_count": rem,
                "can_resume": p.status in ("paused", "stopped") and rem > 0,
                "success_count": p.success_count,
                "failed_count": p.failed_count,
                "current_lead": p.current_lead,
                "error": p.error,
                "created_at": p.created_at.strftime("%Y-%m-%d %H:%M:%S") if p.created_at else "",
                "finished_at": p.finished_at.strftime("%Y-%m-%d %H:%M:%S") if p.finished_at else "",
            })
        active = sum(1 for p in payload if p["status"] in ("queued", "running"))
        return {"jobs": payload, "active_count": active}


@app.post("/pipeline/{job_id}/{action}")
def control_pipeline(job_id: int, action: str, redirect_to: str = Form("/leads"), campaign_id: int = Form(0)):
    if redirect_to not in ("/", "/campaigns", "/leads", "/enrichment", "/intelligence", "/outreach"):
        redirect_to = "/leads"
    if action == "pause":
        ok, msg = pause_pipeline_job(job_id)
    elif action in ("resume", "start"):
        ok, msg = resume_pipeline_job(job_id)
    elif action == "stop":
        ok, msg = stop_pipeline_job(job_id)
    else:
        ok, msg = False, "Unknown pipeline action."
    if ok:
        return redirect_with(redirect_to, msg=msg, campaign_id=campaign_id)
    return redirect_with(redirect_to, error=msg, campaign_id=campaign_id)


@app.post("/pipeline/run")
async def run_pipeline(request: Request):
    form = await request.form()
    mode = str(form.get("mode") or "full").strip().lower()
    scope = str(form.get("scope") or "selected").strip().lower()
    redirect_to = str(form.get("redirect_to") or "/leads")
    if redirect_to not in ("/", "/campaigns", "/leads", "/enrichment", "/intelligence", "/outreach"):
        redirect_to = "/leads"

    try:
        campaign_id = int(form.get("campaign_id") or 0)
    except ValueError:
        campaign_id = 0

    if mode not in MODE_LABELS:
        return redirect_with(redirect_to, error="Invalid AI action.", campaign_id=campaign_id)

    if scope == "all":
        with db() as s:
            q = select(Lead.id)
            if campaign_id:
                q = q.where(Lead.campaign_id == campaign_id)
            lead_ids = list(s.scalars(q).all())
    else:
        lead_ids = []
        for raw in form.getlist("lead_ids"):
            try:
                lead_ids.append(int(raw))
            except ValueError:
                continue

    if not lead_ids:
        return redirect_with(
            redirect_to,
            error="Select at least one lead (or click Run All).",
            campaign_id=campaign_id,
        )

    jid, err = launch_pipeline_job(lead_ids, mode=mode, campaign_id=campaign_id or None)
    if err:
        return redirect_with(redirect_to, error=err, campaign_id=campaign_id)

    return redirect_with(
        redirect_to,
        msg=f"Started {MODE_LABELS[mode]} for {len(set(lead_ids))} leads (Job #{jid}). Progress updates live below.",
        campaign_id=campaign_id,
    )


@app.get("/campaigns", response_class=HTMLResponse)
def campaign_page(request: Request):
    with db() as s:
        rows = get_campaigns(s)
        counts = {
            c.id: s.scalar(select(func.count(Lead.id)).where(Lead.campaign_id == c.id)) or 0
            for c in rows
        }
        latest_jobs = get_latest_job_by_campaign(s)
        queries = {c.id: build_maps_query(c.name, c.category, c.location) for c in rows}
        active_count = sum(1 for j in latest_jobs.values() if j.status in ("queued", "running"))
        pipes = get_recent_pipelines(s, limit=5)
        active_pipelines = sum(p.status in ("queued", "running") for p in pipes)
        return page(
            request,
            "campaigns.html",
            campaigns=rows,
            counts=counts,
            latest_jobs=latest_jobs,
            queries=queries,
            active_count=active_count,
            pipelines=pipes,
            active_pipelines=active_pipelines,
        )


@app.post("/campaigns")
def create_campaign(
    name: str = Form(...),
    category: str = Form(""),
    location: str = Form(""),
    redirect_to: str = Form("/campaigns"),
):
    target = redirect_to if redirect_to in ("/campaigns", "/sources", "/outreach") else "/campaigns"
    name = name.strip()
    category = category.strip()
    location = location.strip()
    if not name:
        return redirect_with(target, error="Campaign name is required.")
    with db() as s:
        exists = s.scalar(select(Campaign).where(func.lower(Campaign.name) == name.lower()))
        if exists:
            return redirect_with(target, error=f'Campaign "{name}" already exists.')
        try:
            s.add(Campaign(name=name, category=category, location=location))
            s.commit()
        except IntegrityError:
            s.rollback()
            return redirect_with(target, error=f'Campaign "{name}" already exists.')
    return redirect_with(target, msg=f'Campaign "{name}" created.')


@app.post("/campaigns/{cid}/run")
def run_single_campaign(
    cid: int,
    target_count: int = Form(20),
    query: str = Form(""),
    source: str = Form("serper"),
):
    if source not in ("serper", "google_maps_browser"):
        return redirect_with("/campaigns", error="Unsupported scraper source. Choose Serper API or Google Maps Browser.")
    if source == "serper" and not (os.getenv("SERPER_API_KEY") or "").strip():
        return redirect_with("/campaigns", error="SERPER_API_KEY is missing; choose Google Maps Browser or configure Serper.")
    with db() as s:
        camp = s.get(Campaign, cid)
        if not camp:
            return redirect_with("/campaigns", error="Campaign not found.")
        q = query.strip() or build_maps_query(camp.name, camp.category, camp.location)
    launched, skipped = launch_scrape_jobs([(cid, q, target_count)], source=source)
    if launched:
        msg = f'Google Maps scrape started for "{camp.name}" (target {target_count} leads).'
        return redirect_with("/campaigns", msg=msg)
    return redirect_with("/campaigns", error="; ".join(skipped) or "Could not start campaign.")


@app.post("/campaigns/{cid}/delete")
def delete_campaign(cid: int, request: Request, confirm: bool = Form(False)):
    if denied := admin_access_error(request):
        return denied
    if not confirm:
        return redirect_with("/campaigns", error="Confirm campaign deletion first.")
    with db() as s:
        c = s.get(Campaign, cid)
        if not c:
            return redirect_with("/campaigns", error="Campaign not found.")
        name = c.name
        s.delete(c)
        s.commit()
    return redirect_with("/campaigns", msg=f'Campaign "{name}" deleted.')


@app.get("/sources", response_class=HTMLResponse)
def sources(request: Request):
    with db() as s:
        cs = get_campaigns(s)
        jobs = get_recent_jobs(s, limit=25)
        queries = {c.id: build_maps_query(c.name, c.category, c.location) for c in cs}
        counts = {
            c.id: s.scalar(select(func.count(Lead.id)).where(Lead.campaign_id == c.id)) or 0
            for c in cs
        }
        active_count = sum(1 for j in jobs if j.status in ("queued", "running"))
        return page(
            request,
            "sources.html",
            title="Google Maps Scraper",
            campaigns=cs,
            jobs=jobs,
            queries=queries,
            counts=counts,
            active_count=active_count,
            serper_ok=bool((os.getenv("SERPER_API_KEY") or "").strip()),
        )


@app.post("/sources/scrape")
async def scrape_multiple(request: Request):
    form = await request.form()
    source = str(form.get("source") or "serper").strip()
    if source not in ("serper", "google_maps_browser"):
        return redirect_with("/sources", error="Unsupported scraper source. Choose Serper API or Google Maps Browser.")
    raw_ids = form.getlist("campaign_ids")
    redirect_to = str(form.get("redirect_to") or "/sources")
    if redirect_to not in ("/sources", "/campaigns"):
        redirect_to = "/sources"

    try:
        target_count = int(form.get("target_count") or 20)
        if target_count < 1:
            return redirect_with(redirect_to, error="Lead target must be a positive integer.")
    except ValueError:
        return redirect_with(redirect_to, error="Lead target must be a positive integer.")

    campaign_ids: list[int] = []
    for raw in raw_ids:
        try:
            cid = int(raw)
            if cid not in campaign_ids:
                campaign_ids.append(cid)
        except ValueError:
            continue

    if not campaign_ids:
        return redirect_with(redirect_to, error="Select at least one campaign to scrape from Google Maps.")

    if source == "serper" and not (os.getenv("SERPER_API_KEY") or "").strip():
        return redirect_with(redirect_to, error="SERPER_API_KEY missing in .env. Add it and restart the server.")

    specs: list[tuple[int, str, int]] = []
    with db() as s:
        for cid in campaign_ids:
            camp = s.get(Campaign, cid)
            if not camp:
                continue
            custom_q = str(form.get(f"query_{cid}") or "").strip()
            q = custom_q or build_maps_query(camp.name, camp.category, camp.location)
            specs.append((cid, q, target_count))

    if not specs:
        return redirect_with(redirect_to, error="No valid campaigns found.")

    launched, skipped = launch_scrape_jobs(specs, source=source)
    parts = []
    if launched:
        parts.append(
            f"Started {len(launched)} Google Maps campaign scrape{'s' if len(launched) != 1 else ''} "
            f"(up to {MAX_WORKERS} run in parallel)."
        )
    if skipped:
        parts.append("Skipped: " + " | ".join(skipped))

    if launched:
        return redirect_with(redirect_to, msg=" ".join(parts))
    return redirect_with(redirect_to, error=" ".join(parts) or "No jobs started.")


def _get_quality_category(score: int) -> str:
    """Categorize quality score (0-100)."""
    if score >= 80:
        return "High Quality"
    elif score >= 60:
        return "Good"
    elif score >= 40:
        return "Average"
    else:
        return "Low Quality"


@app.get("/leads", response_class=HTMLResponse)
def lead_page(request: Request, q: str = "", campaign_id: int = 0, page_num: int = 1, page_size: int = 50):
    q = q.strip()
    page_num = max(1, page_num)
    page_size = max(1, min(page_size, 100))
    with db() as s:
        query = select(Lead).order_by(Lead.id.desc())
        if campaign_id:
            query = query.where(Lead.campaign_id == campaign_id)
        if q:
            like = f"%{q}%"
            query = query.where(
                or_(
                    Lead.business_name.ilike(like),
                    Lead.email.ilike(like),
                    Lead.phone.ilike(like),
                    Lead.website.ilike(like),
                    Lead.address.ilike(like),
                )
            )
        total_leads = s.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
        leads = s.scalars(query.limit(page_size).offset((page_num - 1) * page_size)).all()
        
        # Join quality scores to leads
        quality_scores = {}
        if leads:
            scores = s.scalars(
                select(LeadQualityScore).where(LeadQualityScore.lead_id.in_([lead.id for lead in leads]))
            ).all()
            score_by_lead = {score.lead_id: score for score in scores}
            for lead in leads:
                qs = score_by_lead.get(lead.id)
                if qs:
                    quality_scores[lead.id] = {
                        "overall_score": qs.overall_score,
                        "category": _get_quality_category(qs.overall_score),
                        "contact_validity": qs.contact_validity_score,
                        "business_relevance": qs.business_relevance_score,
                        "website_info": qs.website_info_score,
                        "service_opportunity": qs.service_opportunity_score,
                        "data_completeness": qs.data_completeness_score,
                        "notes": qs.scoring_notes,
                    }
                else:
                    quality_scores[lead.id] = None
        
        pipes = get_recent_pipelines(s, limit=5)
        active_pipelines = sum(p.status in ("queued", "running") for p in pipes)
        return page(
            request,
            "leads.html",
            leads=leads,
            quality_scores=quality_scores,
            campaigns=get_campaigns(s),
            q=q,
            campaign_id=campaign_id,
            pipelines=pipes,
            active_pipelines=active_pipelines,
            total_leads=total_leads,
            page_num=page_num,
            page_size=page_size,
            total_pages=max(1, (total_leads + page_size - 1) // page_size),
        )


@app.get("/leads/{lid}", response_class=HTMLResponse)
def lead_detail(request: Request, lid: int):
    """Display lead detail view with quality score breakdown."""
    with db() as s:
        lead = s.get(Lead, lid)
        if not lead:
            return redirect_with("/leads", error="Lead not found.")
        
        # Force load relationships before closing session
        campaign_name = lead.campaign.name if lead.campaign else "Unknown"
        
        # Get quality score
        qs = s.scalar(select(LeadQualityScore).where(LeadQualityScore.lead_id == lid))
        quality_score = None
        if qs:
            quality_score = {
                "overall_score": qs.overall_score,
                "category": _get_quality_category(qs.overall_score),
                "contact_validity": qs.contact_validity_score,
                "business_relevance": qs.business_relevance_score,
                "website_info": qs.website_info_score,
                "service_opportunity": qs.service_opportunity_score,
                "data_completeness": qs.data_completeness_score,
                "notes": qs.scoring_notes,
            }
        
        # Get intelligence report if available
        report = s.scalar(select(IntelligenceReport).where(IntelligenceReport.lead_id == lid))
        
        # Get rejection reason if applicable
        rejection = s.scalar(select(RejectedLead).where(RejectedLead.duplicate_of_lead_id == lid))
        
        campaigns = get_campaigns(s)
        
        # Create a dict copy to avoid detached instance errors
        lead_dict = {
            "id": lead.id,
            "business_name": lead.business_name,
            "category": lead.category,
            "email": lead.email,
            "phone": lead.phone,
            "website": lead.website,
            "address": lead.address,
            "rating": lead.rating,
            "reviews": lead.reviews,
            "status": lead.status,
            "score": lead.score,
            "pain_points": lead.pain_points,
            "recommendations": lead.recommendations,
            "subject": lead.subject,
            "email_body": lead.email_body,
            "campaign_name": campaign_name,
        }
        
    return page(
        request,
        "lead_detail.html",
        title=lead.business_name,
        lead=lead_dict,
        quality_score=quality_score,
        report=report,
        rejection=rejection,
        campaigns=campaigns,
    )


@app.post("/leads/{lid}/update")
def update_lead(lid: int, status: str = Form(...), q: str = Form(""), campaign_id: int = Form(0)):
    status = status.strip().upper()
    if status not in VALID_STATUSES:
        return redirect_with("/leads", error="Invalid status value.", q=q, campaign_id=campaign_id)
    with db() as s:
        x = s.get(Lead, lid)
        if x:
            x.status = status
            s.commit()
    return redirect_with("/leads", q=q, campaign_id=campaign_id)


@app.post("/leads/{lid}/delete")
def delete_lead(lid: int, request: Request, confirm: bool = Form(False), q: str = Form(""), campaign_id: int = Form(0)):
    if denied := admin_access_error(request):
        return denied
    if not confirm:
        return redirect_with("/leads", error="Confirm lead deletion first.", q=q, campaign_id=campaign_id)
    with db() as s:
        x = s.get(Lead, lid)
        if x:
            s.delete(x)
            s.commit()
    return redirect_with("/leads", msg="Lead deleted.", q=q, campaign_id=campaign_id)


@app.get("/leads/export")
def export_leads(campaign_id: int = 0):
    with db() as s:
        rows = get_leads(s, campaign_id or None)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([
            "business_name", "category", "email", "phone", "website",
            "address", "rating", "reviews", "place_id", "source",
            "status", "score", "subject", "body",
        ])
        for x in rows:
            w.writerow([
                x.business_name, x.category, x.email, x.phone, x.website,
                x.address, x.rating or "", x.reviews or "", x.place_id, x.source,
                x.status, x.score, x.subject, x.email_body,
            ])
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="leadpilot_leads.csv"'},
    )


@app.get("/enrichment", response_class=HTMLResponse)
def enrichment(request: Request, campaign_id: int = 0):
    with db() as s:
        pipes = get_recent_pipelines(s, limit=5)
        active_pipelines = sum(p.status in ("queued", "running") for p in pipes)
        return page(
            request,
            "enrichment.html",
            leads=get_leads(s, campaign_id or None),
            campaigns=get_campaigns(s),
            campaign_id=campaign_id,
            pipelines=pipes,
            active_pipelines=active_pipelines,
        )


@app.post("/enrichment/run")
def run_enrichment(lead_id: int = Form(...), campaign_id: int = Form(0)):
    with db() as s:
        x = s.get(Lead, lead_id)
        if not x:
            return redirect_with("/enrichment", error="Lead not found.", campaign_id=campaign_id)
        if not x.website:
            return redirect_with("/enrichment", error=f'"{x.business_name}" has no website URL.', campaign_id=campaign_id)
        data = enrich_site(x.website, business_name=x.business_name)
        if data.get("error"):
            return redirect_with("/enrichment", error=f'Enrichment failed for "{x.business_name}": {data["error"]}', campaign_id=campaign_id)
        found = []
        if not x.email and data["email"]:
            x.email = data["email"]
            found.append("email")
        if not x.phone and data["phone"]:
            x.phone = data["phone"]
            found.append("phone")
        s.commit()
        name = x.business_name
    if found:
        return redirect_with("/enrichment", msg=f'Enriched "{name}" ({", ".join(found)} added).', campaign_id=campaign_id)
    if data["email"] or data["phone"]:
        return redirect_with("/enrichment", msg=f'No new fields added for "{name}" (existing contacts preserved).', campaign_id=campaign_id)
    return redirect_with("/enrichment", msg=f'No public email or phone found on "{name}".', campaign_id=campaign_id)


def _backfill_reports(s) -> None:
    """Ensure any previously analyzed leads with saved pain_points also appear in intelligence_reports."""
    existing_ids = set(s.scalars(select(IntelligenceReport.lead_id)).all())
    legacy_leads = s.scalars(
        select(Lead).where(Lead.pain_points != "", Lead.pain_points.is_not(None))
    ).all()
    added = False
    for lead in legacy_leads:
        if lead.id in existing_ids:
            continue
        raw = lead.pain_points or ""
        parts = raw.split("AI INSIGHTS", 1)
        pain_part = parts[0].strip()
        insights_part = parts[1].strip() if len(parts) > 1 else ""
        s.add(
            IntelligenceReport(
                lead_id=lead.id,
                score=lead.score or 0,
                checks_json="{}",
                pain_points=pain_part,
                insights=insights_part,
                recommendations=lead.recommendations or "",
                outreach_suggestions="",
                raw_report=raw,
                model_used="",
            )
        )
        added = True
    if added:
        s.commit()


@app.get("/intelligence", response_class=HTMLResponse)
def intelligence(request: Request, campaign_id: int = 0, report: int = 0):
    with db() as s:
        _backfill_reports(s)
        pipes = get_recent_pipelines(s, limit=5)
        active_pipelines = sum(p.status in ("queued", "running") for p in pipes)
        leads = get_leads(s, campaign_id or None)

        rep_q = (
            select(IntelligenceReport)
            .join(Lead, IntelligenceReport.lead_id == Lead.id)
            .order_by(IntelligenceReport.score.desc(), IntelligenceReport.updated_at.desc())
        )
        if campaign_id:
            rep_q = rep_q.where(Lead.campaign_id == campaign_id)
        reports = s.scalars(rep_q).all()

        selected_report = None
        selected_checks = {}
        if report:
            selected_report = next((r for r in reports if r.lead_id == report), None)
            if not selected_report:
                selected_report = s.scalar(
                    select(IntelligenceReport)
                    .where(IntelligenceReport.lead_id == report)
                )
        elif reports:
            selected_report = reports[0]

        if selected_report:
            try:
                selected_checks = json.loads(selected_report.checks_json or "{}")
            except Exception:
                selected_checks = {}

        return page(
            request,
            "intelligence.html",
            leads=leads,
            reports=reports,
            selected_report=selected_report,
            selected_checks=selected_checks,
            campaigns=get_campaigns(s),
            campaign_id=campaign_id,
            pipelines=pipes,
            active_pipelines=active_pipelines,
        )


def _run_and_store_intelligence(lead_id: int) -> dict:
    with db() as s:
        x = s.get(Lead, lead_id)
        if not x:
            return {"ok": False, "status_code": 404, "error": "Lead not found."}
        website = x.website
        business_name = x.business_name
        category = x.category

    audit = audit_site(website, business_name=business_name, category=category)
    with db() as s:
        x = s.get(Lead, lead_id)
        if not x:
            return {"ok": False, "status_code": 404, "error": "Lead not found."}
        x.pain_points = audit["report"]
        if not audit["ok"]:
            s.commit()
            return {
                "ok": False,
                "status_code": 502,
                "error": audit["report"],
                "name": x.business_name,
            }

        if audit.get("recommendations"):
            x.recommendations = audit["recommendations"]

        contact_bonus = (10 if x.email else 0) + (5 if x.phone else 0)
        x.score = min(100, audit["score_base"] + contact_bonus)
        if x.status == "NEW":
            x.status = "ANALYZED"
        save_intelligence_report(s, x.id, audit, x.score)
        s.commit()
        return {
            "ok": True,
            "lead_id": x.id,
            "name": x.business_name,
            "score": x.score,
            "ai_ok": bool(audit.get("ai_ok")),
            "ai_error": audit.get("ai_error") or "",
            "model_used": audit.get("model_used") or "",
        }


@app.post("/intelligence/run")
def run_intelligence(lead_id: int = Form(...), campaign_id: int = Form(0)):
    result = _run_and_store_intelligence(lead_id)
    if not result["ok"]:
        return redirect_with(
            "/intelligence",
            error=f'Audit failed for "{result.get("name", "lead")}": {result["error"]}',
            campaign_id=campaign_id,
        )
    if result["ai_error"]:
        message = f'Website audit saved for "{result["name"]}", but AI note: {result["ai_error"]}'
    else:
        message = f'Full AI report saved for "{result["name"]}".'
    return redirect_with(
        "/intelligence",
        msg=message,
        campaign_id=campaign_id,
        report=result["lead_id"],
    )

@app.post("/api/intelligence/lead/{lead_id}/run", response_class=JSONResponse)
def api_run_intelligence(lead_id: int):
    result = _run_and_store_intelligence(lead_id)
    status_code = result.pop("status_code", 200 if result["ok"] else 502)
    return JSONResponse(result, status_code=status_code)


@app.get("/outreach", response_class=HTMLResponse)
def outreach(request: Request, campaign_id: int = 0):
    with db() as s:
        pipes = get_recent_pipelines(s, limit=5)
        active_pipelines = sum(p.status in ("queued", "running") for p in pipes)
        return page(
            request,
            "outreach.html",
            leads=get_leads(s, campaign_id or None),
            campaigns=get_campaigns(s),
            campaign_id=campaign_id,
            pipelines=pipes,
            active_pipelines=active_pipelines,
        )


@app.post("/outreach/generate")
def generate_outreach(lead_id: int = Form(...), campaign_id: int = Form(0)):
    with db() as s:
        x = s.get(Lead, lead_id)
        if not x:
            return redirect_with("/outreach", error="Lead not found.", campaign_id=campaign_id)
        ok, subj_or_err, body = generate_outreach_email(
            business_name=x.business_name,
            category=x.category,
            website=x.website,
            pain_points=x.pain_points,
            recommendations=x.recommendations,
        )
        if not ok:
            return redirect_with("/outreach", error=subj_or_err, campaign_id=campaign_id)
        x.subject = subj_or_err
        x.email_body = body
        name = x.business_name
        s.commit()
    return redirect_with("/outreach", msg=f'Draft generated for "{name}".', campaign_id=campaign_id)


@app.get("/outreach/export")
def export_outreach(campaign_id: int = 0):
    with db() as s:
        rows = [x for x in get_leads(s, campaign_id or None) if x.email_body]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["receiverid", "subject", "body"])
        for x in rows:
            w.writerow([x.email, x.subject, x.email_body])
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="leadpilot_outreach.csv"'},
    )


# ---- SIMPLIFIED OUTREACH: Campaign → AI Generate → Send ----

@app.get("/api/outreach/campaigns", response_class=JSONResponse)
def api_outreach_campaigns():
    """List campaigns for outreach."""
    from backend.email.email_outreach import get_campaign_leads_with_intelligence, get_campaign_email_stats
    
    with db() as s:
        campaigns = s.scalars(select(Campaign).order_by(Campaign.id.desc())).all()
        
        result = []
        for c in campaigns:
            leads = get_campaign_leads_with_intelligence(c.id)
            stats = get_campaign_email_stats(c.id)
            
            result.append({
                "id": c.id,
                "name": c.name,
                "location": c.location,
                "total_leads": len(leads),
                "leads_with_email": sum(1 for l in leads if l["has_email"]),
                "leads_with_intel": sum(1 for l in leads if l["has_intelligence"]),
                "email_sent": stats["sent"],
                "email_failed": stats["failed"],
                "email_pending": stats["pending"],
                "email_queued": stats["queued"],
                "email_skipped": stats["skipped"],
                "leads_without_email": stats["without_email"],
            })
        
        return {"campaigns": result}


@app.get("/api/outreach/campaign/{campaign_id}/leads", response_class=JSONResponse)
def api_outreach_leads(campaign_id: int):
    """Get leads ready for outreach with intelligence."""
    from backend.email.email_outreach import get_campaign_leads_with_intelligence
    
    leads = get_campaign_leads_with_intelligence(campaign_id)
    return {
        "leads": leads,
        "total": len(leads),
        "ready": sum(1 for l in leads if l["has_email"] and l["has_intelligence"]),
    }


@app.post("/api/outreach/campaign/{campaign_id}/generate", response_class=JSONResponse)
def api_outreach_generate(campaign_id: int):
    """Auto-generate emails for all leads in campaign."""
    from backend.email.email_outreach import (
        auto_generate_email_for_lead,
        create_email_campaign_from_leads,
        get_campaign_leads_with_intelligence,
        get_queued_lead_ids,
    )
    
    leads = get_campaign_leads_with_intelligence(campaign_id)
    queued_lead_ids = get_queued_lead_ids(campaign_id)
    generated_emails = []
    errors = []
    
    for lead in leads:
        if (
            not lead["has_email"]
            or not lead["has_intelligence"]
            or lead["id"] in queued_lead_ids
        ):
            continue
        
        success, subject, body = auto_generate_email_for_lead(lead)
        if success:
            generated_emails.append({
                "lead_id": lead["id"],
                "subject": subject,
                "body": body,
            })
        else:
            errors.append(f"{lead['name']}: {body}")
    
    if generated_emails:
        with db() as s:
            campaign = s.get(Campaign, campaign_id)
            if not campaign:
                return JSONResponse({"success": False, "error": "Campaign not found"}, status_code=404)
            campaign_name = campaign.name

        ok, generated, err = create_email_campaign_from_leads(
            campaign_name,
            campaign_id,
            generated_emails,
        )
        if not ok:
            return JSONResponse({"success": False, "error": err}, status_code=400)
    else:
        generated = 0
    
    return {
        "success": True,
        "generated": generated,
        "errors": errors,
    }


@app.post("/api/outreach/campaign/{campaign_id}/send", response_class=JSONResponse)
def api_outreach_send(campaign_id: int):
    """Send all queued emails for campaign."""
    from backend.email.email_outreach import send_queued_campaign_emails
    
    stats = send_queued_campaign_emails(campaign_id)
    return JSONResponse(stats, status_code=200 if stats["success"] else 409)


@app.get("/api/outreach/campaign/{campaign_id}/stats", response_class=JSONResponse)
def api_outreach_stats(campaign_id: int):
    """Get email stats for campaign."""
    from backend.email.email_outreach import get_campaign_email_stats
    
    stats = get_campaign_email_stats(campaign_id)
    return stats


@app.get("/api/outreach/campaign/{campaign_id}/logs", response_class=JSONResponse)
def api_outreach_logs(campaign_id: int, limit: int = 50):
    """Get email delivery logs for campaign."""
    from backend.email.email_outreach import get_outreach_email_campaign_id
    from backend.email.email_models import EmailLog
    
    email_campaign_id = get_outreach_email_campaign_id(campaign_id)
    if not email_campaign_id:
        return {"logs": []}

    with db() as s:
        logs = (
            s.query(EmailLog)
            .filter_by(campaign_id=email_campaign_id)
            .order_by(EmailLog.created_at.desc())
            .limit(limit)
            .all()
        )
        
        return {
            "logs": [
                {
                    "id": log.id,
                    "queue_id": log.queue_id,
                    "recipient": log.recipient,
                    "subject": log.subject[:50] if log.subject else "—",
                    "status": log.status,
                    "sent_at": log.created_at.isoformat() if log.created_at else None,
                    "error": log.error_message,
                }
                for log in logs
            ]
        }


@app.get("/api/outreach/campaign/{campaign_id}/queue-items", response_class=JSONResponse)
def api_outreach_queue_items(campaign_id: int, limit: int = 50):
    from backend.email.email_models import EmailQueue
    from backend.email.email_outreach import get_outreach_email_campaign_id

    email_campaign_id = get_outreach_email_campaign_id(campaign_id)
    if not email_campaign_id:
        return {"items": []}
    with db() as s:
        items = (
            s.query(EmailQueue)
            .filter(
                EmailQueue.campaign_id == email_campaign_id,
                EmailQueue.status.in_(["failed", "outcome_unknown"]),
            )
            .order_by(EmailQueue.id.desc())
            .limit(min(max(limit, 1), 100))
            .all()
        )
        return {
            "items": [
                {
                    "id": item.id,
                    "recipient": item.recipient_email,
                    "status": item.status,
                    "attempt_count": item.attempt_count,
                }
                for item in items
            ]
        }


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request):
    from backend.ai.ai_provider import (
        get_ai_stats,
        get_environment_provider_summary,
        get_provider_health_summary,
        get_recent_ai_logs,
    )
    from backend.core.security import _encryption_validated, _validation_error
    from backend.email.email_sender import get_smtp_quota_pauses

    db_ok = False
    db_error = ""
    try:
        with db() as s:
            s.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_error = "Database connection failed. Check DATABASE_URL locally."

    try:
        ai_providers = get_provider_health_summary()
        ai_stats = get_ai_stats(limit_hours=24)
        env_ai_providers = get_environment_provider_summary()
        recent_ai_logs = get_recent_ai_logs(limit=50)
    except Exception:
        ai_providers = []
        ai_stats = {}
        env_ai_providers = []
        recent_ai_logs = []

    encryption_ok = _encryption_validated and not _validation_error
    encryption_error = "Encryption key is missing or invalid." if _validation_error else ""

    return page(
        request,
        "settings.html",
        db_url_display="Connection string hidden.",
        db_ok=db_ok,
        db_error=db_error,
        encryption_ok=encryption_ok,
        encryption_error=encryption_error,
        groq=any(p["provider_name"] == "groq" for p in env_ai_providers),
        serper=bool((os.getenv("SERPER_API_KEY") or "").strip()),
        model=get_model(),
        ai_providers=ai_providers,
        env_ai_providers=env_ai_providers,
        ai_stats=ai_stats,
        recent_ai_logs=recent_ai_logs,
        smtp_quota_pauses=get_smtp_quota_pauses(),
    )


# ---------------------------------------------------------------------------
# Encryption & Security Routes
# ---------------------------------------------------------------------------

@app.get("/api/security/encryption/status", response_class=JSONResponse)
def api_encryption_status():
    """Check encryption key status."""
    from backend.core.security import _encryption_validated, _validation_error
    return {
        "valid": _encryption_validated and not _validation_error,
        "error": "Encryption key is missing or invalid." if _validation_error else None,
    }


@app.post("/api/security/encryption/generate-key", response_class=JSONResponse)
def api_generate_encryption_key():
    return JSONResponse(
        {"error": "Encryption key generation is disabled in the web API. Manage it locally."},
        status_code=410,
    )


# ---------------------------------------------------------------------------
# AI Provider Management API routes
# ---------------------------------------------------------------------------

@app.get("/api/ai/providers", response_class=JSONResponse)
def api_ai_providers():
    from backend.ai.ai_provider import get_provider_health_summary
    return {"providers": get_provider_health_summary()}


@app.get("/api/ai/chain", response_class=JSONResponse)
def api_ai_chain(task_type: str = "general"):
    from backend.ai.ai_provider import get_fallback_chain_preview
    return {"chain": get_fallback_chain_preview(task_type)}


@app.get("/api/ai/stats", response_class=JSONResponse)
def api_ai_stats(hours: int = 24):
    from backend.ai.ai_provider import get_ai_stats
    return get_ai_stats(limit_hours=min(hours, 168))


@app.post("/api/ai/providers/{provider_id}/toggle", response_class=JSONResponse)
def toggle_provider(provider_id: int, enabled: bool = Form(...)):
    from backend.ai.ai_models import AIProvider
    with db() as s:
        p = s.get(AIProvider, provider_id)
        if not p:
            return JSONResponse({"error": "Provider not found."}, status_code=404)
        p.enabled = enabled
        s.commit()
    return {"ok": True, "enabled": enabled}


@app.post("/api/ai/providers/{provider_id}/priority", response_class=JSONResponse)
def set_provider_priority(provider_id: int, priority: int = Form(...)):
    from backend.ai.ai_models import AIProvider
    with db() as s:
        p = s.get(AIProvider, provider_id)
        if not p:
            return JSONResponse({"error": "Provider not found."}, status_code=404)
        p.priority = max(1, min(priority, 9999))
        s.commit()
    return {"ok": True}


@app.post("/api/ai/keys", response_class=JSONResponse)
async def add_ai_key(request: Request):
    import json as _json
    from backend.ai.ai_models import AIProviderKey
    from backend.core.security import encrypt_key

    form = await request.form()
    provider_id_raw = form.get("provider_id")
    friendly_name = str(form.get("friendly_name") or "").strip()
    raw_key = str(form.get("api_key") or "").strip()
    priority_raw = form.get("priority")

    try:
        provider_id = int(provider_id_raw or 0)
    except (TypeError, ValueError):
        provider_id = 0
    try:
        priority = int(priority_raw or 100)
    except (TypeError, ValueError):
        priority = 100

    if not provider_id or not raw_key:
        return JSONResponse({"error": "provider_id and api_key are required."}, status_code=400)

    encrypted = encrypt_key(raw_key)
    with db() as s:
        s.add(
            AIProviderKey(
                provider_id=provider_id,
                friendly_name=friendly_name or f"Key {provider_id}",
                encrypted_api_key=encrypted,
                priority=priority,
                enabled=True,
                health_status="unknown",
            )
        )
        s.commit()
    return {"ok": True}


@app.put("/api/ai/keys/{key_id}", response_class=JSONResponse)
async def update_ai_key(key_id: int, request: Request):
    from backend.ai.ai_models import AIProviderKey
    from backend.core.security import encrypt_key

    form = await request.form()
    with db() as s:
        key = s.get(AIProviderKey, key_id)
        if not key:
            return JSONResponse({"error": "Key not found."}, status_code=404)
        if form.get("friendly_name") is not None:
            key.friendly_name = str(form.get("friendly_name")).strip()
        new_raw = str(form.get("api_key") or "").strip()
        if new_raw:
            key.encrypted_api_key = encrypt_key(new_raw)
        if form.get("priority") is not None:
            try:
                key.priority = int(form.get("priority"))
            except (TypeError, ValueError):
                pass
        s.commit()
    return {"ok": True}


@app.delete("/api/ai/keys/{key_id}", response_class=JSONResponse)
def delete_ai_key(key_id: int):
    from backend.ai.ai_models import AIProviderKey
    with db() as s:
        key = s.get(AIProviderKey, key_id)
        if not key:
            return JSONResponse({"error": "Key not found."}, status_code=404)
        s.delete(key)
        s.commit()
    return {"ok": True}


@app.post("/api/ai/keys/{key_id}/toggle", response_class=JSONResponse)
def toggle_ai_key(key_id: int, enabled: bool = Form(...)):
    from backend.ai.ai_models import AIProviderKey
    with db() as s:
        key = s.get(AIProviderKey, key_id)
        if not key:
            return JSONResponse({"error": "Key not found."}, status_code=404)
        key.enabled = enabled
        s.commit()
    return {"ok": True, "enabled": enabled}


@app.post("/api/ai/keys/{key_id}/test", response_class=JSONResponse)
def test_ai_key(key_id: int):
    from backend.ai.ai_provider import test_key
    return test_key(key_id)


@app.post("/api/ai/keys/{key_id}/priority", response_class=JSONResponse)
def set_key_priority(key_id: int, priority: int = Form(...)):
    from backend.ai.ai_models import AIProviderKey
    with db() as s:
        key = s.get(AIProviderKey, key_id)
        if not key:
            return JSONResponse({"error": "Key not found."}, status_code=404)
        key.priority = max(1, min(priority, 9999))
        s.commit()
    return {"ok": True}


@app.post("/api/ai/models", response_class=JSONResponse)
async def add_ai_model(request: Request):
    import json as _json
    from backend.ai.ai_models import AIModel

    form = await request.form()
    try:
        provider_id = int(form.get("provider_id") or 0)
    except (TypeError, ValueError):
        provider_id = 0
    model_id_str = str(form.get("model_id") or "").strip()
    display_name = str(form.get("display_name") or "").strip()
    try:
        priority = int(form.get("priority") or 100)
    except (TypeError, ValueError):
        priority = 100
    try:
        max_tokens = int(form.get("max_tokens") or 4096)
    except (TypeError, ValueError):
        max_tokens = 4096
    caps_raw = str(form.get("capabilities") or '["chat"]')

    if not provider_id or not model_id_str:
        return JSONResponse({"error": "provider_id and model_id are required."}, status_code=400)

    try:
        caps = _json.loads(caps_raw)
        if not isinstance(caps, list):
            caps = ["chat"]
    except Exception:
        caps = ["chat"]

    with db() as s:
        s.add(
            AIModel(
                provider_id=provider_id,
                model_id=model_id_str,
                display_name=display_name or model_id_str,
                priority=priority,
                max_tokens=max_tokens,
                capabilities=_json.dumps(caps),
                enabled=True,
                health_status="unknown",
            )
        )
        try:
            s.commit()
        except Exception as e:
            s.rollback()
            return JSONResponse({"error": f"Model may already exist: {e}"}, status_code=409)
    return {"ok": True}


@app.put("/api/ai/models/{model_id_int}", response_class=JSONResponse)
async def update_ai_model(model_id_int: int, request: Request):
    import json as _json
    from backend.ai.ai_models import AIModel

    form = await request.form()
    with db() as s:
        model = s.get(AIModel, model_id_int)
        if not model:
            return JSONResponse({"error": "Model not found."}, status_code=404)
        if form.get("display_name") is not None:
            model.display_name = str(form.get("display_name")).strip()
        if form.get("model_id") is not None:
            model.model_id = str(form.get("model_id")).strip()
        if form.get("priority") is not None:
            try:
                model.priority = int(form.get("priority"))
            except (TypeError, ValueError):
                pass
        if form.get("max_tokens") is not None:
            try:
                model.max_tokens = int(form.get("max_tokens"))
            except (TypeError, ValueError):
                pass
        if form.get("capabilities") is not None:
            try:
                caps = _json.loads(str(form.get("capabilities")))
                model.capabilities = _json.dumps(caps if isinstance(caps, list) else ["chat"])
            except Exception:
                pass
        s.commit()
    return {"ok": True}


@app.delete("/api/ai/models/{model_id_int}", response_class=JSONResponse)
def delete_ai_model(model_id_int: int):
    from backend.ai.ai_models import AIModel
    with db() as s:
        model = s.get(AIModel, model_id_int)
        if not model:
            return JSONResponse({"error": "Model not found."}, status_code=404)
        s.delete(model)
        s.commit()
    return {"ok": True}


@app.post("/api/ai/models/{model_id_int}/toggle", response_class=JSONResponse)
def toggle_ai_model(model_id_int: int, enabled: bool = Form(...)):
    from backend.ai.ai_models import AIModel
    with db() as s:
        model = s.get(AIModel, model_id_int)
        if not model:
            return JSONResponse({"error": "Model not found."}, status_code=404)
        model.enabled = enabled
        s.commit()
    return {"ok": True, "enabled": enabled}


@app.post("/api/ai/models/{model_id_int}/priority", response_class=JSONResponse)
def set_model_priority(model_id_int: int, priority: int = Form(...)):
    from backend.ai.ai_models import AIModel
    with db() as s:
        model = s.get(AIModel, model_id_int)
        if not model:
            return JSONResponse({"error": "Model not found."}, status_code=404)
        model.priority = max(1, min(priority, 9999))
        s.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# SMTP Email Infrastructure Routes
# ---------------------------------------------------------------------------

@app.get("/api/email/senders", response_class=JSONResponse)
def api_email_senders(limit: int = 100, offset: int = 0):
    from backend.email.email_manager import get_all_senders_safe
    senders, total = get_all_senders_safe(limit, offset)
    return {"senders": senders, "total": total}


@app.get("/api/email/senders/{sender_id}", response_class=JSONResponse)
def api_email_sender(sender_id: int):
    from backend.email.email_manager import get_sender_safe
    sender = get_sender_safe(sender_id)
    if not sender:
        return JSONResponse({"error": "Sender not found"}, status_code=404)
    return sender


@app.post("/api/email/senders", response_class=JSONResponse)
async def create_smtp_sender(request: Request):
    from backend.email.email_manager import create_sender
    from backend.email.email_service import test_smtp_connection
    
    form = await request.form()
    smtp_host = str(form.get("smtp_host") or "").strip()
    smtp_port = int(form.get("smtp_port") or 587)
    encryption_type = str(form.get("encryption_type") or "starttls").lower().strip()
    username = str(form.get("username") or "").strip()
    password = str(form.get("password") or "").strip()
    sender_name = str(form.get("sender_name") or "").strip()
    sender_email = str(form.get("sender_email") or "").strip()
    hourly_limit = int(form.get("hourly_limit") or 100)
    daily_limit = int(form.get("daily_limit") or 1000)
    priority = int(form.get("priority") or 100)

    if not all([smtp_host, username, password, sender_email]):
        return JSONResponse({"error": "Missing required fields"}, status_code=400)

    # Test connection first
    test_ok, test_error = test_smtp_connection(smtp_host, smtp_port, encryption_type, username, password)
    if not test_ok:
        return JSONResponse({"error": f"Connection test failed: {test_error}"}, status_code=400)

    sender, error = create_sender(
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        encryption_type=encryption_type,
        username=username,
        password=password,
        sender_name=sender_name,
        sender_email=sender_email,
        hourly_limit=hourly_limit,
        daily_limit=daily_limit,
        priority=priority,
        connection_verified=True,
    )

    if error:
        return JSONResponse({"error": error}, status_code=400)

    return {"ok": True, "id": sender.id}


@app.post("/api/email/senders/{sender_id}/test", response_class=JSONResponse)
def test_sender_connection(sender_id: int):
    from backend.email.email_manager import get_sender_safe
    from backend.email.email_service import test_smtp_connection
    from backend.core.security import decrypt_key
    from backend.core.db import Session
    from backend.email.email_models import EmailSender
    
    with Session() as s:
        sender = s.get(EmailSender, sender_id)
        if not sender:
            return JSONResponse({"error": "Sender not found"}, status_code=404)
        
        decrypted_pwd = decrypt_key(sender.encrypted_password)
        success, error = test_smtp_connection(
            sender.smtp_host,
            sender.smtp_port,
            sender.encryption_type,
            sender.username,
            decrypted_pwd,
        )
        
        # Update test result
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        sender.last_test_at = now
        sender.last_test_success = success
        if error:
            sender.last_test_error = error[:200]
        if success and sender.health_status == "untested":
            sender.health_status = "healthy"
        s.commit()
    
    if success:
        return {"ok": True, "message": "Connection successful"}
    else:
        return JSONResponse({"ok": False, "error": error}, status_code=400)


@app.post("/api/email/senders/{sender_id}/update", response_class=JSONResponse)
async def update_smtp_sender(sender_id: int, request: Request):
    from backend.email.email_manager import update_sender
    
    form = await request.form()
    priority = form.get("priority")
    enabled = form.get("enabled")
    production_active = form.get("production_active")
    hourly_limit = form.get("hourly_limit")
    daily_limit = form.get("daily_limit")
    
    kwargs = {}
    if priority is not None:
        kwargs["priority"] = int(priority)
    if enabled is not None:
        kwargs["enabled"] = enabled in ("true", "True", "1", True)
    if production_active is not None:
        kwargs["production_active"] = production_active in ("true", "True", "1", True)
    if hourly_limit is not None:
        kwargs["hourly_limit"] = int(hourly_limit)
    if daily_limit is not None:
        kwargs["daily_limit"] = int(daily_limit)
    
    success, error = update_sender(sender_id, **kwargs)
    if not success:
        return JSONResponse({"error": error}, status_code=400)
    
    return {"ok": True}


@app.post("/api/email/senders/{sender_id}/delete", response_class=JSONResponse)
def delete_smtp_sender(sender_id: int):
    from backend.email.email_manager import delete_sender
    
    success, error = delete_sender(sender_id)
    if not success:
        return JSONResponse({"error": error}, status_code=400)
    
    return {"ok": True}


@app.post("/api/email/senders/{sender_id}/update-password", response_class=JSONResponse)
async def update_sender_password(sender_id: int, request: Request):
    """
    Update SMTP credential password for a sender.
    
    This endpoint is used when a sender has 'credentials_invalid' status to allow
    users to re-enter the password.
    
    Returns:
        { "ok": true } if successful
    """
    from backend.email.email_manager import update_sender
    from backend.email.email_service import test_smtp_connection
    from backend.core.db import Session
    from backend.email.email_models import EmailSender
    from backend.core.security import encrypt_key
    from datetime import datetime, timezone
    
    form = await request.form()
    new_password = str(form.get("password") or "").strip()
    
    if not new_password:
        return JSONResponse({"error": "Password required"}, status_code=400)
    
    with Session() as s:
        sender = s.get(EmailSender, sender_id)
        if not sender:
            return JSONResponse({"error": "Sender not found"}, status_code=404)
        
        # Test connection with new password before saving
        test_ok, test_error = test_smtp_connection(
            sender.smtp_host,
            sender.smtp_port,
            sender.encryption_type,
            sender.username,
            new_password,
        )
        
        if not test_ok:
            return JSONResponse(
                {"error": f"Connection test failed: {test_error}"}, 
                status_code=400
            )
        
        # Encrypt and save new password
        encrypted_pwd = encrypt_key(new_password)
        sender.encrypted_password = encrypted_pwd
        sender.health_status = "healthy"  # Reset to healthy
        sender.last_test_success = True
        sender.last_test_error = ""
        sender.last_test_at = datetime.now(timezone.utc).replace(tzinfo=None)
        s.commit()
    
    return {"ok": True, "message": "Password updated successfully"}


@app.post("/api/email/senders/import", response_class=JSONResponse)
async def import_smtp_senders(request: Request):
    from backend.email.email_manager import parse_csv_import, import_smtp_accounts
    
    form = await request.form()
    csv_content = str(form.get("csv_content") or "").strip()
    
    if not csv_content:
        return JSONResponse({"error": "CSV content required"}, status_code=400)
    
    valid_rows, errors = parse_csv_import(csv_content)
    
    if not valid_rows and errors:
        return JSONResponse({"error": "; ".join(errors)}, status_code=400)
    
    imported, import_errors = import_smtp_accounts(valid_rows)
    
    return {
        "imported": imported,
        "errors": errors + import_errors,
    }


@app.post("/api/email/send-test", response_class=JSONResponse)
async def send_test_email(request: Request):
    from backend.email.email_service import send_smtp_email
    from backend.core.db import Session
    from backend.email.email_models import EmailSender
    from backend.core.security import decrypt_key
    
    form = await request.form()
    sender_id = int(form.get("sender_id") or 0)
    test_recipient = str(form.get("test_recipient") or "").strip()
    test_subject = str(form.get("test_subject") or "LeadPilot Test Email").strip()
    test_body = str(form.get("test_body") or "This is a test email from LeadPilot.").strip()
    
    if not sender_id or not test_recipient:
        return JSONResponse({"error": "sender_id and test_recipient required"}, status_code=400)
    
    with Session() as s:
        sender = s.get(EmailSender, sender_id)
        if not sender:
            return JSONResponse({"error": "Sender not found"}, status_code=404)
        
        decrypted_pwd = decrypt_key(sender.encrypted_password)
        success, response = send_smtp_email(
            sender.smtp_host,
            sender.smtp_port,
            sender.encryption_type,
            sender.username,
            decrypted_pwd,
            sender.sender_email,
            sender.sender_name,
            test_recipient,
            test_subject,
            test_body,
        )
    
    if success:
        return {"ok": True, "message": "Test email sent successfully"}
    else:
        return JSONResponse({"ok": False, "error": response}, status_code=400)


@app.get("/api/email/campaigns", response_class=JSONResponse)
def api_email_campaigns(limit: int = 50, offset: int = 0):
    from backend.email.email_campaign import list_campaigns
    
    campaigns, total = list_campaigns(limit, offset)
    return {"campaigns": campaigns, "total": total}


@app.get("/api/email/campaigns/{campaign_id}", response_class=JSONResponse)
def api_email_campaign(campaign_id: int):
    from backend.email.email_campaign import get_campaign_stats
    
    stats = get_campaign_stats(campaign_id)
    if not stats:
        return JSONResponse({"error": "Campaign not found"}, status_code=404)
    
    return stats


@app.post("/api/email/campaigns", response_class=JSONResponse)
async def create_email_campaign(request: Request):
    from backend.email.email_campaign import create_campaign
    
    form = await request.form()
    name = str(form.get("name") or "").strip()
    subject = str(form.get("subject") or "").strip()
    body = str(form.get("body") or "").strip()
    
    if not name:
        return JSONResponse({"error": "Campaign name required"}, status_code=400)
    
    campaign, error = create_campaign(name, subject, body)
    if error:
        return JSONResponse({"error": error}, status_code=400)
    
    return {"ok": True, "id": campaign.id}


@app.post("/api/email/campaigns/{campaign_id}/schedule", response_class=JSONResponse)
async def schedule_email_campaign(campaign_id: int, request: Request):
    from backend.email.email_campaign import schedule_campaign
    
    form = await request.form()
    lead_ids_raw = form.getlist("lead_ids")
    lead_ids = []
    for raw in lead_ids_raw:
        try:
            lead_ids.append(int(raw))
        except ValueError:
            pass
    
    success, error = schedule_campaign(campaign_id, lead_ids)
    if not success:
        return JSONResponse({"error": error}, status_code=400)
    
    return {"ok": True}


@app.post("/api/email/campaigns/{campaign_id}/start", response_class=JSONResponse)
def start_email_campaign(campaign_id: int):
    from backend.email.email_campaign import start_campaign
    
    success, error = start_campaign(campaign_id)
    if not success:
        return JSONResponse({"error": error}, status_code=400)
    
    return {"ok": True}


@app.post("/api/email/campaigns/{campaign_id}/pause", response_class=JSONResponse)
def pause_email_campaign(campaign_id: int):
    from backend.email.email_campaign import pause_campaign
    
    success, error = pause_campaign(campaign_id)
    if not success:
        return JSONResponse({"error": error}, status_code=400)
    
    return {"ok": True}


@app.post("/api/email/campaigns/{campaign_id}/resume", response_class=JSONResponse)
def resume_email_campaign(campaign_id: int):
    from backend.email.email_campaign import resume_campaign
    
    success, error = resume_campaign(campaign_id)
    if not success:
        return JSONResponse({"error": error}, status_code=400)
    
    return {"ok": True}


@app.post("/api/email/campaigns/{campaign_id}/stop", response_class=JSONResponse)
def stop_email_campaign(campaign_id: int):
    from backend.email.email_campaign import stop_campaign
    
    success, error = stop_campaign(campaign_id)
    if not success:
        return JSONResponse({"error": error}, status_code=400)
    
    return {"ok": True}


@app.get("/api/email/queue/status", response_class=JSONResponse)
def api_email_queue_status(campaign_id: int = 0):
    from backend.email.email_queue import get_campaign_queue_status
    
    if not campaign_id:
        return JSONResponse({"error": "campaign_id required"}, status_code=400)
    
    status = get_campaign_queue_status(campaign_id)
    return status


# ---- PHASE 2: LEAD SCORE BACKFILL ENDPOINTS ----

@app.get("/admin/backfill-status", response_class=JSONResponse)
def admin_backfill_status(request: Request):
    if denied := admin_access_error(request):
        return denied
    """Get current backfill status without running the backfill."""
    from backend.services_tracking.lead_score_backfill import get_backfill_status
    
    return get_backfill_status()


@app.post("/admin/backfill-lead-scores", response_class=JSONResponse)
def admin_backfill_lead_scores(request: Request, batch_size: int = 100, max_batches: int | None = None):
    """
    Manually trigger lead score backfill for existing leads.
    
    Query params:
    - batch_size: number of leads per batch (default 100)
    - max_batches: maximum batches to process (default None = all)
    
    Returns progress statistics.
    """
    if denied := admin_access_error(request):
        return denied
    from backend.services_tracking.lead_score_backfill import backfill_lead_scores
    
    try:
        batch_size = max(1, min(batch_size, 1000))  # Clamp between 1 and 1000
        progress = backfill_lead_scores(
            batch_size=batch_size,
            max_batches=max_batches,
            skip_existing=True,
        )
        return progress.to_dict()
    except Exception as e:
        return JSONResponse(
            {"error": str(e), "status": "failed"},
            status_code=500,
        )


@app.get("/admin/backfill-verify", response_class=JSONResponse)
def admin_backfill_verify(request: Request):
    if denied := admin_access_error(request):
        return denied
    """Verify that all qualified leads now have quality scores."""
    from backend.services_tracking.lead_score_backfill import verify_backfill_coverage
    
    result = verify_backfill_coverage()
    return result


@app.post("/admin/backfill-cleanup-duplicates", response_class=JSONResponse)
def admin_backfill_cleanup_duplicates(request: Request, dry_run: bool = True, confirm: bool = False):
    """Identify and clean up any duplicate quality score records."""
    if denied := admin_access_error(request):
        return denied
    from backend.services_tracking.lead_score_backfill import cleanup_duplicate_scores

    if not dry_run and not confirm:
        return JSONResponse({"success": False, "error": "Explicit confirm=true is required for destructive cleanup."}, status_code=400)
    
    try:
        with maintenance_operation():
            result = cleanup_duplicate_scores(dry_run=dry_run)
        return {"success": True, **result}
    except RuntimeError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=409)
    except Exception as e:
        return JSONResponse(
            {"success": False, "error": str(e)},
            status_code=500,
        )


@app.get("/admin/backups", response_class=JSONResponse)
def admin_backup_status(request: Request):
    if denied := admin_access_error(request):
        return denied
    from backend.core.backup import backup_status
    from backend.core.db import engine
    return backup_status(engine, BASE_DIR / "data" / "backups")


@app.post("/admin/backups", response_class=JSONResponse)
def admin_create_backup(request: Request):
    if denied := admin_access_error(request):
        return denied
    from backend.core.backup import create_sqlite_backup
    from backend.core.db import engine
    try:
        with maintenance_operation():
            return create_sqlite_backup(engine, BASE_DIR / "data" / "backups")
    except RuntimeError as exc:
        return JSONResponse({"created": False, "error": str(exc)}, status_code=409)
    except (ValueError, FileNotFoundError) as exc:
        return JSONResponse({"created": False, "error": str(exc)}, status_code=400)


@app.get("/admin/backups/verify", response_class=JSONResponse)
def admin_verify_backup(request: Request, name: str):
    if denied := admin_access_error(request):
        return denied
    from backend.core.backup import verify_sqlite_backup
    backup_dir = (BASE_DIR / "data" / "backups").resolve()
    candidate = (backup_dir / Path(name).name).resolve()
    if candidate.parent != backup_dir:
        return JSONResponse({"valid": False, "error": "Invalid backup name."}, status_code=400)
    return verify_sqlite_backup(candidate)


@app.get("/api/email/quota-pauses", response_class=JSONResponse)
def api_email_quota_pauses():
    from backend.email.email_sender import get_smtp_quota_pauses

    return {"pauses": get_smtp_quota_pauses()}


@app.post("/api/email/quota-pauses/{pause_id}/resume", response_class=JSONResponse)
def resume_email_quota_pause(pause_id: int):
    from backend.email.email_sender import resume_smtp_quota_pause

    success, message = resume_smtp_quota_pause(pause_id)
    if not success:
        return JSONResponse({"ok": False, "error": message}, status_code=400)
    return {"ok": True, "message": message}


@app.post("/api/email/queue/{queue_id}/retry", response_class=JSONResponse)
def retry_email_queue_item(queue_id: int):
    from backend.email.email_runner import retry_failed_email

    success, message = retry_failed_email(queue_id)
    if not success:
        return JSONResponse({"ok": False, "error": message}, status_code=400)
    return {"ok": True, "message": message}


@app.post("/api/email/queue/{queue_id}/resolve-unknown", response_class=JSONResponse)
def resolve_unknown_email_queue_item(queue_id: int, action: str = Form(...)):
    from backend.email.email_runner import resolve_ambiguous_email

    success, message = resolve_ambiguous_email(queue_id, action)
    if not success:
        return JSONResponse({"ok": False, "error": message}, status_code=400)
    return {"ok": True, "message": message}


@app.get("/api/email/queue/stats", response_class=JSONResponse)
def api_email_send_stats(campaign_id: int = 0):
    from backend.email.email_runner import get_email_send_stats

    stats = get_email_send_stats(campaign_id or None)
    if "error" in stats:
        return JSONResponse(stats, status_code=500)
    return stats


@app.post("/api/email/queue/process", response_class=JSONResponse)
def process_email_queue():
    from backend.email.email_queue import get_pending_emails, process_email
    
    emails = get_pending_emails(batch_size=5)
    results = []
    
    for email_data in emails:
        success, message = process_email(email_data)
        results.append({"id": email_data["id"], "success": success, "message": message})
    
    return {"processed": len(results), "results": results}


@app.post("/api/email/queue/process-retries", response_class=JSONResponse)
def process_email_retries():
    from backend.email.email_queue import get_retry_emails, process_email
    
    emails = get_retry_emails(batch_size=5)
    results = []
    
    for email_data in emails:
        success, message = process_email(email_data)
        results.append({"id": email_data["id"], "success": success, "message": message})
    
    return {"processed": len(results), "results": results}


@app.post("/api/email/suppress", response_class=JSONResponse)
async def suppress_email_address(request: Request):
    from backend.email.email_queue import suppress_email
    
    form = await request.form()
    email = str(form.get("email") or "").strip().lower()
    reason = str(form.get("reason") or "bounce").strip()
    
    if not email:
        return JSONResponse({"error": "Email required"}, status_code=400)
    
    success, error = suppress_email(email, reason)
    if not success:
        return JSONResponse({"error": error}, status_code=400)
    
    return {"ok": True}



# ---------------------------------------------------------------------------
# Reply Tracking, Follow-ups & Workflow Checkpoints APIs
# ---------------------------------------------------------------------------

@app.get("/inbox", response_class=HTMLResponse)
def unified_inbox_page(request: Request):
    from backend.services_tracking.unified_inbox import SPAM_VISIBILITY_NOTE, list_accounts_summary

    return page(
        request,
        "inbox.html",
        title="Unified Inbox",
        accounts=list_accounts_summary(),
        spam_visibility_note=SPAM_VISIBILITY_NOTE,
    )


@app.get("/api/inbox/accounts", response_class=JSONResponse)
def api_inbox_accounts():
    from backend.services_tracking.unified_inbox import list_accounts_summary

    return {"accounts": list_accounts_summary()}


@app.get("/api/inbox/messages", response_class=JSONResponse)
def api_inbox_messages(folder: str = "all", account_id: int = 0, q: str = "", limit: int = 50, offset: int = 0):
    from backend.services_tracking.unified_inbox import list_inbox_messages

    return list_inbox_messages(
        folder=folder,
        account_id=account_id or None,
        q=q,
        limit=limit,
        offset=offset,
    )


@app.get("/api/inbox/threads/{thread_id}", response_class=JSONResponse)
def api_inbox_thread(thread_id: int):
    from backend.services_tracking.unified_inbox import get_thread_conversation

    data = get_thread_conversation(thread_id)
    if not data:
        return JSONResponse({"error": "Thread not found"}, status_code=404)
    return data


@app.post("/api/inbox/events", response_class=JSONResponse)
async def api_inbox_record_event(request: Request):
    from backend.services_tracking.unified_inbox import record_delivery_event

    payload = await request.json()
    return record_delivery_event(
        message_id=str(payload.get("message_id") or ""),
        event_type=str(payload.get("event_type") or "unknown"),
        provider=str(payload.get("provider") or "smtp"),
        detail=str(payload.get("detail") or ""),
    )


@app.post("/api/inbox/followups/{followup_id}/approve", response_class=JSONResponse)
def api_inbox_approve_followup(followup_id: int):
    from backend.services_tracking.unified_inbox import approve_followup

    ok, msg = approve_followup(followup_id)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.get("/api/inbox/status", response_class=JSONResponse)
def api_inbox_status():
    from backend.services_tracking.reply_tracker import get_inbox_status

    return get_inbox_status()


@app.get("/api/replies", response_class=JSONResponse)
def api_list_replies(limit: int = 50):
    from backend.automation.automation_models import EmailReply

    with db() as s:
        rows = s.scalars(
            select(EmailReply).order_by(EmailReply.created_at.desc()).limit(max(1, min(limit, 200)))
        ).all()
        return {
            "replies": [
                {
                    "id": r.id,
                    "lead_id": r.lead_id,
                    "campaign_id": r.campaign_id,
                    "sender_email": r.sender_email,
                    "subject": r.subject,
                    "classification": r.classification,
                    "confidence": r.confidence,
                    "summary": r.summary,
                    "recommended_action": r.recommended_action,
                    "received_at": r.received_at.isoformat() if r.received_at else None,
                }
                for r in rows
            ]
        }


@app.get("/api/followups", response_class=JSONResponse)
def api_list_followups(limit: int = 50):
    from backend.automation.automation_models import FollowUpSchedule

    with db() as s:
        rows = s.scalars(
            select(FollowUpSchedule).order_by(FollowUpSchedule.scheduled_for.asc()).limit(max(1, min(limit, 200)))
        ).all()
        return {
            "followups": [
                {
                    "id": f.id,
                    "lead_id": f.lead_id,
                    "campaign_id": f.campaign_id,
                    "sequence_number": f.sequence_number,
                    "max_followups": f.max_followups,
                    "status": f.status,
                    "reason": f.reason,
                    "cancelled_reason": f.cancelled_reason,
                    "scheduled_for": f.scheduled_for.isoformat() if f.scheduled_for else None,
                }
                for f in rows
            ]
        }


@app.get("/api/workflows/checkpoints", response_class=JSONResponse)
def api_workflow_checkpoints(limit: int = 50):
    from backend.automation.automation_models import WorkflowCheckpoint

    with db() as s:
        rows = s.scalars(
            select(WorkflowCheckpoint).order_by(WorkflowCheckpoint.updated_at.desc()).limit(max(1, min(limit, 200)))
        ).all()
        return {
            "checkpoints": [
                {
                    "thread_id": c.thread_id,
                    "lead_id": c.lead_id,
                    "campaign_id": c.campaign_id,
                    "current_node": c.current_node,
                    "status": c.status,
                    "updated_at": c.updated_at.isoformat() if c.updated_at else None,
                }
                for c in rows
            ]
        }


# ---------------------------------------------------------------------------
# Email Runner Lifecycle
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def startup_email_worker():
    """Initialize and start the email processing worker on app startup."""
    # Import AI models to register tables with declarative base
    import backend.ai.ai_models  # noqa: F401
    
    initialize_database()
    from backend.ai.ai_provider import _ensure_default_providers

    _ensure_default_providers()
    mark_stale_jobs_failed()
    resume_queued_jobs()
    from backend.email.email_runner import start_email_worker
    import logging as _logging
    
    logger = _logging.getLogger(__name__)
    logger.info("Starting email worker on application startup")
    start_email_worker()
    from backend.services_tracking.background_scheduler import start_tracking_workers

    start_tracking_workers()


@app.on_event("shutdown")
async def shutdown_email_worker():
    """Stop the email processing worker on app shutdown."""
    from backend.email.email_runner import stop_email_worker
    import logging as _logging
    
    logger = _logging.getLogger(__name__)
    logger.info("Stopping email worker on application shutdown")
    stop_email_worker()
    from backend.services_tracking.background_scheduler import stop_tracking_workers

    stop_tracking_workers()
    from backend.ai.service import close_reused_llm_clients

    close_reused_llm_clients()
