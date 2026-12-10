"""Official Italian Government PMI Innovative open-data ingester (startup.registroimprese.it)."""

from __future__ import annotations

import argparse
import csv
import io
import json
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

TARGET_ATECO_PREFIXES: dict[str, str] = {}
for _cluster, _meta in ATECO_2025_CLUSTERS.items():
    for _code in list(_meta["ateco_2025"]) + list(_meta["ateco_2007_legacy"]):
        TARGET_ATECO_PREFIXES[str(_code)] = _cluster


def try_download_pmi_zip(dest_dir: Path) -> Path | None:
    """Attempt polite cookie-session download of official PMI Innovative ZIP (no WAF bypass)."""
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


def match_ateco_cluster(ateco: str) -> str:
    clean = (ateco or "").strip()
    for prefix, cluster in TARGET_ATECO_PREFIXES.items():
        if clean.startswith(prefix):
            return cluster
    return ""


def parse_pmi_innovative(input_path: Path, filter_target_ateco: bool = True) -> tuple[list[dict[str, object]], dict[str, object]]:
    raw_bytes = input_path.read_bytes()
    if input_path.suffix.lower() == ".zip" or raw_bytes[:2] == b"PK":
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
        csv_name = next((n for n in zf.namelist() if n.lower().endswith(".csv")), zf.namelist()[0])
        text = zf.read(csv_name).decode("utf-8-sig", errors="replace")
    else:
        text = raw_bytes.decode("utf-8-sig", errors="replace")

    first_line = text.splitlines()[0] if text else ""
    delim = ";" if first_line.count(";") >= first_line.count(",") else ","

    records: list[dict[str, object]] = []
    cluster_counts: Counter[str] = Counter()
    total_rows = 0

    for row in csv.DictReader(io.StringIO(text), delimiter=delim):
        total_rows += 1
        norm_row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        piva = normalize_piva(
            norm_row.get("codice fiscale")
            or norm_row.get("p.iva")
            or norm_row.get("partita iva")
            or norm_row.get("cf")
            or ""
        )
        if not piva:
            continue
        ateco = norm_row.get("codice ateco") or norm_row.get("ateco") or ""
        cluster = match_ateco_cluster(ateco)
        if filter_target_ateco and not cluster:
            continue

        name = norm_row.get("denominazione") or norm_row.get("ragione sociale") or ""
        legal_form, is_cons = classify_legal_form(name)
        if is_cons:
            continue
        prov = (norm_row.get("provincia") or norm_row.get("pv") or "").upper()
        prov_code = f"IT-{prov}" if len(prov) == 2 else ""
        web = norm_row.get("sito web") or norm_row.get("website") or ""
        if web and not web.lower().startswith(("http://", "https://")):
            web = "https://" + web
        dom = clean_domain(web)

        cluster_counts[cluster or "OTHER_PMI"] += 1
        records.append(
            {
                "piva": piva,
                "company_name": name,
                "legal_form": legal_form,
                "is_consortium": False,
                "province_code": prov_code,
                "province_name": prov,
                "region": PROVINCE_TO_REGION.get(prov_code, "Other"),
                "sector_cluster": cluster or "S5_Tech_Engineering",
                "ateco_2025": ateco,
                "website_url": web,
                "domain": dom,
                "website_resolution_status": "PMI_OPEN_DATA" if web else "PENDING",
                "source": "pmi_innovative_gov",
            }
        )

    return records, {
        "total_rows_read": total_rows,
        "matched_companies": len(records),
        "by_cluster": dict(cluster_counts),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest Italian Government PMI Innovative open data.")
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--input-file", default="", help="Optional local pminnovative.zip or .csv path")
    args = parser.parse_args()

    src = Path(args.input_file) if args.input_file else try_download_pmi_zip(Path(args.data_dir) / "raw" / "pmi_innovative")
    if not src or not src.exists():
        summary = {
            "status": "MANUAL_DOWNLOAD_REQUIRED",
            "reason": "startup.registroimprese.it gated automated download (no WAF bypass attempted). Download pminnovative.zip manually in browser and rerun with --input-file.",
            "manual_url": PMI_INDEX_URL,
            "db_upserted_rows": 0,
        }
    else:
        records, summary = parse_pmi_innovative(src)
        conn = init_db(Path(args.db))
        written = upsert_companies(conn, records)
        conn.close()
        summary["status"] = "INGESTED"
        summary["db_upserted_rows"] = written

    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
