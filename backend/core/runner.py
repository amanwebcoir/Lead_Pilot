import json
import json
import os
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from backend.core.db import Campaign, IntelligenceReport, Lead, LeadQualityScore, PipelineJob, RejectedLead, ScrapeJob, Session
from backend.services.services import audit_site, enrich_site, generate_outreach_email
from backend.services_tracking.duplicate_detection import detect_duplicate_comprehensive
from backend.services_tracking.lead_scoring import calculate_lead_score
from backend.services_tracking.rejection_tracking import track_rejected_lead

def _worker_setting(name: str, default: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, maximum))


MAX_WORKERS = _worker_setting("LEADPILOT_SCRAPE_WORKERS", 4, 32)
AI_WORKERS = _worker_setting("LEADPILOT_AI_WORKERS", 2, 20)
PIPELINE_WORKERS = _worker_setting("LEADPILOT_PIPELINE_WORKERS", 2, 16)
_scrape_executor = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="gmaps-worker")
_pipeline_executor = ThreadPoolExecutor(max_workers=PIPELINE_WORKERS, thread_name_prefix="pipeline-mgr")
_lock = threading.Lock()
_scrape_stop_events: dict[int, threading.Event] = {}

# Maps pipeline_job_id -> "run" | "pause" | "stop"
_pipeline_signals: dict[int, str] = {}
_active_pipeline_ids: set[int] = set()
_SCRAPE_LOCK_TIMEOUT = timedelta(minutes=5)
_PIPELINE_LOCK_TIMEOUT = timedelta(minutes=30)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _load_id_list(raw: str | None) -> list[int]:
    try:
        vals = json.loads(raw or "[]")
        return [int(v) for v in vals]
    except Exception:
        return []


def _load_string_list(raw: str | None) -> list[str]:
    try:
        values = json.loads(raw or "[]")
        return [value for value in values if isinstance(value, str)]
    except (TypeError, ValueError):
        return []


def save_intelligence_report(session, lead_id: int, audit: dict, score: int) -> None:
    """Create or update the persistent AI intelligence report for a lead."""
    existing = session.scalar(select(IntelligenceReport).where(IntelligenceReport.lead_id == lead_id))
    now = _utcnow()
    checks_str = json.dumps(audit.get("checks") or {})
    if existing:
        existing.score = score
        existing.checks_json = checks_str
        existing.pain_points = audit.get("pain_points_text") or audit.get("report") or ""
        existing.insights = audit.get("insights") or ""
        existing.recommendations = audit.get("recommendations") or ""
        existing.outreach_suggestions = audit.get("outreach_suggestions") or ""
        existing.raw_report = audit.get("report") or ""
        existing.model_used = audit.get("model_used") or ""
        existing.updated_at = now
    else:
        session.add(
            IntelligenceReport(
                lead_id=lead_id,
                score=score,
                checks_json=checks_str,
                pain_points=audit.get("pain_points_text") or audit.get("report") or "",
                insights=audit.get("insights") or "",
                recommendations=audit.get("recommendations") or "",
                outreach_suggestions=audit.get("outreach_suggestions") or "",
                raw_report=audit.get("report") or "",
                model_used=audit.get("model_used") or "",
                created_at=now,
                updated_at=now,
            )
        )


def mark_stale_jobs_failed() -> None:
    """Recover expired scrape claims and safely pause unfinished pipeline jobs."""
    now = _utcnow()
    scrape_expired_before = now - _SCRAPE_LOCK_TIMEOUT
    pipeline_expired_before = now - _PIPELINE_LOCK_TIMEOUT
    with Session() as s:
        stale_scrapes = s.scalars(
            select(ScrapeJob).where(
                ScrapeJob.status == "running",
                or_(
                    ScrapeJob.claimed_at.is_(None),
                    ScrapeJob.claimed_at <= scrape_expired_before,
                ),
            )
        ).all()
        for j in stale_scrapes:
            j.status = "queued"
            j.error = "Recovered after interruption; saved leads are preserved."
            j.claimed_at = None
            j.claim_token = None

        stale_pipes = s.scalars(
            select(PipelineJob).where(
                PipelineJob.status == "running",
                or_(
                    PipelineJob.claimed_at.is_(None),
                    PipelineJob.claimed_at <= pipeline_expired_before,
                ),
            )
        ).all()
        for p in stale_pipes:
            all_ids = _load_id_list(p.lead_ids_json)
            done_ids = set(_load_id_list(p.completed_ids_json))
            remaining = [i for i in all_ids if i not in done_ids]
            if remaining:
                p.status = "paused"
                p.current_lead = ""
                p.error = "Paused by server restart — click Resume to continue."
            else:
                p.status = "completed"
                p.current_lead = ""
                p.finished_at = now
            p.claimed_at = None
            p.claim_token = None

        if stale_scrapes or stale_pipes:
            s.commit()


