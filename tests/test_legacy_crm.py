"""Unit tests for legacy CRM audit, recovery, and P.IVA deduplication."""

import json
from pathlib import Path

from go_organic_gtm.db import init_db, upsert_companies
from go_organic_gtm.ingest.legacy_crm import merge_legacy_crm


def test_legacy_crm_merge_and_recovery(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = init_db(db_path)
    upsert_companies(conn, [{
        "piva": "00000000001",
        "company_name": "EXISTING ANAC S.R.L.",
        "region": "Lazio",
        "source": "anac_soa_v2",
    }])
    conn.close()

    master = tmp_path / "master.json"
    master.write_text(json.dumps([
        ["Account_ID", "Company_Name", "City", "Province", "Revenue_EUR", "ATECO_Code", "Sector_Code", "Website_Corporate", "Company_Email", "Company_Phone"],
        ["RM-0001", "Existing Anac Srl", "Roma", "RM", "€2,000,000", "43.22", "S1_HVAC_Service", "https://existing.example.invalid", "info@existing.example.invalid", "06 1111111"],
    ]), encoding="utf-8")

    archive = tmp_path / "archive.csv"
    archive.write_text(
        "Account_ID,P_IVA,Legal_Status\n"
        "RM-0001,00000000001,Active\n"
        "RM-0002,00000000002,Active_No_Site\n"
        "RM-0003,00000000003,In_Liquidazione\n",
        encoding="utf-8",
    )

    discard = tmp_path / "discard.csv"
    discard.write_text(
        "Account_ID,Company_Name,City,Province,Revenue_EUR,ATECO_Code,P_IVA,Discard_Reason\n"
        'RM-0002,Recoverable B2B Srl,Roma,RM,"€1,800,000",43.22,00000000002,Missing_Website_B2B_Sector_Needs_Enrich\n'
        'RM-0003,Dead Liquidated Srl,Roma,RM,"€2,000,000",43.22,00000000003,Missing_Website_B2B_Sector_Needs_Enrich\n'
        'RM-0004,Global Corp SpA,Roma,RM,"€99,000,000",43.22,00000000004,Corporate_HQ_Lock (Multinational)\n',
        encoding="utf-8",
    )

    summary = merge_legacy_crm(master_json=master, archive_csv=archive, discard_csv=discard, db_path=db_path)
    assert summary["total_companies_in_db_after_merge"] == 2
    assert summary["stats"]["master_merged_into_existing_anac"] == 1
    assert summary["stats"]["discard_recovered_inserted"] == 1
    assert summary["stats"]["discard_permanently_rejected"] == 2
