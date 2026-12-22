"""Unit tests for Supabase PostgreSQL upsert SQL builder."""

import os

import pytest

from go_organic_gtm.db import (
    init_db,
    upsert_account_sales_intelligence,
    upsert_account_scores,
    upsert_companies,
    upsert_decision_makers,
    upsert_linkedin_company_profiles,
    upsert_site_signals,
)
from go_organic_gtm.env import load_local_env
from go_organic_gtm.sync.supabase_sync import (
    COMPANY_COLS,
    DECISION_MAKER_COLS,
    build_upsert_sql,
    load_sqlite_account_intel,
    load_sqlite_account_scores,
    load_sqlite_companies,
    load_sqlite_decision_makers,
    load_sqlite_linkedin_profiles,
    load_sqlite_site_signals,
)


def test_build_upsert_sql_escaping_and_booleans():
    rows = [
        {
            "piva": "00000000001",
            "company_name": "SOCIETA' TERMOTEST S.R.L.",
            "legal_form": "S.R.L.",
            "is_consortium": False,
            "province_code": "IT-MI",
            "province_name": "MILANO",
            "region": "Lombardia",
            "sector_cluster": "S1_HVAC_MEP",
            "ateco_2025": "43.22",
            "soa_categories": "OG11",
            "max_soa_classifica": "IV",
            "estimated_min_eur": 2582000,
            "website_url": "https://termotest.example.invalid",
            "domain": "termotest.example.invalid",
            "company_email": "info@termotest.example.invalid",
            "company_phone": "+39 02 1234567",
            "phone_type": "Landline",
            "website_resolution_status": "PIVA_VERIFIED",
            "website_match_confidence": "TIER1_SLUG_PIVA",
            "source": "anac_soa_v2",
            "created_at": "2026-12-10T00:00:00+00:00",
            "updated_at": "2026-12-10T00:00:00+00:00",
        }
    ]
    sql = build_upsert_sql(rows)
    assert "SOCIETA'' TERMOTEST S.R.L." in sql
    assert ", FALSE, " in sql
    assert "ON CONFLICT (piva) DO UPDATE SET" in sql


def test_load_sqlite_site_signals_and_env_loader(tmp_path):
    db_path = tmp_path / "sync.db"
    conn = init_db(db_path)
    upsert_site_signals(conn, [{
        "domain": "termotest.example.invalid",
        "piva": "",
        "reachable": True,
        "http_status": 200,
        "piva_footer_match": False,
        "has_schema_jsonld": True,
        "blocks_ai_crawlers": False,
        "running_google_ads": False,
        "running_meta_ads": False,
        "incumbent_agency": "",
        "governance_pdf_urls": "[]",
        "linkedin_urls": "[]",
        "emails_found": "[]",
        "phones_found": "[]",
        "signal_score": 25,
    }])
    conn.close()
    rows = load_sqlite_site_signals(db_path)
    assert len(rows) == 1
    assert rows[0]["reachable"] is True
    assert rows[0]["piva"] is None

    env_file = tmp_path / ".env"
    env_file.write_text('# comment\nTEST_GTM_KEY_ONLY="dummy_val"\n', encoding="utf-8")
    os.environ.pop("TEST_GTM_KEY_ONLY", None)
    keys = load_local_env(extra_paths=(env_file,))
    assert "TEST_GTM_KEY_ONLY" in keys
    assert os.environ["TEST_GTM_KEY_ONLY"] == "dummy_val"

    prod_env = tmp_path / ".env.prod"
    prod_env.write_text('TEST_GTM_KEY_ONLY="prod_val"\n', encoding="utf-8")
    keys_prod = load_local_env(env_file=prod_env, override=True)
    assert "TEST_GTM_KEY_ONLY" in keys_prod
    assert os.environ.pop("TEST_GTM_KEY_ONLY", None) == "prod_val"

    with pytest.raises(FileNotFoundError):
        load_local_env(env_file=tmp_path / ".env.missing", override=True)


