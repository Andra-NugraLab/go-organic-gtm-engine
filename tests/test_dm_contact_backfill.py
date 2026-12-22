"""Unit tests for Migration 006 DM contact fields, PEC blocking, non-destructive upsert & zero-cost backfill."""

import json
import sqlite3

import pytest

from go_organic_gtm.db import (
    init_db,
    sanitize_dm_email,
    upsert_companies,
    upsert_decision_makers,
    upsert_site_signals,
)
from go_organic_gtm.enrich.dm_contact_backfill import run_dm_contact_backfill


@pytest.mark.parametrize("bad_email", [
    "mario@pec.it",
    "amministrazione@pec-elexitalia.it",
    "capiluppilorenzo@infopec.cassaedile.it",
    "dir@legalmail.it",
    "info@postecert.it",
    "test@arubapec.it",
    "a@gigapec.it",
    "b@lamiapec.it",
    "dpo@gpdp.it",
    "not-an-email",
    "bad space@example.invalid",
])
def test_sanitize_dm_email_blocks_pec_and_invalid(bad_email: str):
    assert sanitize_dm_email(bad_email) == ""


def test_init_db_idempotent_migration_on_legacy_schema(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE companies (
            piva TEXT PRIMARY KEY,
            company_name TEXT NOT NULL,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE decision_makers (
            dm_key TEXT PRIMARY KEY,
            piva TEXT NOT NULL,
            domain TEXT,
            full_name TEXT NOT NULL,
            role_title TEXT NOT NULL,
            role_priority INTEGER NOT NULL DEFAULT 0,
            source_type TEXT NOT NULL,
            source_url TEXT NOT NULL,
            evidence_snippet TEXT,
            extracted_at TEXT NOT NULL
        );
    """)
    conn.close()

    migrated = init_db(db_path)
    c_cols = {r[1] for r in migrated.execute("PRAGMA table_info(companies)").fetchall()}
    dm_cols = {r[1] for r in migrated.execute("PRAGMA table_info(decision_makers)").fetchall()}
    assert {"email_verification_status", "email_verified_at"} <= c_cols
    assert {
        "dm_email", "dm_phone", "dm_linkedin_url",
        "email_verification_status", "email_verified_at", "contact_source",
    } <= dm_cols
    migrated.close()


def test_non_destructive_upsert_and_pec_blocking(tmp_path):
    conn = init_db(tmp_path / "dm.db")
    upsert_decision_makers(conn, [{
        "dm_key": "00000000001::mario rossi",
        "piva": "00000000001",
        "domain": "alfa.example.invalid",
        "full_name": "Mario Rossi",
        "role_title": "CEO",
        "role_priority": 95,
        "source_type": "MONID_OUTBOUND_LINKEDIN",
        "source_url": "https://www.linkedin.com/in/mario-rossi",
        "dm_email": "mario.rossi@alfa.example.invalid",
        "dm_phone": "+39 02 1234567",
        "dm_linkedin_url": "https://www.linkedin.com/in/mario-rossi",
        "email_verification_status": "VALID",
        "email_verified_at": "2026-11-18T00:00:00+00:00",
        "contact_source": "EMAILABLE_TRACK_B",
    }])

    # Subsequent dm_extractor re-run sends empty contact fields + UNVERIFIED
    upsert_decision_makers(conn, [{
        "dm_key": "00000000001::mario rossi",
        "piva": "00000000001",
        "domain": "alfa.example.invalid",
        "full_name": "Mario Rossi",
        "role_title": "Amministratore Unico",
        "role_priority": 100,
        "source_type": "SOA_ATTESTATO_PDF",
        "source_url": "https://alfa.example.invalid/soa.pdf",
        "dm_email": "mario@pec.it",  # must be blocked & not overwrite
        "dm_phone": "",
        "dm_linkedin_url": "",
        "email_verification_status": "UNVERIFIED",
        "email_verified_at": "",
        "contact_source": "",
    }])

    row = conn.execute(
        "SELECT dm_email, dm_phone, dm_linkedin_url, email_verification_status, email_verified_at, contact_source FROM decision_makers"
    ).fetchone()
    assert row == (
        "mario.rossi@alfa.example.invalid",
        "+39 02 1234567",
        "https://www.linkedin.com/in/mario-rossi",
        "VALID",
        "2026-11-18T00:00:00+00:00",
        "EMAILABLE_TRACK_B",
    )
    conn.close()


def test_dm_contact_backfill_all_four_passes(tmp_path):
    conn = init_db(tmp_path / "bf.db")
    upsert_companies(conn, [
        {
            "piva": "00000000001",
            "company_name": "ALFA S.R.L.",
            "website_url": "https://alfa.example.invalid",
            "domain": "alfa.example.invalid",
            "company_email": "info@alfa.example.invalid",
            "website_resolution_status": "LEGACY_VERIFIED",
            "source": "legacy",
        },
        {
            "piva": "00000000002",
            "company_name": "BETA S.R.L.",
            "website_url": "https://beta.example.invalid",
            "domain": "beta.example.invalid",
            "website_resolution_status": "PIVA_VERIFIED",
            "source": "anac_soa_v2",
        },
    ])
    upsert_decision_makers(conn, [
        {
            "dm_key": "00000000002::luigi verdi",
            "piva": "00000000002",
            "domain": "beta.example.invalid",
            "full_name": "Luigi Verdi",
            "role_title": "Sales Manager",
            "role_priority": 85,
            "source_type": "MONID_OUTBOUND_GROWTH",
            "source_url": "https://www.linkedin.com/in/luigi-verdi",
        },
    ])
    upsert_site_signals(conn, [{
        "domain": "beta.example.invalid",
        "piva": "00000000002",
        "reachable": True,
        "emails_found": json.dumps([
            "l.verdi@beta.example.invalid",
            "l.verdi@infopec.cassaedile.it",
            "l.verdi@external.example.invalid",
        ]),
    }])

    snap_path = tmp_path / "snap.json"
    snap_path.write_text(json.dumps([
        ["Account_ID", "Website_Corporate", "DM_Name", "DM_Title_Verified", "DM_LinkedIn", "DM_Email"],
        ["RM-0001", "https://alfa.example.invalid/", "Giulia Bianchi", "CEO", "https://www.linkedin.com/in/giulia-bianchi", "g.bianchi@alfa.example.invalid"],
    ]), encoding="utf-8")

    em_path = tmp_path / "emailable.json"
    em_path.write_text(json.dumps({
        "summary": {"asOf": "2026-11-18"},
        "accounts": [
            {
                "Target_Domain": "alfa.example.invalid",
                "DM_Name": "Giulia Bianchi",
                "Status": "VERIFIED_DELIVERABLE",
                "Verified_DM_Email": "g.bianchi@alfa.example.invalid",
            },
            {
                "Target_Domain": "alfa.example.invalid",
                "DM_Name": "Other",
                "Status": "CATCH_ALL",
                "Catch_All_Sample": "info@alfa.example.invalid",
            },
        ],
    }), encoding="utf-8")

    summary = run_dm_contact_backfill(
        conn,
        legacy_snapshot_path=snap_path,
        emailable_json_path=em_path,
        dry_run=False,
    )
    assert summary["pass1_source_url_linkedin_copied"] == 1
    assert summary["pass2_legacy_new_dms_inserted"] == 1
    assert summary["pass3_emailable_dm_valid"] == 1
    assert summary["pass3_emailable_company_catch_all"] == 1
    assert summary["pass4_site_signals_dm_emails_matched"] == 1

    alfa_dm = conn.execute(
        "SELECT dm_email, dm_linkedin_url, email_verification_status, email_verified_at FROM decision_makers WHERE piva='00000000001'"
    ).fetchone()
    assert alfa_dm == (
        "g.bianchi@alfa.example.invalid",
        "https://www.linkedin.com/in/giulia-bianchi",
        "VALID",
        "2026-11-18T00:00:00+00:00",
    )
    beta_dm = conn.execute(
        "SELECT dm_email, dm_linkedin_url, email_verification_status, contact_source FROM decision_makers WHERE piva='00000000002'"
    ).fetchone()
    assert beta_dm == (
        "l.verdi@beta.example.invalid",
        "https://www.linkedin.com/in/luigi-verdi",
        "UNVERIFIED",
        "MONID_OUTBOUND_GROWTH",
    )
    alfa_comp = conn.execute(
        "SELECT email_verification_status FROM companies WHERE piva='00000000001'"
    ).fetchone()
    assert alfa_comp[0] == "CATCH_ALL"
    conn.close()
