"""Unit tests for reverse-engineered Claygent validator and weighted scorer."""

import pytest
from pydantic import ValidationError

from go_organic_gtm.db import init_db, upsert_account_scores
from go_organic_gtm.enrich.signal_scorer import (
    BANNED_WHY_NOW_TOKENS,
    ClaySignalRecord,
    explain_account_signals,
    score_account_signals,
)


def test_clay_signal_record_accepts_clean_italian():
    rec = ClaySignalRecord(
        icp_fit_flag="MID_B2B_FIT",
        fit_reason="Fornitore italiano di impianti HVAC industriali per stabilimenti produttivi.",
        signal_code="AI_SEARCH_SCHEMA_GAP",
        signal_summary="Pagine servizi prive di markup strutturato",
        evidence_date="EVERGREEN_SITE_STATE",
        signal_source_url="https://termotest.example.invalid/servizi",
        why_now="Quando i responsabili di stabilimento cercano manutenzione HVAC industriale su Google o tramite assistenti AI, rendere chiari i servizi aiuta a farsi trovare.",
    )
    assert rec.icp_fit_flag == "MID_B2B_FIT"


@pytest.mark.parametrize("bad_why_now", [
    "Ottimizzare il catalogo SKU su Google aiuta le vendite B2B.",
    "Aggiungere JSON-LD alle pagine prodotto aumenta la visibilità.",
    "Migliorare la visibilità — soprattutto su Google — porta nuovi lead.",
])
def test_clay_signal_record_rejects_banned_tokens(bad_why_now: str):
    with pytest.raises(ValidationError):
        ClaySignalRecord(
            icp_fit_flag="MID_B2B_FIT",
            fit_reason="Fornitore italiano di impianti HVAC industriali.",
            signal_code="AI_SEARCH_SCHEMA_GAP",
            signal_summary="Gap visibilità tecnica",
            evidence_date="EVERGREEN_SITE_STATE",
            signal_source_url="https://termotest.example.invalid/",
            why_now=bad_why_now,
        )


def test_weighted_signal_score():
    score = score_account_signals(
        has_schema_jsonld=False,
        blocks_ai_crawlers=True,
        running_google_ads=True,
        running_meta_ads=False,
        incumbent_agency="Web Studio",
        has_tier1_commercial_email=True,
        has_governance_pdf=True,
        high_revenue_or_soa_tier=True,
    )
    assert score == 100


