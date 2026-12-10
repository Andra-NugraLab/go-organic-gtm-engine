"""Unit tests for Italian B2B Decision Maker PDF/HTML extractor."""

import io

from pypdf import PdfWriter

from go_organic_gtm.db import init_db, upsert_companies, upsert_decision_makers
from go_organic_gtm.enrich.dm_extractor import (
    extract_dms_from_text,
    extract_text_from_pdf_bytes,
    is_valid_person_name,
)
from go_organic_gtm.sync.supabase_sync import load_sqlite_decision_makers


def test_role_before_and_name_before_role_extraction():
    sample = """
    POLITICA PER LA QUALITA' ISO 9001:2015
    L'Amministratore Unico: Ing. MARIO ROSSI
    Dott.ssa Giulia Bianchi - Amministratore Delegato
    Legale Rappresentante: LUCA DE SANTIS
    """
    dms = extract_dms_from_text(
        sample,
        piva="00000000001",
        domain="termotest.example.invalid",
        source_type="GOVERNANCE_PDF",
        source_url="https://termotest.example.invalid/iso9001.pdf",
    )
    by_name = {d["full_name"]: d for d in dms}
    assert "Mario Rossi" in by_name
    assert by_name["Mario Rossi"]["role_title"] == "Amministratore Unico"
    assert "Giulia Bianchi" in by_name
    assert by_name["Giulia Bianchi"]["role_title"] == "Amministratore Delegato"
    assert "Luca De Santis" in by_name
    assert by_name["Luca De Santis"]["role_title"] == "Legale Rappresentante"
    # Highest priority role sorted first
    assert dms[0]["full_name"] == "Giulia Bianchi"


def test_false_positive_heading_rejection_and_dedup():
    junk = """
    Amministratore Unico: POLITICA QUALITA
    Direzione Generale: SISTEMA DI GESTIONE
    Titolare: TRATTAMENTO DATI PERSONALI
    Legale Rappresentante: TERMOTEST S.R.L.
    Legale Rappresentante: Ing. Marco Verdi
    Amministratore Delegato: Marco Verdi
    """
    dms = extract_dms_from_text(
        junk,
        piva="00000000001",
        domain="termotest.example.invalid",
        source_type="GOVERNANCE_PDF",
        source_url="https://termotest.example.invalid/231.pdf",
    )
    assert len(dms) == 1
    assert dms[0]["full_name"] == "Marco Verdi"
    assert dms[0]["role_title"] == "Amministratore Delegato"
    assert dms[0]["role_priority"] == 100
    assert is_valid_person_name("Politica Qualita") is False
    assert is_valid_person_name("Mario Rossi") is True


def test_pdf_bytes_parsing_and_corrupt_graceful_fallback():
    # Minimal valid PDF generated in memory
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    assert extract_text_from_pdf_bytes(buf.getvalue()) == ""
    # Corrupt bytes must never raise
    assert extract_text_from_pdf_bytes(b"not-a-pdf-at-all") == ""


def test_sqlite_dm_upsert_and_only_verified_sync_filter(tmp_path):
    db_path = tmp_path / "dm_test.db"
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
    upsert_decision_makers(conn, [
        {
            "dm_key": "00000000001::mario rossi",
            "piva": "00000000001",
            "domain": "verified.example.invalid",
            "full_name": "Mario Rossi",
            "role_title": "Amministratore Unico",
            "role_priority": 95,
            "source_type": "GOVERNANCE_PDF",
            "source_url": "https://verified.example.invalid/soa.pdf",
        },
        {
            "dm_key": "00000000002::luigi neri",
            "piva": "00000000002",
            "domain": "cand.example.invalid",
            "full_name": "Luigi Neri",
            "role_title": "Direttore Tecnico",
            "role_priority": 65,
            "source_type": "GOVERNANCE_PDF",
            "source_url": "https://cand.example.invalid/soa.pdf",
        },
    ])
    conn.close()

    verified_dms = load_sqlite_decision_makers(db_path, only_verified=True)
    assert [d["full_name"] for d in verified_dms] == ["Mario Rossi"]
