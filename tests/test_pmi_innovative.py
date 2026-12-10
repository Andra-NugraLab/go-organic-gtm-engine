"""Unit tests for InfoCamere PMI Innovative pipe-delimited cp1252 ZIP parser."""

import zipfile
from pathlib import Path

from go_organic_gtm.ingest.pmi_innovative import parse_pmi_innovative


def test_parse_pmi_innovative_zip(tmp_path: Path):
    csv_text = (
        "denominazione|nat.giuridica|codice fiscale |pv|comune|ateco 2025|sito internet|regione|classe val.prod.\n"
        "TERMOINNOV S.R.L.   |SOCIETA' A RESPONSABILITA' LIMITATA|00000000101 |MI|MILANO|282999|www.termoinnov.example.invalid|LOMBARDIA|G\n"
        "CATALOGO NORD S.P.A.|SOCIETA' PER AZIONI|00000000102 |BG|BERGAMO|468420|www.catalogonord.example.invalid|LOMBARDIA|E\n"
        "SOFTWARE APP S.R.L. |SOCIETA' A RESPONSABILITA' LIMITATA|00000000103 |RM|ROMA|621000|www.softapp.example.invalid|LAZIO|F\n"
        "MICRO MECCANICA SRL |SOCIETA' A RESPONSABILITA' LIMITATA|00000000104 |BO|BOLOGNA|256200|www.micro.example.invalid|EMILIA-ROMAGNA|B\n"
        "COOP IMPIANTI       |SOCIETA' COOPERATIVA|00000000105 |PD|PADOVA|432200|www.coop.example.invalid|VENETO|F\n"
    )
    zip_path = tmp_path / "pminnovative.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("pmi_test.csv", csv_text.encode("cp1252"))

    records, summary = parse_pmi_innovative(zip_path, filter_target_ateco=True, min_val_prod="D")
    assert len(records) == 2
    by_piva = {r["piva"]: r for r in records}
    assert by_piva["00000000101"]["sector_cluster"] == "S3_Machinery_OEM"
    assert by_piva["00000000101"]["estimated_min_eur"] == 10_000_000
    assert by_piva["00000000101"]["website_url"] == "https://www.termoinnov.example.invalid"
    assert by_piva["00000000102"]["sector_cluster"] == "S2_Catalog_Wholesale"
    assert summary["with_website"] == 2
