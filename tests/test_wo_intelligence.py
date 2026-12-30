import uuid

from fastapi.testclient import TestClient

from app import app
from backend.ai.output_schemas import LeadIntelligenceOutput
from backend.core.db import Campaign, Lead, Session
from backend.services.services import audit_site


def test_website_audit_reports_the_model_that_succeeded(monkeypatch):
    class MockPage:
        url = "https://public.example/"
        text = (
            "<html><head><title>Public business</title>"
            '<meta name="description" content="About us">'
            '<meta name="viewport" content="width=device-width">'
            "</head><body><h1>Welcome</h1></body></html>"
        )

        def raise_for_status(self):
            return None

    monkeypatch.setattr("backend.services.services._safe_get", lambda url: MockPage())
    monkeypatch.setattr(
        "backend.ai.groq_client.analyze_lead_intelligence",
        lambda **kwargs: (
            True,
            LeadIntelligenceOutput(
                business_summary="Useful",
                pain_points=["Missing meta description"],
                recommendations=["Digital Marketing, supported by missing meta description"],
            ),
            "",
        ),
    )
    monkeypatch.setattr(
        "backend.ai.groq_client.get_groq_model_name",
        lambda: "fallback-model",
    )

    result = audit_site("https://public.example/")

    assert result["ok"] is True
    assert result["ai_ok"] is True
    assert result["model_used"] == "groq/fallback-model"


def test_website_intelligence_json_api_persists_mocked_report(monkeypatch):
    import app as app_module

    suffix = uuid.uuid4().hex
    with Session() as session:
        campaign = Campaign(name=f"Intelligence API {suffix}")
        session.add(campaign)
        session.flush()
        lead = Lead(
            campaign_id=campaign.id,
            business_name=f"Intelligence lead {suffix}",
            website="https://public.example/",
            address=f"{suffix} Road",
        )
        session.add(lead)
        session.commit()
        campaign_id, lead_id = campaign.id, lead.id

    monkeypatch.setattr(
        app_module,
        "audit_site",
        lambda *args, **kwargs: {
            "ok": True,
            "report": "Mocked report",
            "checks": {"HTTPS": "Yes"},
            "score_base": 70,
            "recommendations": "Mocked recommendation",
            "ai_ok": True,
            "ai_error": "",
            "model_used": "groq/mock-model",
        },
    )
    try:
        response = TestClient(app, base_url="http://127.0.0.1").post(
            f"/api/intelligence/lead/{lead_id}/run"
        )

        assert response.status_code == 200
        assert response.json()["model_used"] == "groq/mock-model"
        with Session() as session:
            updated_lead = session.get(Lead, lead_id)
            assert updated_lead.pain_points == "Mocked report"
            assert updated_lead.recommendations == "Mocked recommendation"
    finally:
        with Session() as session:
            from backend.email.email_models import EmailLog, EmailQueue
            from backend.core.db import IntelligenceReport

            session.query(EmailLog).filter_by(lead_id=lead_id).delete(
                synchronize_session=False
            )
            session.query(EmailQueue).filter_by(lead_id=lead_id).delete(
                synchronize_session=False
            )
            session.query(IntelligenceReport).filter_by(lead_id=lead_id).delete(
                synchronize_session=False
            )
            session.query(Lead).filter_by(id=lead_id).delete(
                synchronize_session=False
            )
            session.query(Campaign).filter_by(id=campaign_id).delete(
                synchronize_session=False
            )
            session.commit()
