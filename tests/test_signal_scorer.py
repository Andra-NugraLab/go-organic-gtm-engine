"""Unit tests for reverse-engineered Claygent validator and weighted scorer."""

import pytest
from pydantic import ValidationError

from go_organic_gtm.enrich.signal_scorer import ClaySignalRecord, score_account_signals


def test_clay_signal_record_accepts_clean_italian():
    rec = ClaySignalRecord(
        icp_fit_flag="MID_B2B_FIT",
        fit_reason="Fornitore italiano di impianti HVAC industriali per stabilimenti produttivi.",
        signal_code="AI_SEARCH_SCHEMA_GAP",
        signal_summary="Pagine servizi prive di markup strutturato",
        evidence_date="EVERGREEN_SITE_STATE",
        signal_source_url="https://termotest.example.invalid/servizi",
        why_now="Quando i responsabili di stabilimento cercano manutenzione HVAC industriale su Google o tramite assistenti AI, rendere chiari i servizi aiuta a farsi trovare.",
    )
    assert rec.icp_fit_flag == "MID_B2B_FIT"


@pytest.mark.parametrize("bad_why_now", [
    "Ottimizzare il catalogo SKU su Google aiuta le vendite B2B.",
    "Aggiungere JSON-LD alle pagine prodotto aumenta la visibilità.",
    "Migliorare la visibilità — soprattutto su Google — porta nuovi lead.",
])
def test_clay_signal_record_rejects_banned_tokens(bad_why_now: str):
    with pytest.raises(ValidationError):
        ClaySignalRecord(
            icp_fit_flag="MID_B2B_FIT",
            fit_reason="Fornitore italiano di impianti HVAC industriali.",
            signal_code="AI_SEARCH_SCHEMA_GAP",
            signal_summary="Gap visibilità tecnica",
            evidence_date="EVERGREEN_SITE_STATE",
            signal_source_url="https://termotest.example.invalid/",
            why_now=bad_why_now,
        )


def test_weighted_signal_score():
    score = score_account_signals(
        has_schema_jsonld=False,
        blocks_ai_crawlers=True,
        running_google_ads=True,
        running_meta_ads=False,
        incumbent_agency="Web Studio",
        has_tier1_commercial_email=True,
        has_governance_pdf=True,
        high_revenue_or_soa_tier=True,
    )
    assert score == 100
