"""Unit tests for deterministic Italian website resolver & P.IVA homonym guard."""

import asyncio

from go_organic_gtm.enrich.website_resolver import (
    SerperBudget,
    generate_domain_candidates,
    is_directory_domain,
    is_parked_or_blocked_domain,
    pick_piva_subpages,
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
    assert is_directory_domain("unae.it") is True
    assert is_directory_domain("biometec.unict.it") is True
    assert is_directory_domain("ingenio-web.it") is True
    assert is_directory_domain("xrayfinance.it") is True
    assert is_directory_domain("buildings.com") is True
    assert is_directory_domain("topaziende.quotidiano.net") is True
    assert is_directory_domain("registroaziende.it") is True
    assert is_directory_domain("ee-partner.com") is True
    assert is_directory_domain("albocamerale.camcom.it") is True
    assert is_directory_domain("termotest.it") is False


def test_piva_verification_and_homonym_rejection():
    html_match = "<html><footer><p>TermoTest Srl - P.IVA 01234567890</p></footer></html>"
    assert verify_html_against_company(html_match, "01234567890", "TERMOTEST S.R.L.") == "PIVA_VERIFIED"

    html_wrong = "<html><title>TermoTest Srl</title><footer><p>P.IVA 99999999999</p></footer></html>"
    assert verify_html_against_company(html_wrong, "01234567890", "TERMOTEST S.R.L.") == "PIVA_MISMATCH"

    html_title = "<html><title>TermoTest Impianti Industriali</title><body>Contattaci S.r.l.</body></html>"
    assert verify_html_against_company(html_title, "01234567890", "TERMOTEST S.R.L.", final_url="https://termotest.it") == "CANDIDATE_NAME_MATCH"


def test_parking_foreign_and_generic_rejection():
    assert is_parked_or_blocked_domain("parking.nidoma.com") is True
    assert is_parked_or_blocked_domain("domains.atom.com") is True
    assert is_parked_or_blocked_domain("opensea.io") is True
    assert is_parked_or_blocked_domain("trevisotoday.it") is True
    assert is_parked_or_blocked_domain("ecologia.provincia.example.it") is True
    assert is_parked_or_blocked_domain("comune.roma.it") is True
    assert is_parked_or_blocked_domain("old.comune.esempio.le.it") is True
    assert is_parked_or_blocked_domain("ance.esempio.it") is True
    assert is_parked_or_blocked_domain("confindustria.vicenza.it") is True
    assert is_parked_or_blocked_domain("ancealessandria.it") is True
    assert is_parked_or_blocked_domain("termotest.it") is False

    parked_html = "<html><title>Azeta Srl</title><body>This domain is for sale - Buy this domain</body></html>"
    assert verify_html_against_company(parked_html, "01234567890", "AZETA S.R.L.", final_url="https://azetasrl.it") == "NO_MATCH"

    us_html = "<html><title>Bruno Independent Living Aids</title><body>Stairlifts in Wisconsin USA</body></html>"
    assert verify_html_against_company(us_html, "01234567890", "BRUNO S.R.L.", final_url="https://www.bruno.com") == "NO_MATCH"

    generic_html = "<html><title>Costruzioni Edili</title><body>Contatti Italia</body></html>"
    assert verify_html_against_company(generic_html, "01234567890", "C.N. COSTRUZIONI EDILI S.R.L.", final_url="https://www.costruzioniedili.it") == "NO_MATCH"


def test_piva_subpage_priority_and_serper_budget():
    html = """
    <html><body>
      <a href="/azienda">Azienda</a>
      <a href="/contatti">Contatti</a>
      <a href="/privacy-policy">Privacy</a>
    </body></html>
    """
    subs = pick_piva_subpages(html, "https://termotest.it/", "termotest.it", limit=2)
    assert subs[0].endswith("/privacy-policy")
    assert subs[1].endswith("/contatti")

    async def _check_budget():
        b = SerperBudget(2)
        return [await b.acquire(), await b.acquire(), await b.acquire()], b.used

    acquired, used = asyncio.run(_check_budget())
    assert acquired == [True, True, False]
    assert used == 2
