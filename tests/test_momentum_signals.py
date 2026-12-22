"""Unit tests for Batch E5 Fresh Momentum & Claygent 7-Field Sales Intelligence."""

from datetime import date

from go_organic_gtm.db import init_db, upsert_account_sales_intelligence
from go_organic_gtm.enrich.momentum_signals import (
    classify_momentum_text,
    extract_page_digest,
    is_within_12_months,
    parse_date_to_iso,
    synthesize_claygent_record,
    verify_serper_company_match,
)
from go_organic_gtm.enrich.signal_scorer import BANNED_WHY_NOW_TOKENS, ClaySignalRecord


REF = date(2026, 12, 21)


def test_parse_date_to_iso_and_freshness_gate():
    assert parse_date_to_iso("2026-11-05T10:00:00Z", reference_date=REF) == "2026-11-05"
    assert parse_date_to_iso("14/10/2026", reference_date=REF) == "2026-10-14"
    assert parse_date_to_iso("15 novembre 2026", reference_date=REF) == "2026-11-15"
    assert parse_date_to_iso("Nov 20, 2026", reference_date=REF) == "2026-11-20"
    assert parse_date_to_iso("3 days ago", reference_date=REF) == "2026-12-18"
    assert parse_date_to_iso("2 mesi fa", reference_date=REF) == "2026-10-22"
    assert parse_date_to_iso("1999-05-01", reference_date=REF) == ""
    assert parse_date_to_iso("2028-01-01", reference_date=REF) == ""

    assert is_within_12_months("2026-10-01", reference_date=REF) is True
    assert is_within_12_months("2024-12-01", reference_date=REF) is False
    assert is_within_12_months("", reference_date=REF) is False


def test_classify_momentum_text_positive_and_negative_guards():
    m_type, exc = classify_momentum_text(
        "Posizioni aperte",
        "Ricerchiamo un Digital Marketing Specialist per la sede di Milano.",
        is_careers_page=True,
    )
    assert m_type == "HIRING_MARKETING_GROWTH"
    assert "Marketing Specialist" in exc

    m_sales, _ = classify_momentum_text(
        "Offerta di lavoro",
        "Cerchiamo Area Manager e Sales Engineer per il Nord Italia.",
        is_careers_page=True,
    )
    assert m_sales == "HIRING_SALES"

    # Cookie/privacy boilerplate mentioning marketing must NOT trigger hiring
    m_cookie, _ = classify_momentum_text(
        "Privacy Policy",
        "Acconsento ai cookie di marketing e finalità di marketing diretto. Candidatura spontanea.",
        is_careers_page=True,
    )
    assert m_cookie == "NONE"

    # Historical founding/relocation text must NOT trigger EXPANSION_NEW_SITE
    m_hist, _ = classify_momentum_text(
        "Chi siamo",
        "Azienda fondata nel 1978, trasferita nella nuova sede dal 1995 a Bologna.",
    )
    assert m_hist == "NONE"

    m_exp, _ = classify_momentum_text(
        "Comunicato stampa",
        "TermoTest inaugura il nuovo stabilimento produttivo da 8.000 mq a Verona.",
    )
    assert m_exp == "EXPANSION_NEW_SITE"

    m_ten, _ = classify_momentum_text(
        "Notizia",
        "Alpha Impianti si aggiudica una nuova commessa da 12 milioni per ospedale.",
    )
    assert m_ten == "MAJOR_TENDER_WIN"


def test_extract_page_digest_links_and_dates():
    html = """
    <html>
      <head>
        <title>TermoTest S.r.l. - Impianti HVAC</title>
        <meta name="description" content="Progettazione impianti termici industriali in Lombardia." />
        <script type="application/ld+json">{"datePublished":"2026-10-12"}</script>
      </head>
      <body>
        <h1>Impianti industriali</h1>
        <a href="/lavora-con-noi">Lavora con noi</a>
        <a href="/news/">Notizie</a>
        <a href="https://external.example.invalid/careers">External</a>
        <a href="/brochure.pdf">PDF</a>
        <time datetime="2026-11-02">2 novembre 2026</time>
        <p>Soluzioni termoidrauliche per stabilimenti.</p>
      </body>
    </html>
    """
    dig = extract_page_digest(html, "https://termotest.example.invalid/", reference_date=REF)
    assert "TermoTest" in dig["title"]
    assert "Lombardia" in dig["meta_description"]
    assert dig["careers_urls"] == ["https://termotest.example.invalid/lavora-con-noi"]
    assert dig["news_urls"] == ["https://termotest.example.invalid/news/"]
    assert "2026-11-02" in dig["dates_found"]
    assert "2026-10-12" in dig["dates_found"]


