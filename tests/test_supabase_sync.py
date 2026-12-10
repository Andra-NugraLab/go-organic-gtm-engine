"""Unit tests for Supabase PostgreSQL upsert SQL builder."""

from go_organic_gtm.sync.supabase_sync import build_upsert_sql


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
