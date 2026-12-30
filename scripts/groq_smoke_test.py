"""Verify Groq connectivity and LeadPilot's four structured AI schemas.

Run from the repository root with:
    python -m scripts.groq_smoke_test

This script reads GROQ_API_KEY and optional GROQ_MODEL from the environment.
It does not load .env or provider configuration and sends only synthetic data.
It generates a draft but never sends email.
"""

from __future__ import annotations

import os
import sys


def main() -> int:
    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        print("GROQ_API_KEY is required; no API request was made.", file=sys.stderr)
        return 2

    try:
        from groq import Groq

        from backend.ai.groq_client import (
            DEFAULT_GROQ_MODEL,
            analyze_lead_intelligence,
            classify_reply,
            generate_email_draft_structured,
            generate_followup_copy,
        )
        from backend.ai.output_schemas import (
            EmailDraftOutput,
            FollowUpRecommendationOutput,
            LeadIntelligenceOutput,
            ReplyClassificationOutput,
        )
    except ImportError as exc:
        print(f"Required Groq/LeadPilot dependency unavailable: {exc.name}", file=sys.stderr)
        return 2

    model = os.environ.get("GROQ_MODEL", "").strip() or DEFAULT_GROQ_MODEL
    try:
        client = Groq(api_key=api_key, timeout=30, max_retries=0)
    except Exception as exc:
        print(f"Could not initialize Groq client: {type(exc).__name__}", file=sys.stderr)
        return 1

    def invoke(system: str, prompt: str) -> tuple[bool, str]:
        try:
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.3,
            )
        except Exception as exc:
            return False, f"Groq request failed: {type(exc).__name__}"

        if not response.choices:
            return False, "Groq returned no completion choices."
        content = (response.choices[0].message.content or "").strip()
        if not content:
            return False, "Groq returned an empty response."
        return True, content

    business_name = "Maple & Morrow Test Bakery"
    website = "https://bakery-demo.example.test"
    synthetic_facts = (
        "Page title: Present\n"
        "Meta description: Missing\n"
        "Mobile viewport: Missing\n"
        "HTTPS: Yes"
    )

    cases = (
        (
            "intelligence",
            LeadIntelligenceOutput,
            lambda: analyze_lead_intelligence(
                business_name,
                "Bakery",
                website,
                synthetic_facts,
                invoker=invoke,
            ),
        ),
        (
            "email draft",
            EmailDraftOutput,
            lambda: generate_email_draft_structured(
                business_name,
                "Bakery",
                website,
                "Meta description: Missing\nMobile viewport: Missing",
                "Review the bakery demo site's search and mobile experience.",
                invoker=invoke,
            ),
        ),
        (
            "reply classification",
            ReplyClassificationOutput,
            lambda: classify_reply(
                "Re: Website review",
                "owner@bakery-demo.example.test",
                "Could you send a short overview? We are open to a meeting.",
                invoker=invoke,
            ),
        ),
        (
            "follow-up",
            FollowUpRecommendationOutput,
            lambda: generate_followup_copy(
                business_name,
                "A thought on your demo site",
                1,
                3,
                invoker=invoke,
                conversation_history=(
                    "OUTBOUND | Subject: A thought on your demo site\n"
                    "We noticed the demo site's mobile viewport is missing."
                ),
            ),
        ),
    )

    for label, expected_schema, run_case in cases:
        ok, parsed, error = run_case()
        if not ok or not isinstance(parsed, expected_schema):
            detail = error or f"Expected {expected_schema.__name__}."
            print(f"FAIL {label}: {detail}", file=sys.stderr)
            return 1
        print(f"PASS {label}: validated {expected_schema.__name__}")

    print("Groq smoke test passed. Only synthetic inputs were used; no email was sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
