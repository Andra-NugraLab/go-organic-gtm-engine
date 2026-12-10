"""Unit tests for deterministic Italian website resolver & P.IVA homonym guard."""

from go_organic_gtm.enrich.website_resolver import (
    generate_domain_candidates,
    is_directory_domain,
    verify_html_against_company,
)


def test_generate_domain_candidates():
    cands = generate_domain_candidates("TERMOTEST IMPIANTI S.R.L.")
    assert "termotestimpianti.it" in cands
    assert "termotestimpiantisrl.it" in cands
    assert "termotest-impianti.it" in cands


def test_directory_domain_filter():
    assert is_directory_domain("www.reportaziende.it") is True
    assert is_directory_domain("ufficiocamerale.it") is True
    assert is_directory_domain("termotest.it") is False


def test_piva_verification_and_homonym_rejection():
    html_match = "<html><footer><p>TermoTest Srl - P.IVA 01234567890</p></footer></html>"
    assert verify_html_against_company(html_match, "01234567890", "TERMOTEST S.R.L.") == "PIVA_VERIFIED"

    html_wrong = "<html><title>TermoTest Srl</title><footer><p>P.IVA 99999999999</p></footer></html>"
    assert verify_html_against_company(html_wrong, "01234567890", "TERMOTEST S.R.L.") == "PIVA_MISMATCH"

    html_title = "<html><title>TermoTest Impianti Industriali</title><body>Contattaci</body></html>"
    assert verify_html_against_company(html_title, "01234567890", "TERMOTEST S.R.L.") == "CANDIDATE_NAME_MATCH"
