"""Official Italian Government PMI Innovative open-data ingester (startup.registroimprese.it)."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import zipfile
from collections import Counter
from pathlib import Path

import httpx

from go_organic_gtm.config import ATECO_2025_CLUSTERS, PROVINCE_TO_REGION
from go_organic_gtm.db import init_db, upsert_companies
from go_organic_gtm.enrich.async_crawler import clean_domain
from go_organic_gtm.ingest.anac_soa import classify_legal_form, normalize_piva

PMI_INDEX_URL = "https://startup.registroimprese.it/isin/static/pminnovative/index.html"
PMI_ZIP_URL = "https://startup.registroimprese.it/isin/report?fileId=pminnovative.zip"

# InfoCamere PMI Innovative statutory revenue bands ("classe val.prod.")
PMI_VAL_PROD_RANK: dict[str, int] = {
    "A": 1,
    "B": 2,
    "C": 3,
    "D": 4,
    "E": 5,
    "F": 6,
    "G": 7,
    "H": 8,
}

PMI_VAL_PROD_EUR: dict[str, int] = {
    "A": 0,
    "B": 100_000,
    "C": 500_000,
    "D": 1_000_000,
    "E": 2_000_000,
    "F": 5_000_000,
    "G": 10_000_000,
    "H": 50_000_000,
}

# Dot-stripped ATECO 2025 & legacy 2007 prefixes -> Go/Organic cluster
TARGET_ATECO_PREFIXES: list[tuple[str, str]] = []
for _cluster, _meta in ATECO_2025_CLUSTERS.items():
    for _code in list(_meta["ateco_2025"]) + list(_meta["ateco_2007_legacy"]):
        _digits = re.sub(r"[^0-9]", "", str(_code))
        if _digits:
            TARGET_ATECO_PREFIXES.append((_digits, _cluster))
# Match longest prefix first
TARGET_ATECO_PREFIXES.sort(key=lambda x: -len(x[0]))


def try_download_pmi_zip(dest_dir: Path) -> Path | None:
    """Attempt polite cookie-session download of official PMI Innovative ZIP (no WAF/CAPTCHA bypass)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_zip = dest_dir / "pminnovative.zip"
    if out_zip.exists() and out_zip.stat().st_size > 2048:
        return out_zip

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/zip,*/*",
    }
    try:
        with httpx.Client(headers=headers, timeout=20.0, follow_redirects=True) as client:
            client.get(PMI_INDEX_URL)
            resp = client.get(PMI_ZIP_URL, headers={"Referer": PMI_INDEX_URL})
            if resp.status_code == 200 and resp.content[:2] == b"PK":
                out_zip.write_bytes(resp.content)
                return out_zip
    except Exception:
        return None
    return None


def decode_csv_bytes(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def detect_delimiter(header_line: str) -> str:
    counts = {d: header_line.count(d) for d in ("|", ";", ",")}
    return max(counts, key=lambda d: counts[d])


def match_ateco_cluster(ateco: str) -> str:
    digits = re.sub(r"[^0-9]", "", (ateco or "").strip())
    if not digits:
        return ""
    for prefix, cluster in TARGET_ATECO_PREFIXES:
        if digits.startswith(prefix):
            return cluster
    return ""


def parse_pmi_innovative(
    input_path: Path,
    filter_target_ateco: bool = True,
    min_val_prod: str = "D",
) -> tuple[list[dict[str, object]], dict[str, object]]:
    raw_bytes = input_path.read_bytes()
    if input_path.suffix.lower() == ".zip" or raw_bytes[:2] == b"PK":
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
        csv_name = next((n for n in zf.namelist() if n.lower().endswith(".csv")), zf.namelist()[0])
        text = decode_csv_bytes(zf.read(csv_name))
    else:
        text = decode_csv_bytes(raw_bytes)

    first_line = text.splitlines()[0] if text else ""
    delim = detect_delimiter(first_line)
    min_rank = PMI_VAL_PROD_RANK.get(min_val_prod.upper(), 1)

    records: list[dict[str, object]] = []
    seen_pivas: set[str] = set()
    cluster_counts: Counter[str] = Counter()
    val_prod_counts: Counter[str] = Counter()
    region_counts: Counter[str] = Counter()
    total_rows = 0
    with_website = 0

    for row in csv.DictReader(io.StringIO(text), delimiter=delim):
        total_rows += 1
        nr = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k and k.strip()}
        piva = normalize_piva(
            nr.get("codice fiscale")
            or nr.get("p.iva")
            or nr.get("partita iva")
            or nr.get("cf")
            or ""
        )
        if not piva or piva in seen_pivas:
            continue

        ateco = nr.get("ateco 2025") or nr.get("codice ateco") or nr.get("ateco") or ""
        cluster = match_ateco_cluster(ateco)
        if filter_target_ateco and not cluster:
            continue

        val_prod = (nr.get("classe val.prod.") or "").upper()
        if PMI_VAL_PROD_RANK.get(val_prod, 0) < min_rank:
            continue

        name = nr.get("denominazione") or nr.get("ragione sociale") or ""
        nat_giur = (nr.get("nat.giuridica") or "").upper()
        legal_form, is_cons = classify_legal_form(name)
        if is_cons or "COOPERATIV" in nat_giur or "CONSORZ" in nat_giur:
            continue

        seen_pivas.add(piva)
        prov = (nr.get("pv") or nr.get("provincia") or "").upper()
        prov_code = f"IT-{prov}" if len(prov) == 2 else ""
        region = PROVINCE_TO_REGION.get(prov_code, nr.get("regione") or "Other")

        web = nr.get("sito internet") or nr.get("sito web") or nr.get("website") or ""
        if web and not web.lower().startswith(("http://", "https://")):
            web = "https://" + web
        dom = clean_domain(web)
        if web:
            with_website += 1

        cluster_counts[cluster or "OTHER_PMI"] += 1
        val_prod_counts[val_prod] += 1
        region_counts[region] += 1

        records.append(
            {
                "piva": piva,
                "company_name": name,
                "legal_form": legal_form,
                "is_consortium": False,
                "province_code": prov_code,
                "province_name": nr.get("comune") or prov,
                "region": region,
                "sector_cluster": cluster or "S5_Tech_Engineering",
                "ateco_2025": ateco,
                "estimated_min_eur": PMI_VAL_PROD_EUR.get(val_prod, 0),
                "website_url": web,
                "domain": dom,
                "website_resolution_status": "PMI_OPEN_DATA" if web else "PENDING",
                "website_match_confidence": "OFFICIAL_INFOCAMERE" if web else "",
                "source": "pmi_innovative_gov",
            }
        )

    return records, {
        "total_rows_read": total_rows,
        "min_val_prod": min_val_prod.upper(),
        "matched_companies": len(records),
        "with_website": with_website,
        "by_cluster": dict(cluster_counts),
        "by_val_prod": dict(val_prod_counts),
        "by_region_top10": dict(region_counts.most_common(10)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest Italian Government PMI Innovative open data.")
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--input-file", default="", help="Optional local pminnovative.zip or .csv path")
    parser.add_argument("--min-val-prod", default="D", help="Minimum InfoCamere classe val.prod. (default D >= EUR 1M)")
    args = parser.parse_args()

    src = Path(args.input_file) if args.input_file else try_download_pmi_zip(Path(args.data_dir) / "raw" / "pmi_innovative")
    if not src or not src.exists():
        summary = {
            "status": "MANUAL_DOWNLOAD_REQUIRED",
            "reason": "startup.registroimprese.it requires reCAPTCHA + email form (no WAF/CAPTCHA bypass attempted). Download pminnovative.zip manually and rerun with --input-file.",
            "manual_url": PMI_INDEX_URL,
            "db_upserted_rows": 0,
        }
    else:
        records, summary = parse_pmi_innovative(src, filter_target_ateco=True, min_val_prod=args.min_val_prod)
        conn = init_db(Path(args.db))
        existing_pivas = {row[0] for row in conn.execute("SELECT piva FROM companies").fetchall()}
        merged = sum(1 for r in records if r["piva"] in existing_pivas)
        newly_inserted = len(records) - merged
        written = upsert_companies(conn, records)
        total_db = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
        conn.close()
        summary["status"] = "INGESTED"
        summary["already_in_db_merged"] = merged
        summary["newly_inserted"] = newly_inserted
        summary["db_upserted_rows"] = written
        summary["total_companies_in_db"] = total_db

    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