def test_explain_account_signals_tiers_and_copy_guardrails(tmp_path):
    # Tier 1: AI crawler blocked + paid ads + missing schema + personal LI DM
    r1 = explain_account_signals(
        {
            "piva": "00000000001",
            "domain": "alfa.example.invalid",
            "sector_cluster": "S2_Catalog_Wholesale",
            "region": "Lombardia",
            "estimated_min_eur": 12_000_000,
            "max_soa_classifica": "VII",
            "company_email": "commerciale@alfa.example.invalid",
            "company_phone": "+39 02 1111111",
        },
        site_signal={
            "reachable": 1,
            "has_schema_jsonld": 0,
            "blocks_ai_crawlers": 1,
            "running_google_ads": 1,
            "running_meta_ads": 0,
            "incumbent_agency": "Studio Web",
            "emails_found": '["commerciale@alfa.example.invalid"]',
            "governance_pdf_urls": '["https://alfa.example.invalid/iso.pdf"]',
            "linkedin_urls": '["https://www.linkedin.com/company/alfa"]',
        },
        linkedin_profile={"employee_count": 120, "company_size": "51-200", "linkedin_url": "https://www.linkedin.com/company/alfa"},
        decision_makers=[{"role_title": "CEO", "source_url": "https://www.linkedin.com/in/mario-rossi"}],
    )
    assert r1["icp_tier"] == "TIER_1_MIDMARKET_10M"
    assert r1["primary_signal_code"] == "AI_CRAWLER_BLOCKED"
    assert r1["outreach_readiness"] == "READY_MULTI_CHANNEL"
    assert r1["signal_score"] == 100
    assert r1["priority_score"] == 100
    assert "Blocks AI crawlers" in str(r1["signal_reasons"])
    assert "commerciale@" not in str(r1["signal_reasons"])

    # Tier 2: schema gap via 60 LinkedIn emp
    r2 = explain_account_signals(
        {"piva": "00000000002", "domain": "beta.example.invalid", "estimated_min_eur": 2_000_000, "company_email": "info@beta.example.invalid"},
        site_signal={"reachable": 1, "has_schema_jsonld": 0, "blocks_ai_crawlers": 0, "running_google_ads": 0, "running_meta_ads": 0},
        linkedin_profile={"employee_count": 60},
        decision_makers=[{"role_title": "Direttore Commerciale", "source_url": "https://beta.example.invalid/team"}],
    )
    assert r2["icp_tier"] == "TIER_2_MIDMARKET_5M"
    assert r2["primary_signal_code"] == "AI_SEARCH_SCHEMA_GAP"
    assert r2["outreach_readiness"] == "READY_NAMED_DM_EMAIL"

    # Unreachable site
    r3 = explain_account_signals({"piva": "00000000003", "domain": "down.example.invalid", "estimated_min_eur": 0})
    assert r3["icp_tier"] == "TIER_4_SMB_OR_UNKNOWN"
    assert r3["primary_signal_code"] == "SITE_UNREACHABLE"
    assert r3["signal_score"] == 0
    assert r3["outreach_readiness"] == "NEEDS_ENRICHMENT"
    assert "not yet crawled" in str(r3["signal_reasons"])

    for rec in (r1, r2, r3):
        angle_low = str(rec["recommended_angle"]).lower()
        for tok in BANNED_WHY_NOW_TOKENS:
            assert tok not in angle_low

    # SQLite roundtrip
    db_path = tmp_path / "scores.db"
    conn = init_db(db_path)
    assert upsert_account_scores(conn, [r1, r2, r3]) == 3
    assert conn.execute("SELECT COUNT(*) FROM account_scores").fetchone()[0] == 3
    conn.close()


def test_explain_account_signals_integrates_fresh_momentum():
    rec = explain_account_signals(
        {
            "piva": "00000000009",
            "domain": "mom.example.invalid",
            "sector_cluster": "S3_Machinery_Spec",
            "estimated_min_eur": 10_000_000,
            "company_email": "info@mom.example.invalid",
        },
        site_signal={"reachable": 1, "has_schema_jsonld": 0, "blocks_ai_crawlers": 0},
        linkedin_profile={"employee_count": 80},
        decision_makers=[{"role_title": "Marketing Manager", "source_url": "https://www.linkedin.com/in/test"}],
        sales_intel={
            "icp_fit_flag": "MID_B2B_FIT",
            "why_now": "Sta potenziando il team marketing per espandere i contatti B2B.",
            "momentum_type": "HIRING_MARKETING_GROWTH",
            "momentum_summary": "Live careers page: Digital Marketing Manager",
            "published_at": "",
            "observed_at": "2026-12-21T16:00:00+00:00",
            "is_fresh_12m": True,
        },
    )
    assert "FRESH_MOMENTUM" not in rec["missing_enrichment"]
    assert "CLAYGENT_7_FIELD" not in rec["missing_enrichment"]
    assert "MOMENTUM_HIRING_MARKETING_GROWTH" in rec["signal_tags"]
    assert "Fresh momentum HIRING_MARKETING_GROWTH" in str(rec["signal_reasons"])
    base = explain_account_signals(
        {
            "piva": "00000000009",
            "domain": "mom.example.invalid",
            "sector_cluster": "S3_Machinery_Spec",
            "estimated_min_eur": 10_000_000,
            "company_email": "info@mom.example.invalid",
        },
        site_signal={"reachable": 1, "has_schema_jsonld": 0, "blocks_ai_crawlers": 0},
        linkedin_profile={"employee_count": 80},
        decision_makers=[{"role_title": "Marketing Manager", "source_url": "https://www.linkedin.com/in/test"}],
    )
    assert int(rec["priority_score"]) == min(100, int(base["priority_score"]) + 5)