def test_verify_serper_company_match_blocks_noise():
    good = {
        "link": "https://www.ansa.it/lombardia/termotest-nuova-sede",
        "title": "TermoTest S.r.l. inaugura la nuova sede a Milano",
        "snippet": "L'azienda lombarda investe nel nuovo polo industriale.",
    }
    bad_dir = {
        "link": "https://www.ufficiocamerale.it/termotest",
        "title": "TermoTest S.r.l. fatturato e dati camerali",
        "snippet": "Bilancio Milano Italia.",
    }
    assert verify_serper_company_match(good, "TERMOTEST S.R.L.", "termotest.example.invalid") is True
    assert verify_serper_company_match(bad_dir, "TERMOTEST S.R.L.", "termotest.example.invalid") is False


def test_synthesize_claygent_record_and_sqlite_roundtrip(tmp_path):
    account = {
        "piva": "00000000001",
        "company_name": "TERMOTEST S.R.L.",
        "domain": "termotest.example.invalid",
        "region": "Lombardia",
        "sector_cluster": "S1_HVAC_MEP",
        "estimated_min_eur": 10_000_000,
        "employee_count": 120,
        "primary_signal_code": "AI_SEARCH_SCHEMA_GAP",
        "blocks_ai_crawlers": 0,
        "has_schema_jsonld": 0,
    }
    rec = synthesize_claygent_record(
        account,
        homepage_digest={"meta_description": "Impianti HVAC e manutenzione industriale — leader dal 1990"},
        momentum={
            "momentum_type": "HIRING_MARKETING_GROWTH",
            "momentum_summary": "Live careers page: Ricerchiamo Digital Marketing Manager — zona Milano",
            "momentum_source_url": "https://termotest.example.invalid/lavora-con-noi",
            "published_at": "",
            "is_fresh_12m": True,
            "intel_source": "WEBSITE_CAREERS",
        },
        observed_at="2026-12-21T16:30:00+00:00",
        reference_date=REF,
    )
    assert rec["icp_fit_flag"] == "MID_B2B_FIT"
    assert rec["signal_code"] == "COMMERCIAL_MOMENTUM"
    assert rec["evidence_date"] == "2026-12-21"
    for tok in BANNED_WHY_NOW_TOKENS:
        assert tok not in rec["why_now"].lower()

    ClaySignalRecord(
        icp_fit_flag=rec["icp_fit_flag"],
        fit_reason=rec["fit_reason"],
        signal_code=rec["signal_code"],
        signal_summary=rec["signal_summary"],
        evidence_date=rec["evidence_date"],
        signal_source_url=rec["signal_source_url"],
        why_now=rec["why_now"],
    )

    conn = init_db(tmp_path / "intel.db")
    assert upsert_account_sales_intelligence(conn, [rec]) == 1
    row = conn.execute("SELECT momentum_type, is_fresh_12m, observed_at FROM account_sales_intelligence").fetchone()
    assert row == ("HIRING_MARKETING_GROWTH", 1, "2026-12-21T16:30:00+00:00")
    conn.close()


