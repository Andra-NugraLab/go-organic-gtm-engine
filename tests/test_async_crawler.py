"""Unit tests for async Italian B2B site crawler pure extraction functions."""

from go_organic_gtm.db import init_db, upsert_companies
from go_organic_gtm.enrich.async_crawler import (
    classify_phone_type,
    decode_cf_email,
    extract_all_emails,
    extract_governance_pdfs,
    extract_italian_phones,
    extract_pivas_from_html,
    extract_site_signals,
    persist_crawl_results,
    pick_best_email,
)


def _encode_cf(email: str, key: int = 0x2A) -> str:
    return f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in email)


def test_email_extraction_and_pec_blocking():
    cf_hex = _encode_cf("commerciale@termotest.it")
    html = f"""
    <html>
      <head>
        <script type="application/ld+json">{{"@type": "Organization", "email": "vendite@termotest.it"}}</script>
      </head>
      <body>
        <a data-cfemail="{cf_hex}">email</a>
        <p>PEC: termotest@pec.it | Legal: info@legalmail.it | Placeholder: your@company.com</p>
        <p>Write to info [at] termotest [dot] it</p>
      </body>
    </html>
    """
    emails = extract_all_emails(html)
    assert "commerciale@termotest.it" in emails
    assert "vendite@termotest.it" in emails
    assert "info@termotest.it" in emails
    assert all("pec" not in e and "legalmail" not in e for e in emails)


def test_piva_and_phone_filtering():
    html = """
    <footer>
      <p>P.IVA 01234567890 - Tel: +39 06 54221481 - Cell: +39 347 1234567</p>
    </footer>
    """
    pivas = extract_pivas_from_html(html)
    assert pivas == ["01234567890"]
    phones = extract_italian_phones(html, exclude_pivas=set(pivas))
    assert any("06 54221481" in p for p in phones)
    assert any("347 1234567" in p for p in phones)
    assert all("01234567890" not in p for p in phones)


def test_site_signals_and_governance_pdfs():
    html = """
    <html>
      <head><script src="https://www.googletagmanager.com/gtag/js?id=AW-12345"></script></head>
      <body>
        <a href="/docs/attestato-soa-2026.pdf">Attestato SOA</a>
        <a href="/docs/brochure.pdf">Brochure</a>
        <footer>Realizzato da <a href="https://agenziaesempio.it">Agenzia Esempio</a></footer>
      </body>
    </html>
    """
    robots = "User-agent: GPTBot\nDisallow: /\n"
    signals = extract_site_signals(html, robots, "termotest.it")
    assert signals["has_schema_jsonld"] is False
    assert signals["blocks_ai_crawlers"] is True
    assert signals["running_google_ads"] is True
    assert signals["incumbent_agency"] == "Agenzia Esempio"

    pdfs = extract_governance_pdfs(html, "https://termotest.it/")
    assert pdfs == ["https://termotest.it/docs/attestato-soa-2026.pdf"]


def test_spaced_piva_best_email_phone_type_and_db_persistence(tmp_path):
    assert extract_pivas_from_html("<footer>P.I.: IT 0123 456 7890</footer>") == ["01234567890"]
    assert pick_best_email(["info@other.it", "info@termotest.it", "vendite@termotest.it"], "termotest.it") == "vendite@termotest.it"
    assert classify_phone_type(["+39 02 1234567", "+39 347 1234567"]) == "Mobile+Landline"
    assert classify_phone_type(["+39 347 1234567"]) == "Mobile"
    assert classify_phone_type(["06 54221481"]) == "Landline"

    conn = init_db(tmp_path / "test.db")
    upsert_companies(conn, [{
        "piva": "00000000001",
        "company_name": "TERMOTEST S.R.L.",
        "website_url": "https://termotest.it",
        "domain": "termotest.it",
        "company_email": "",
        "company_phone": "",
        "source": "anac_soa_v2",
    }])
    stats = persist_crawl_results(conn, [{
        "piva": "00000000001",
        "domain": "termotest.it",
        "reachable": True,
        "http_status": 200,
        "piva_footer_match": True,
        "has_schema_jsonld": False,
        "blocks_ai_crawlers": False,
        "running_google_ads": True,
        "running_meta_ads": False,
        "incumbent_agency": "",
        "pdfs": ["https://termotest.it/soa.pdf"],
        "linkedin": [],
        "emails": ["vendite@termotest.it"],
        "phones": ["+39 02 1234567"],
        "best_email": "vendite@termotest.it",
        "best_phone": "+39 02 1234567",
        "phone_type": "Landline",
        "signal_score": 55,
    }])
    assert stats == {"site_signals_upserted": 1, "companies_enriched": 1}
    row = conn.execute("SELECT company_email, company_phone, phone_type FROM companies WHERE piva='00000000001'").fetchone()
    assert row == ("vendite@termotest.it", "+39 02 1234567", "Landline")
    conn.close()