def test_only_verified_filter_for_prod_promotion(tmp_path):
    db_path = tmp_path / "prod_gate.db"
    conn = init_db(db_path)
    upsert_companies(conn, [
        {
            "piva": "00000000001",
            "company_name": "VERIFIED S.R.L.",
            "website_url": "https://verified.example.invalid",
            "domain": "verified.example.invalid",
            "website_resolution_status": "PIVA_VERIFIED",
            "source": "anac_soa_v2",
        },
        {
            "piva": "00000000002",
            "company_name": "UNVERIFIED S.R.L.",
            "website_url": "https://cand.example.invalid",
            "domain": "cand.example.invalid",
            "website_resolution_status": "CANDIDATE_NAME_MATCH",
            "source": "anac_soa_v2",
        },
    ])
    upsert_site_signals(conn, [
        {"domain": "verified.example.invalid", "piva": "00000000001", "reachable": True, "signal_score": 40},
        {"domain": "cand.example.invalid", "piva": "00000000002", "reachable": True, "signal_score": 20},
    ])
    conn.close()

    verified_co = load_sqlite_companies(db_path, only_verified=True)
    verified_sig = load_sqlite_site_signals(db_path, only_verified=True)
    assert [c["piva"] for c in verified_co] == ["00000000001"]
    assert [s["domain"] for s in verified_sig] == ["verified.example.invalid"]


def test_load_sqlite_linkedin_and_scores_only_verified(tmp_path):
    db_path = tmp_path / "li_sc.db"
    conn = init_db(db_path)
    upsert_companies(conn, [
        {
            "piva": "00000000001",
            "company_name": "VERIFIED S.R.L.",
            "website_url": "https://verified.example.invalid",
            "domain": "verified.example.invalid",
            "website_resolution_status": "PIVA_VERIFIED",
            "source": "anac_soa_v2",
        },
        {
            "piva": "00000000002",
            "company_name": "CANDIDATE S.R.L.",
            "website_url": "https://cand.example.invalid",
            "domain": "cand.example.invalid",
            "website_resolution_status": "CANDIDATE_NAME_MATCH",
            "source": "anac_soa_v2",
        },
    ])
    upsert_linkedin_company_profiles(conn, [
        {"domain": "verified.example.invalid", "piva": "00000000001", "slug": "verified", "employee_count": 85},
        {"domain": "cand.example.invalid", "piva": "00000000002", "slug": "cand", "employee_count": 40},
    ])
    upsert_account_scores(conn, [
        {
            "piva": "00000000001",
            "domain": "verified.example.invalid",
            "icp_tier": "TIER_2_MIDMARKET_5M",
            "icp_fit_reason": "S1 | 85 LinkedIn emp",
            "signal_score": 45,
            "priority_score": 55,
            "signal_reasons": "Missing structured data / JSON-LD (+25)",
            "primary_signal_code": "AI_SEARCH_SCHEMA_GAP",
            "recommended_angle": "Improve search and AI answer visibility.",
            "outreach_readiness": "READY_COMPANY_EMAIL_CALL",
        },
        {
            "piva": "00000000002",
            "domain": "cand.example.invalid",
            "icp_tier": "TIER_3_CORE_B2B",
            "icp_fit_reason": "S1 | 40 LinkedIn emp",
            "signal_score": 25,
            "priority_score": 30,
            "signal_reasons": "Missing structured data / JSON-LD (+25)",
            "primary_signal_code": "AI_SEARCH_SCHEMA_GAP",
            "recommended_angle": "Improve search and AI answer visibility.",
            "outreach_readiness": "NEEDS_ENRICHMENT",
        },
    ])
    conn.close()

    li_ver = load_sqlite_linkedin_profiles(db_path, only_verified=True)
    sc_ver = load_sqlite_account_scores(db_path, only_verified=True)
    assert [r["domain"] for r in li_ver] == ["verified.example.invalid"]
    assert li_ver[0]["employee_count"] == 85
    assert [r["piva"] for r in sc_ver] == ["00000000001"]
    assert sc_ver[0]["priority_score"] == 55