def test_false_positive_regression_guards():
    # UI link text must not trigger EXPANSION_NEW_SITE
    assert classify_momentum_text("Diventa agente", "Accedi al B2B (Apre una nuova scheda)")[0] == "NONE"

    # Technical audio/data capture must not trigger FUNDING_OR_MA
    assert classify_momentum_text("Interfaccia audio", "Sistema di acquisizione di audio da applicazioni")[0] == "NONE"

    # Contact CTA on careers page must not trigger HIRING_SALES
    assert classify_momentum_text(
        "Lavora con noi",
        "Il nostro team tecnico commerciale ti ricontatterà subito. Richiedi un'offerta.",
        is_careers_page=True,
    )[0] == "NONE"

    # Job-board related-search footer must not trigger HIRING_MARKETING_GROWTH
    assert classify_momentum_text(
        "Category Buyer",
        'Offerte di lavoro per "Marketing Manager" nella tua area.',
    )[0] == "NONE"

    # Nav/header/footer menu items must be excluded from careers body_text while links remain
    nav_html = """
    <html><body>
      <nav>
        <a href="/lavora-con-noi">Lavora con noi</a>
        Commerciale Estero Commerciale Italia Marketing e Comunicazione
      </nav>
      <main><p>Posizioni aperte: al momento nessuna selezione attiva.</p></main>
    </body></html>
    """
    dig = extract_page_digest(nav_html, "https://termotest.example.invalid/", reference_date=REF)
    assert dig["careers_urls"] == ["https://termotest.example.invalid/lavora-con-noi"]
    assert "Marketing e Comunicazione" not in dig["body_text"]
    assert classify_momentum_text(dig["title"], dig["body_text"], is_careers_page=True)[0] == "NONE"

    # Serper guards: /persone/, foreign corporate domain, and digest without brand in title
    assert verify_serper_company_match(
        {
            "link": "https://www.padovaoggi.it/persone/valter-giacomini/",
            "title": "Valter Giacomini notizie e video",
            "snippet": "ENGIM apre una nuova sede a Padova.",
        },
        "GIACOMINI S.P.A.",
        "giacomini.it",
    ) is False
    assert verify_serper_company_match(
        {
            "link": "https://montec-gmbh.de/it/servizi/",
            "title": "Servizi Montec",
            "snippet": "Nuova sede in Germania e Italia.",
        },
        "MONTEC S.R.L.",
        "mon-tec.it",
    ) is False
    assert verify_serper_company_match(
        {
            "link": "https://www.monitorimmobiliare.it/notizia/latte-carso/",
            "title": "Latte Carso acquisizione Latteria Montanari",
            "snippet": "Digest news Cepparo Italia S.p.A.",
        },
        "CEPPARO S.P.A.",
        "cepparo.it",
    ) is False

    # Generic credits placeholder must not leak into evergreen why_now or signal_summary
    clean_ev = synthesize_claygent_record(
        {
            "piva": "00000000007",
            "company_name": "TEST CO S.P.A.",
            "domain": "testco.example.invalid",
            "region": "Lombardia",
            "sector_cluster": "S3_Machinery_Spec",
            "estimated_min_eur": 10_000_000,
            "employee_count": 100,
            "primary_signal_code": "BROCHURE_AGENCY_SITE",
            "incumbent_agency": "- Credits",
        },
        homepage_digest={"meta_description": "Macchinari industriali di precisione."},
        momentum={"momentum_type": "NONE", "is_fresh_12m": False, "intel_source": "WEBSITE_ONLY"},
        observed_at="2026-12-21T16:30:00+00:00",
        reference_date=REF,
    )
    assert clean_ev["signal_code"] == "AI_SEARCH_SCHEMA_GAP"
    assert "credit" not in clean_ev["why_now"].lower()
    assert "credit" not in clean_ev["signal_summary"].lower()

    # Batch E5b regression guards: data/candidature acquisition, metaphors, negative tender news, select dropdowns
    assert classify_momentum_text("Media", "Sistemi di acquisizione dati e sensoristica")[0] == "NONE"
    assert classify_momentum_text("Corso", "Acquisizione candidature partecipazione corso")[0] == "NONE"
    assert classify_momentum_text("News", "Una fusione di innovazione e tradizione")[0] == "NONE"
    assert classify_momentum_text("Appalto", "Il Tar Piemonte sospende l'aggiudicazione dell'appalto da 10 milioni")[0] == "NONE"
    sel_html = (
        "<html><body><main><p>Send your CV</p>"
        "<select><option>Business Development Department</option></select>"
        "</main></body></html>"
    )
    sel_dig = extract_page_digest(sel_html, "https://termotest.example.invalid/careers", reference_date=REF)
    assert "Business Development Department" not in sel_dig["body_text"]
    assert classify_momentum_text(sel_dig["title"], sel_dig["body_text"], is_careers_page=True)[0] == "NONE"
