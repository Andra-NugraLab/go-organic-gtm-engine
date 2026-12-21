"""Unit tests for Italian B2B Decision Maker PDF/HTML extractor."""

import io

from pypdf import PdfWriter

from go_organic_gtm.db import init_db, upsert_companies, upsert_decision_makers
from go_organic_gtm.enrich.dm_extractor import (
    extract_dms_from_text,
    extract_text_from_pdf_bytes,
    html_to_structured_text,
    is_valid_person_name,
    role_priority,
)
from go_organic_gtm.sync.supabase_sync import load_sqlite_decision_makers


def test_role_before_and_name_before_role_extraction():
    sample = """
    POLITICA PER LA QUALITA' ISO 9001:2015
    PEC info@pec.it L'Amministratore Unico: Ing. MARIO ROSSI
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
    assert "@pec.it" not in str(by_name["Mario Rossi"]["evidence_snippet"])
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
    assert is_valid_person_name("Alpha Group") is False
    assert is_valid_person_name("Mario Con") is False
    assert is_valid_person_name("Iis Cert") is False
    assert is_valid_person_name("Siderurgica Alfa") is False
    assert is_valid_person_name("Ance Alfa") is False
    assert is_valid_person_name("Md Telco") is False
    assert is_valid_person_name("Mario Consigliere") is False
    assert is_valid_person_name("Rspp Ing") is False
    assert is_valid_person_name("Farmacia Alfa") is False
    assert is_valid_person_name("Resp Amministrativo") is False
    assert is_valid_person_name("Iqnet Partners") is False
    assert is_valid_person_name("Vice Segretario") is False
    assert is_valid_person_name("Alfa Del Geom") is False
    assert is_valid_person_name("Alfa Energy") is False
    assert is_valid_person_name("Chi Siamo") is False
    assert is_valid_person_name("Università Di Esempio") is False
    assert is_valid_person_name("Professore Ordinario") is False
    assert is_valid_person_name("Site Di Esempio") is False
    assert is_valid_person_name("Il Profumo Della Vita") is False
    assert is_valid_person_name("Pro Tempore") is False
    assert is_valid_person_name("Alfa Service") is False
    assert is_valid_person_name("Since May") is False
    assert is_valid_person_name("Membro Cda") is False
    assert is_valid_person_name("Easy Lift") is False
    assert is_valid_person_name("Pizzeria Alfa") is False
    assert is_valid_person_name("Account Senior") is False
    assert is_valid_person_name("Rivedi Consenso") is False
    assert is_valid_person_name("Certificate Of Registration") is False
    assert is_valid_person_name("Rome Branch") is False
    assert is_valid_person_name("Il Sole") is False
    assert is_valid_person_name("Best Company") is False
    assert is_valid_person_name("Geschaftsfuhrer Gmbh") is False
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


def test_official_soa_attestato_block_extraction_and_footer_exclusion():
    soa_pdf_text = """
    ATTESTAZIONE DI QUALIFICAZIONE ALLA ESECUZIONE DI LAVORI PUBBLICI
    Rappresentanti legali:
    Direttori tecnici:
    Titolo nome e cognome Codice Fiscale
     MARCO MASCIA MScMRC70A01H501Z
    Titolo nome e cognome Codice Fiscale
    Arch. DANIELE SPADACENTA SPDDNL75B02F205X
    Ing. ANTONIO RUGGERI RGGNTN80C03L219Y
    Categorie e classifiche di qualificazione
    Il Legale Rappresentante timbro della SOA Il Direttore Tecnico
    LAURA CAPUTO FABIO FERRILLO
    """.replace("MScMRC70A01H501Z", "MSCMRC70A01H501Z")

    dms = extract_dms_from_text(
        soa_pdf_text,
        piva="00000000001",
        domain="termotest.example.invalid",
        source_type="GOVERNANCE_PDF",
        source_url="https://termotest.example.invalid/soa.pdf",
    )
    by_name = {d["full_name"]: d for d in dms}
    assert "Marco Mascia" in by_name
    assert by_name["Marco Mascia"]["role_title"] == "Legale Rappresentante"
    assert by_name["Marco Mascia"]["source_type"] == "SOA_ATTESTATO_PDF"
    assert "MSCMRC70A01H501Z" not in str(by_name["Marco Mascia"]["evidence_snippet"])
    assert "Daniele Spadacenta" in by_name
    assert by_name["Daniele Spadacenta"]["role_title"] == "Direttore Tecnico"
    assert "Laura Caputo" not in by_name


def test_lowercase_prose_and_certifier_signatures_rejected():
    text = """
    La societa, nella persona del suo Amministratore Delegato, si pone come obiettivo la qualita.
    Il Presidente e Direttore Generale Lorenzo Orsenigo ICMQ S.p.A.
    Urbano Strada Direttore Generale di Apave Certification Italia
    Calin Moldovean Presidente, Business Assurance Intertek Italia S.p.A.
    Terry Boboige, Presidente Perry Johnson Registrars, Inc. (PJR)
    habitant morbi tristique Alex Demo CEO Demo Corp
    Scadenza 2029-05-28 Alex Signatory Managing Director The use and the validity of this certificate
    Walter White Chief Executive Officer Sarah Jhinson Product Manager
    Quality Italia S.r.l. Amministratore Unico Alex Certifier
    Alex Demo CEO, Saw.com
    Jordan Example CEO, MediaOptions.com
    Alex Architect CEO Maiko Architecture
    Alex Dummy Ceo Industry's standard dummy text
    Brish Jhonson CEO Demo Template
    Amtivo.ie Certificate Director Alex Signatory
    """
    dms = extract_dms_from_text(
        text,
        piva="00000000001",
        domain="termotest.example.invalid",
        source_type="GOVERNANCE_PDF",
        source_url="https://termotest.example.invalid/iso.pdf",
    )
    assert dms == []


def test_marketing_sales_digital_html_extraction_and_priority():
    raw_html = """
    <html><body>
      <div><h3>Laura Esposito</h3><p>Marketing Director</p></div>
      <li><span>Marco Ferri</span> - <span>Head of Digital</span></li>
      <p>Direttore Commerciale: Andrea Gallo</p>
      <p>CMO: Matteo Conti</p>
      <p>Marketing Director: Digital Strategy</p>
      <p>Head of Marketing: Social Media</p>
      <p>Sales Director: Area Italia</p>
    </body></html>
    """
    dms = extract_dms_from_text(
        html_to_structured_text(raw_html),
        piva="00000000001",
        domain="termotest.example.invalid",
        source_type="CORPORATE_HTML",
        source_url="https://termotest.example.invalid/team",
    )
    by_name = {d["full_name"]: d for d in dms}
    assert set(by_name.keys()) == {"Laura Esposito", "Marco Ferri", "Andrea Gallo", "Matteo Conti"}
    assert by_name["Matteo Conti"]["role_priority"] == 92
    assert by_name["Laura Esposito"]["role_priority"] == 90
    assert by_name["Andrea Gallo"]["role_priority"] == 85
    assert by_name["Marco Ferri"]["role_priority"] == 82
    assert role_priority("Direttore Tecnico") == 65