def resume_queued_jobs() -> None:
    """Dispatch queued jobs from this process after acquiring the app startup lock."""
    with Session() as s:
        scrape_ids = list(
            s.scalars(select(ScrapeJob.id).where(ScrapeJob.status == "queued")).all()
        )
        pipeline_ids = list(
            s.scalars(select(PipelineJob.id).where(PipelineJob.status == "queued")).all()
        )

    for job_id in scrape_ids:
        _scrape_executor.submit(_execute_scrape_job, job_id)

    with _lock:
        for job_id in pipeline_ids:
            if job_id in _active_pipeline_ids:
                continue
            _pipeline_signals[job_id] = "run"
            _active_pipeline_ids.add(job_id)
            _pipeline_executor.submit(_execute_pipeline_job, job_id)


def _execute_scrape_job(job_id: int) -> None:
    with _lock:
        stop_event = _scrape_stop_events.setdefault(job_id, threading.Event())
    now = _utcnow()
    claim_token = secrets.token_urlsafe(32)
    with Session() as s:
        claimed = s.execute(
            update(ScrapeJob)
            .where(ScrapeJob.id == job_id, ScrapeJob.status == "queued")
            .values(status="running", claimed_at=now, claim_token=claim_token)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            s.rollback()
            with _lock:
                _scrape_stop_events.pop(job_id, None)
            return
        s.commit()
        job = s.get(ScrapeJob, job_id)
        if not job:
            return
        campaign_id = job.campaign_id
        query = job.query
        target = job.target_count
        job.started_at = job.started_at or now
        found_total = job.found_count
        saved_total = job.saved_count
        skipped_total = job.skipped_count
        processed_keys = set(_load_string_list(job.progress_json))
        s.commit()

    def save_page(batch: list[dict]) -> None:
        nonlocal found_total, saved_total, skipped_total
        if stop_event.is_set():
            return
        rejections_to_track = []  # Phase 2: Collect rejections for later tracking
        
        with _lock:
            with Session() as s:
                added_now = 0
                skipped_now = 0
                for item in batch:
                    pid = (item.get("place_id") or "").strip()
                    na_key = (item["business_name"].strip().lower(), item["address"].strip().lower())
                    progress_key = (
                        f"pid:{pid}"
                        if pid
                        else f"na:{na_key[0]}|{na_key[1]}"
                    )
                    if progress_key in processed_keys:
                        skipped_now += 1
                        continue
                    processed_keys.add(progress_key)
                    found_total += 1
                    from backend.services_tracking.lead_quality import normalize_email, normalize_phone

                    # Contact availability affects outreach eligibility, not whether a
                    # sufficiently identified business listing is a discovered lead.
                    name = (item.get("business_name") or "").strip()
                    address = (item.get("address") or "").strip()
                    website = (item.get("website") or "").strip()
                    if not name or not (pid or address or website):
                        rejections_to_track.append(({
                            "campaign_id": campaign_id,
                            "source_data": item,
                            "rejection_reason": "Business listing is missing identifying information",
                            "rejection_category": "INCOMPLETE_LISTING",
                            "scrape_job_id": job_id,
                        }))
                        skipped_now += 1
                        continue
                    item["email"] = normalize_email(item.get("email"))
                    item["phone"] = normalize_phone(item.get("phone"))
                    
                    # Phase 2: Call detect_duplicate_comprehensive BEFORE insertion
                    # This uses all signals: place_id, name+address, email, phone, website
                    dup_lead, dup_signal = detect_duplicate_comprehensive(
                        campaign_id=campaign_id,
                        place_id=pid,
                        business_name=item["business_name"],
                        address=item["address"],
                        email=item.get("email") or "",
                        phone=item.get("phone") or "",
                        website=item.get("website") or "",
                        session=s,  # Pass session to avoid nested session issues
                    )
                    
                    if dup_lead:
                        # Phase 2: Collect duplicate rejection (track after transaction)
                        rejections_to_track.append(({
                            "campaign_id": campaign_id,
                            "source_data": item,
                            "rejection_reason": f"Duplicate of lead #{dup_lead.id} (detected by {dup_signal})",
                            "rejection_category": "DUPLICATE",
                            "duplicate_of_lead_id": dup_lead.id,
                            "scrape_job_id": job_id,
                        }))
                        skipped_now += 1
                        continue
                    
                    try:
                        with s.begin_nested():
                            new_lead = Lead(
                                campaign_id=campaign_id,
                                business_name=item["business_name"],
                                category=item["category"],
                                email=item["email"],
                                phone=item["phone"],
                                website=item["website"],
                                address=item["address"],
                                rating=item["rating"],
                                reviews=item["reviews"],
                                place_id=pid,
                                source="google_maps",
                            )
                            s.add(new_lead)
                            s.flush()
                            
                            # Phase 2: Calculate quality score and persist
                            try:
                                overall_score, score_breakdown = calculate_lead_score(
                                    email=item.get("email"),
                                    phone=item.get("phone"),
                                    category=item.get("category"),
                                    website=item.get("website"),
                                    address=item.get("address"),
                                    rating=item.get("rating"),
                                    reviews=item.get("reviews"),
                                    business_name=item.get("business_name"),
                                    place_id=pid,
                                )
                                quality_score = LeadQualityScore(
                                    lead_id=new_lead.id,
                                    overall_score=overall_score,
                                    contact_validity_score=score_breakdown["contact_validity"]["score"],
                                    business_relevance_score=score_breakdown["business_relevance"]["score"],
                                    website_info_score=score_breakdown["website_info"]["score"],
                                    service_opportunity_score=score_breakdown["service_opportunity"]["score"],
                                    data_completeness_score=score_breakdown["data_completeness"]["score"],
                                    score_breakdown_json=json.dumps(score_breakdown),
                                    scoring_notes="",
                                )
                                s.add(quality_score)
                            except Exception as scoring_error:
                                # Log scoring error but don't fail - allow lead without score
                                import sys
                                print(f"Phase 2 scoring error: {scoring_error}", file=sys.stderr)
                            s.flush()
                    except IntegrityError:
                        duplicate = s.scalar(
                            select(Lead.id).where(
                                Lead.campaign_id == campaign_id,
                                or_(
                                    and_(bool(pid), Lead.place_id == pid),
                                    and_(
                                        func.lower(func.trim(Lead.business_name)) == na_key[0],
                                        func.lower(func.trim(Lead.address)) == na_key[1],
                                    ),
                                ),
                            ).limit(1)
                        )
                        if duplicate is None:
                            raise
                        # Phase 2: Collect duplicate rejection (track after transaction)
                        rejections_to_track.append(({
                            "campaign_id": campaign_id,
                            "source_data": item,
                            "rejection_reason": f"Duplicate of lead #{duplicate}",
                            "rejection_category": "DUPLICATE",
                            "duplicate_of_lead_id": duplicate,
                            "scrape_job_id": job_id,
                        }))
                        skipped_now += 1
                        continue
                    added_now += 1
                saved_total += added_now
                skipped_total += skipped_now
                job = s.get(ScrapeJob, job_id)
                if not job or job.claim_token != claim_token or job.status != "running":
                    raise RuntimeError("Scrape job claim was lost.")
                job.found_count = found_total
                job.saved_count = saved_total
                job.skipped_count = skipped_total
                job.progress_json = json.dumps(sorted(processed_keys))
                job.claimed_at = _utcnow()
                s.commit()
        
        # Phase 2: Track rejections after transaction commit (outside lock)
        for rejection in rejections_to_track:
            track_rejected_lead(**rejection)

    try:
        # Import the scraper manager
        from backend.scrapers.scraper_manager import run_discovery
        
        # Read scraper source from job
        with Session() as s:
            job = s.get(ScrapeJob, job_id)
            scraper_source = job.scraper_source if job else "serper"
        
        # Run discovery using the scraper manager (supports fallback)
        fetch_all = target is None or target <= 0
        results, fallback_event = run_discovery(
            query=query,
            limit=None if fetch_all else target,
            source=scraper_source,
            on_page=save_page,
            should_stop=stop_event.is_set,
            job_id=job_id,
            fetch_all=fetch_all,
        )
        
        # Update job with results and fallback info
        with Session() as s:
            job = s.get(ScrapeJob, job_id)
            if job and job.claim_token == claim_token:
                job.status = "stopped" if stop_event.is_set() else "completed"
                job.found_count = found_total
                job.saved_count = saved_total
                job.skipped_count = skipped_total
                if fallback_event:
                    job.fallback_attempted = True
                    job.fallback_reason = str(fallback_event)
                job.finished_at = _utcnow()
                job.claimed_at = None
                job.claim_token = None
                s.commit()
    except Exception as e:
        with Session() as s:
            job = s.get(ScrapeJob, job_id)
            if job and job.claim_token == claim_token:
                job.status = "stopped" if stop_event.is_set() else "failed"
                job.found_count = found_total
                job.saved_count = saved_total
                job.skipped_count = skipped_total
                job.error = "" if stop_event.is_set() else f"{type(e).__name__}: scrape worker failed; inspect local server logs."
                job.finished_at = _utcnow()
                job.claimed_at = None
                job.claim_token = None
                s.commit()
    finally:
        with _lock:
            _scrape_stop_events.pop(job_id, None)


def stop_scrape_job(job_id: int) -> tuple[bool, str]:
    """Request that one queued or running scrape job stop safely."""
    with Session() as s:
        status = s.scalar(select(ScrapeJob.status).where(ScrapeJob.id == job_id))
        if not status:
            return False, "Scrape job not found."
        if status in ("completed", "failed", "stopped"):
            return False, f"Scrape job is already {status}."
        if status == "queued":
            stopped = s.execute(
                update(ScrapeJob)
                .where(ScrapeJob.id == job_id, ScrapeJob.status == "queued")
                .values(status="stopped", finished_at=_utcnow())
                .execution_options(synchronize_session=False)
            )
            if stopped.rowcount == 1:
                s.commit()
                return True, "Queued scrape job stopped."
            status = s.scalar(select(ScrapeJob.status).where(ScrapeJob.id == job_id))
            if status in (None, "completed", "failed", "stopped"):
                return False, f"Scrape job is already {status or 'missing'}."
        if status != "running":
            return False, f"Scrape job cannot be stopped while {status}."
    with _lock:
        event = _scrape_stop_events.get(job_id)
        if event is None:
            event = threading.Event()
            _scrape_stop_events[job_id] = event
        event.set()
    return True, "Stop requested. The worker will preserve saved leads and stop at its next checkpoint."


def launch_scrape_jobs(specs: list[tuple[int, str, int]], source: str = "serper") -> tuple[list[int], list[str]]:
    """
    Launch scrape jobs for multiple campaigns.
    
    Args:
        specs: List of (campaign_id, query, target_count) tuples
        source: Scraper source - "serper" or "google_maps_browser" (default "serper")
        
    Returns:
        Tuple of (launched_job_ids, skipped_messages)
    """
    # Validate source
    if source not in ("serper", "google_maps_browser"):
        return [], [f"Invalid scraper source: {source}"]
    
    launched: list[int] = []
    skipped: list[str] = []

    with _lock:
        with Session() as s:
            active_cids = set(
                s.scalars(
                    select(ScrapeJob.campaign_id).where(ScrapeJob.status.in_(["queued", "running"]))
                ).all()
            )
            for campaign_id, query, target_count in specs:
                camp = s.get(Campaign, campaign_id)
                if not camp:
                    skipped.append(f"Campaign #{campaign_id} not found.")
                    continue
                if campaign_id in active_cids:
                    skipped.append(f'"{camp.name}" is already running.')
                    continue
                q = (query or "").strip()
                if not q:
                    skipped.append(f'"{camp.name}" has no search query.')
                    continue
                target = int(target_count)
                if target < 1:
                    skipped.append(f'"{camp.name}" target must be a positive integer.')
                    continue
                job = ScrapeJob(
                    campaign_id=campaign_id,
                    query=q,
                    target_count=target,
                    scraper_source=source,
                    status="queued",
                )
                s.add(job)
                s.flush()
                launched.append(job.id)
                active_cids.add(campaign_id)
            s.commit()

    for jid in launched:
        _scrape_executor.submit(_execute_scrape_job, jid)

    return launched, skipped


def _process_lead(lead_id: int, mode: str) -> tuple[bool, str, str]:
    """Run enrich / intelligence / outreach / full for a single lead. Returns (ok, lead_name, error)."""
    with Session() as s:
        x = s.get(Lead, lead_id)
        if not x:
            return False, f"Lead #{lead_id}", "Lead not found."
        name = x.business_name
        category = x.category
        website = x.website
        email = x.email
        phone = x.phone
        pain_points = x.pain_points
        recommendations = x.recommendations

    errors: list[str] = []
    updated_email = email
    updated_phone = phone
    updated_pain = pain_points
    updated_recs = recommendations
    updated_score = None
    updated_status = None
    updated_subject = None
    updated_body = None
    audit_result: dict | None = None

    # Step 1: Enrichment
    if mode in ("enrich", "full"):
        if website:
            data = enrich_site(website, business_name=name)
            if data.get("error"):
                errors.append(f"Enrich: {data['error']}")
            else:
                if not updated_email and data["email"]:
                    updated_email = data["email"]
                if not updated_phone and data["phone"]:
                    updated_phone = data["phone"]
        elif mode == "enrich":
            return False, name, "No website URL."

    # Step 2: Intelligence (single combined structured AI call + persistent report!)
    if mode in ("intelligence", "full"):
        if website:
            audit_result = audit_site(website, business_name=name, category=category)
            updated_pain = audit_result["report"]
            if not audit_result["ok"]:
                errors.append(f"Audit: {audit_result['report']}")
                audit_result = None
            else:
                if audit_result.get("recommendations"):
                    updated_recs = audit_result["recommendations"]
                if audit_result.get("ai_error") and mode == "intelligence":
                    errors.append(audit_result["ai_error"])
                contact_bonus = (10 if updated_email else 0) + (5 if updated_phone else 0)
                updated_score = min(100, audit_result["score_base"] + contact_bonus)
                updated_status = "ANALYZED"
        elif mode == "intelligence":
            return False, name, "No website URL."
        else:
            updated_score = (20 if updated_email else 0) + (15 if updated_phone else 0)

    # Step 3: Outreach Draft
    if mode in ("outreach", "full"):
        ok_mail, subj_or_err, body = generate_outreach_email(
            business_name=name,
            category=category,
            website=website,
            pain_points=updated_pain,
            recommendations=updated_recs,
        )
        if ok_mail:
            updated_subject = subj_or_err
            updated_body = body
        else:
            errors.append(f"Outreach: {subj_or_err}")

    # Persist updates + saved IntelligenceReport
    with _lock:
        with Session() as s:
            x = s.get(Lead, lead_id)
            if x:
                x.email = updated_email
                x.phone = updated_phone
                x.pain_points = updated_pain
                x.recommendations = updated_recs
                if updated_score is not None:
                    x.score = updated_score
                if updated_status is not None and x.status == "NEW":
                    x.status = updated_status
                if updated_subject is not None:
                    x.subject = updated_subject
                if updated_body is not None:
                    x.email_body = updated_body
                if audit_result is not None and updated_score is not None:
                    save_intelligence_report(s, lead_id, audit_result, updated_score)
                s.commit()

    if errors and (mode != "full" or updated_body is None):
        return False, name, " | ".join(errors)
    return True, name, ""


def _execute_pipeline_job(job_id: int) -> None:
    claim_token = secrets.token_urlsafe(32)
    claimed_at = _utcnow()
    with _lock:
        with Session() as s:
            claimed = s.execute(
                update(PipelineJob)
                .where(PipelineJob.id == job_id, PipelineJob.status == "queued")
                .values(status="running", claimed_at=claimed_at, claim_token=claim_token)
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                _active_pipeline_ids.discard(job_id)
                return
            s.commit()
            job = s.get(PipelineJob, job_id)
            if not job:
                return
            if _pipeline_signals.get(job_id) in ("pause", "stop"):
                target_status = "paused" if _pipeline_signals[job_id] == "pause" else "stopped"
                job.status = target_status
                job.current_lead = ""
                job.claimed_at = None
                job.claim_token = None
                if target_status == "stopped":
                    job.finished_at = _utcnow()
                s.commit()
                _active_pipeline_ids.discard(job_id)
                return

            mode = job.mode
            all_ids = _load_id_list(job.lead_ids_json)
            completed_ids = _load_id_list(job.completed_ids_json)
            failed_ids = _load_id_list(job.failed_ids_json or "[]")
            done_set = set(completed_ids)
            failed_set = set(failed_ids)
            remaining = [lid for lid in all_ids if lid not in done_set and lid not in failed_set]
            done = len(completed_ids)
            succeeded = job.success_count
            failed = job.failed_count
            last_err = job.error or ""

            if not remaining:
                job.status = "completed"
                job.current_lead = ""
                job.finished_at = _utcnow()
                job.claimed_at = None
                job.claim_token = None
                s.commit()
                _active_pipeline_ids.discard(job_id)
                return

            if not job.started_at:
                job.started_at = _utcnow()
            job.total_count = len(all_ids)
            job.done_count = done
            job.error = ""
            s.commit()

    signal_triggered = ""
    try:
        # Process remaining leads in small chunks so pause/stop respond quickly!
        with ThreadPoolExecutor(max_workers=AI_WORKERS, thread_name_prefix="ai-lead") as pool:
            idx = 0
            while idx < len(remaining):
                with _lock:
                    sig = _pipeline_signals.get(job_id, "run")
                if sig in ("pause", "stop"):
                    signal_triggered = sig
                    break

                chunk = remaining[idx : idx + AI_WORKERS]
                idx += len(chunk)

                # Update current_lead hint before starting chunk
                with _lock:
                    with Session() as s:
                        job = s.get(PipelineJob, job_id)
                        if job and job.claim_token == claim_token:
                            names = list(
                                s.scalars(select(Lead.business_name).where(Lead.id.in_(chunk))).all()
                            )
                            job.current_lead = ", ".join(names)[:200]
                            s.commit()

                futures = [(lid, pool.submit(_process_lead, lid, mode)) for lid in chunk]
                for lid, fut in futures:
                    try:
                        ok, lead_name, err = fut.result()
                    except Exception as e:
                        ok, lead_name, err = False, f"Lead #{lid}", str(e)

                    done += 1
                    if ok:
                        completed_ids.append(lid)
                        succeeded += 1
                    else:
                        failed_ids.append(lid)
                        failed += 1
                        if err:
                            last_err = f"{lead_name}: {err}"

                    with _lock:
                        with Session() as s:
                            job = s.get(PipelineJob, job_id)
                            if job and job.claim_token == claim_token:
                                job.done_count = done
                                job.success_count = succeeded
                                job.failed_count = failed
                                job.completed_ids_json = json.dumps(completed_ids)
                                job.failed_ids_json = json.dumps(failed_ids)
                                job.claimed_at = _utcnow()
                                if last_err:
                                    job.error = last_err[:500]
                                s.commit()

        with _lock:
            sig = signal_triggered or _pipeline_signals.get(job_id, "run")
            with Session() as s:
                job = s.get(PipelineJob, job_id)
                if job and job.claim_token == claim_token:
                    job.done_count = done
                    job.success_count = succeeded
                    job.failed_count = failed
                    job.completed_ids_json = json.dumps(completed_ids)
                    job.failed_ids_json = json.dumps(failed_ids)
                    job.current_lead = ""
                    if last_err:
                        job.error = last_err[:500]
                    if done >= len(all_ids):
                        job.status = "failed" if (failed > 0 and succeeded == 0) else "completed"
                        job.finished_at = _utcnow()
                    elif sig == "pause":
                        job.status = "paused"
                    elif sig == "stop":
                        job.status = "stopped"
                        job.finished_at = _utcnow()
                    else:
                        job.status = "completed"
                        job.finished_at = _utcnow()
                    job.claimed_at = None
                    job.claim_token = None
                    s.commit()
            _active_pipeline_ids.discard(job_id)
            _pipeline_signals.pop(job_id, None)
    except Exception as e:
        with _lock:
            with Session() as s:
                job = s.get(PipelineJob, job_id)
                if job and job.claim_token == claim_token:
                    job.status = "failed"
                    job.error = f"{type(e).__name__}: pipeline worker failed; inspect local server logs."
                    job.current_lead = ""
                    job.finished_at = _utcnow()
                    job.claimed_at = None
                    job.claim_token = None
                    s.commit()
            _active_pipeline_ids.discard(job_id)
            _pipeline_signals.pop(job_id, None)


def launch_pipeline_job(lead_ids: list[int], mode: str, campaign_id: int | None = None) -> tuple[int | None, str]:
    mode = (mode or "full").strip().lower()
    if mode not in ("enrich", "intelligence", "outreach", "full"):
        return None, "Invalid pipeline mode."
    clean_ids = list(dict.fromkeys(int(i) for i in lead_ids))
    if not clean_ids:
        return None, "No leads selected."

    with _lock:
        with Session() as s:
            valid_ids = list(s.scalars(select(Lead.id).where(Lead.id.in_(clean_ids))).all())
            if not valid_ids:
                return None, "No valid leads found."
            job = PipelineJob(
                campaign_id=campaign_id or None,
                mode=mode,
                status="queued",
                total_count=len(valid_ids),
                lead_ids_json=json.dumps(valid_ids),
                completed_ids_json="[]",
                failed_ids_json="[]",
            )
            s.add(job)
            s.commit()
            jid = job.id
        _pipeline_signals[jid] = "run"
        _active_pipeline_ids.add(jid)

    _pipeline_executor.submit(_execute_pipeline_job, jid)
    return jid, ""


def pause_pipeline_job(job_id: int) -> tuple[bool, str]:
    with _lock:
        with Session() as s:
            job = s.get(PipelineJob, job_id)
            if not job:
                return False, "Pipeline job not found."
            if job.status not in ("queued", "running"):
                return False, f"Job #{job_id} is {job.status} and cannot be paused."
            _pipeline_signals[job_id] = "pause"
            job.status = "paused"
            job.current_lead = "Pausing after current lead…"
            s.commit()
    return True, f"Pipeline Job #{job_id} pausing safely — progress is saved."


def stop_pipeline_job(job_id: int) -> tuple[bool, str]:
    with _lock:
        with Session() as s:
            job = s.get(PipelineJob, job_id)
            if not job:
                return False, "Pipeline job not found."
            if job.status in ("completed", "failed", "stopped"):
                return False, f"Job #{job_id} is already {job.status}."
            _pipeline_signals[job_id] = "stop"
            was_running = job_id in _active_pipeline_ids
            job.status = "stopped"
            job.current_lead = "Stopping after current lead…" if was_running else ""
            if not was_running:
                job.finished_at = _utcnow()
            s.commit()
    return True, f"Pipeline Job #{job_id} stopped — completed leads are saved."


def resume_pipeline_job(job_id: int) -> tuple[bool, str]:
    with _lock:
        with Session() as s:
            job = s.get(PipelineJob, job_id)
            if not job:
                return False, "Pipeline job not found."
            all_ids = _load_id_list(job.lead_ids_json)
            completed_ids = set(_load_id_list(job.completed_ids_json))
            failed_ids = set(_load_id_list(job.failed_ids_json or "[]"))
            done_ids = completed_ids | failed_ids  # Both completed and failed are "done"
            remaining = [i for i in all_ids if i not in done_ids]
            if not remaining:
                job.status = "completed"
                job.finished_at = _utcnow()
                s.commit()
                return False, f"Job #{job_id} already finished all leads."
            if job_id in _active_pipeline_ids and _pipeline_signals.get(job_id) == "run":
                return False, f"Job #{job_id} is already running."
            # Clear failed_ids so they can be retried on resume
            job.failed_ids_json = "[]"
            job.failed_count = 0
            job.status = "queued"
            job.error = ""
            job.finished_at = None
            job.current_lead = ""
            s.commit()
            already_active = job_id in _active_pipeline_ids
            _pipeline_signals[job_id] = "run"
            if not already_active:
                _active_pipeline_ids.add(job_id)

    if not already_active:
        _pipeline_executor.submit(_execute_pipeline_job, job_id)
    return True, f"Resumed Job #{job_id} with {len(remaining)} remaining leads (completed leads skipped)."