def test_load_sqlite_account_intel_only_verified(tmp_path):
    db_path = tmp_path / "intel_sync.db"
    conn = init_db(db_path)
    upsert_companies(conn, [
        {
            "piva": "00000000001",
            "company_name": "VERIFIED S.R.L.",
            "website_url": "https://verified.example.invalid",
            "domain": "verified.example.invalid",
            "website_resolution_status": "PIVA_VERIFIED",
            "source": "anac_soa_v2",
        },
        {
            "piva": "00000000002",
            "company_name": "CANDIDATE S.R.L.",
            "website_url": "https://cand.example.invalid",
            "domain": "cand.example.invalid",
            "website_resolution_status": "CANDIDATE_NAME_MATCH",
            "source": "anac_soa_v2",
        },
    ])
    upsert_account_sales_intelligence(conn, [
        {
            "piva": "00000000001",
            "domain": "verified.example.invalid",
            "icp_fit_flag": "MID_B2B_FIT",
            "fit_reason": "Verified Italian B2B industrial manufacturer.",
            "signal_code": "COMMERCIAL_MOMENTUM",
            "signal_summary": "HIRING_SALES: Cercasi Sales Manager",
            "evidence_date": "2026-12-21",
            "signal_source_url": "https://verified.example.invalid/lavora-con-noi",
            "why_now": "Sta potenziando la rete commerciale per nuovi clienti B2B.",
            "momentum_type": "HIRING_SALES",
            "momentum_summary": "Live careers page: Sales Manager",
            "momentum_source_url": "https://verified.example.invalid/lavora-con-noi",
            "published_at": "",
            "observed_at": "2026-12-21T16:00:00+00:00",
            "is_fresh_12m": True,
            "intel_source": "WEBSITE_CAREERS",
        },
        {
            "piva": "00000000002",
            "domain": "cand.example.invalid",
            "icp_fit_flag": "MID_B2B_FIT",
            "fit_reason": "Candidate unverified company.",
            "signal_code": "AI_SEARCH_SCHEMA_GAP",
            "signal_summary": "Evergreen site state.",
            "evidence_date": "EVERGREEN_SITE_STATE",
            "signal_source_url": "https://cand.example.invalid/",
            "why_now": "Migliorare la visibilita organica aiuta ad intercettare buyer.",
            "is_fresh_12m": False,
        },
    ])
    conn.close()

    rows = load_sqlite_account_intel(db_path, only_verified=True)
    assert [r["piva"] for r in rows] == ["00000000001"]
    assert rows[0]["is_fresh_12m"] is True


def test_load_sqlite_dm_contact_fields_and_nullable_verified_at(tmp_path):
    assert "email_verification_status" in COMPANY_COLS
    assert "email_verified_at" in COMPANY_COLS
    assert {"dm_email", "dm_phone", "dm_linkedin_url", "email_verification_status", "email_verified_at", "contact_source"} <= set(DECISION_MAKER_COLS)

    db_path = tmp_path / "dm_sync.db"
    conn = init_db(db_path)
    upsert_companies(conn, [{
        "piva": "00000000001",
        "company_name": "VERIFIED S.R.L.",
        "website_url": "https://verified.example.invalid",
        "domain": "verified.example.invalid",
        "website_resolution_status": "PIVA_VERIFIED",
        "email_verification_status": "CATCH_ALL",
        "email_verified_at": "",
        "source": "anac_soa_v2",
    }])
    upsert_decision_makers(conn, [{
        "dm_key": "00000000001::mario rossi",
        "piva": "00000000001",
        "domain": "verified.example.invalid",
        "full_name": "Mario Rossi",
        "role_title": "CEO",
        "role_priority": 95,
        "source_type": "MONID_OUTBOUND_LINKEDIN",
        "source_url": "https://www.linkedin.com/in/mario-rossi",
        "dm_email": "mario@verified.example.invalid",
        "dm_phone": "+39 02 1234567",
        "dm_linkedin_url": "https://www.linkedin.com/in/mario-rossi",
        "email_verification_status": "VALID",
        "email_verified_at": "2026-11-18T00:00:00+00:00",
        "contact_source": "EMAILABLE_TRACK_B",
    }])
    conn.close()

    comps = load_sqlite_companies(db_path, only_verified=True)
    assert comps[0]["email_verification_status"] == "CATCH_ALL"
    assert comps[0]["email_verified_at"] is None
    dms = load_sqlite_decision_makers(db_path, only_verified=True)
    assert dms[0]["dm_email"] == "mario@verified.example.invalid"
    assert dms[0]["email_verification_status"] == "VALID"
    assert dms[0]["email_verified_at"] == "2026-11-18T00:00:00+00:00"
    assert dms[0]["contact_source"] == "EMAILABLE_TRACK_B"
