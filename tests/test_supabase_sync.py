"""Unit tests for Supabase PostgreSQL upsert SQL builder."""

import os

from go_organic_gtm.db import init_db, upsert_site_signals
from go_organic_gtm.env import load_local_env
from go_organic_gtm.sync.supabase_sync import build_upsert_sql, load_sqlite_site_signals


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
    assert os.environ.pop("TEST_GTM_KEY_ONLY", None) == "dummy_val"
