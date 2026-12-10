"""Unit tests for ANAC Attestazioni SOA v2 ingester using synthetic CSVs."""

from pathlib import Path

from go_organic_gtm.ingest.anac_soa import (
    classify_legal_form,
    normalize_piva,
    parse_and_filter_anac_soa,
)


def test_normalize_piva():
    assert normalize_piva("04606430587") == "04606430587"
    assert normalize_piva("4606430587") == "04606430587"
    assert normalize_piva("IT-04606430587") == "04606430587"
    assert normalize_piva("12345") == ""


def test_classify_legal_form():
    assert classify_legal_form("TERMOTEST ITALIA S.R.L.") == ("S.R.L.", False)
    assert classify_legal_form("IMPIANTI NORD S.P.A.") == ("S.P.A.", False)
    assert classify_legal_form("CONSORZIO STABILE TEST") == ("CONSORTIUM_OR_COOP", True)


def test_parse_and_filter_anac_soa(tmp_path: Path):
    att = tmp_path / "attestato_CKAN.csv"
    cat = tmp_path / "categorie_rilasciate_CKAN.csv"

    att.write_text(
        "\ufeff_idAttestazione;ATA_impresa_codiceFiscale;ATA_impresa_denominazione;ATA_provincia_codice;ATA_provincia_nome;ATA_attestato_stato;ATA_attestato_dataScadenzaValiditaQuinquennale\n"
        "id1;00000000001;TERMOTEST S.R.L.;IT-MI;MILANO;IN_CORSO;2028-06-01\n"
        "id2;00000000001;TERMOTEST S.R.L.;IT-MI;MILANO;IN_CORSO;2028-06-01\n"
        "id3;00000000002;EXPIRED IMPIANTI S.R.L.;IT-RM;ROMA;SCADUTO_5_ANNI;2020-01-01\n"
        "id4;00000000003;CONSORZIO STABILE DEMO;IT-BO;BOLOGNA;IN_CORSO;2028-01-01\n"
        "id5;00000000004;MICRO CLIMA S.R.L.;IT-PD;PADOVA;IN_CORSO;2028-01-01\n",
        encoding="utf-8",
    )
    cat.write_text(
        "\ufeff_idAttestazione;ATCR_categoria;ATCR_classifica\n"
        "id1;OG11;III-BIS\n"
        "id2;OS28;V\n"
        "id3;OG11;VI\n"
        "id4;OG11;V\n"
        "id5;OS28;II\n",
        encoding="utf-8",
    )

    companies, summary = parse_and_filter_anac_soa(
        att, cat, min_classifica="III-BIS", exclude_consortia=True, today_iso="2026-12-10"
    )
    assert len(companies) == 1
    rec = companies[0]
    assert rec["piva"] == "00000000001"
    assert rec["region"] == "Lombardia"
    assert rec["soa_categories"] == "OG11;OS28"
    assert rec["max_soa_classifica"] == "V"
    assert rec["estimated_min_eur"] == 5_165_000
    assert summary["qualified_unique_companies"] == 1
