"""Zero-cost official ANAC Attestazioni SOA v2 open-data ingester.

Streams `attestato_CKAN.csv` and `categorie_rilasciate_CKAN.csv` from
`dati.anticorruzione.it`, filters active attestations with target Go/Organic
technical categories and Classifica >= III-BIS (>= EUR 1.5M proxy), deduplicates
by 11-digit Italian P.IVA, and persists to SQLite.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter
from datetime import date
from pathlib import Path

import httpx

from go_organic_gtm.config import (
    ANAC_ATTESTATO_URL,
    ANAC_CATEGORIE_URL,
    CATEGORY_MIN_CLASSIFICA_DEFAULT,
    PROVINCE_TO_REGION,
    SOA_CLASSIFICA_EUR,
    SOA_CLASSIFICA_RANK,
    TARGET_SOA_CATEGORIES,
)
from go_organic_gtm.db import init_db, upsert_companies

INACTIVE_PREFIXES = (
    "SCADUT",
    "SOSTITUIT",
    "DECEDUT",
    "ANNULLAT",
    "SOSPES",
    "REVOCAT",
    "DECADUT",
    "CESSAT",
)


def normalize_piva(raw: str) -> str:
    digits = re.sub(r"\D", "", (raw or "").strip())
    if len(digits) == 10:
        digits = "0" + digits
    return digits if len(digits) == 11 else ""


def classify_legal_form(name: str) -> tuple[str, bool]:
    up = (name or "").upper()
    if any(tok in up for tok in ("CONSORZIO", "CONS.", "R.T.I.", "A.T.I.", "COOPERATIVA", "SOC. COOP", "S.C.A.R.L", "SCARL")):
        return ("CONSORTIUM_OR_COOP", True)
    if re.search(r"\bS\.?\s*P\.?\s*A\.?\b", up):
        return ("S.P.A.", False)
    if re.search(r"\bS\.?\s*R\.?\s*L\.?\s*S?\.?\b", up):
        return ("S.R.L.", False)
    if re.search(r"\bS\.?\s*N\.?\s*C\.?\b|\bS\.?\s*A\.?\s*S\.?\b", up):
        return ("PARTNERSHIP", False)
    return ("OTHER", False)


def is_active_attestation(stato: str, expiry_5y: str, today_iso: str) -> bool:
    st = (stato or "").strip().upper()
    if not st:
        return False
    # In official ANAC Attestazioni SOA v2, "PUBBLICO" is the canonical live/active status.
    if st == "PUBBLICO":
        return True
    if any(st.startswith(p) for p in INACTIVE_PREFIXES) or st in {"ANTEPRIMA", "INVALIDATO", "NULLO", "RILASCIO"}:
        return False
    exp = (expiry_5y or "").strip()[:10]
    if exp and re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp) and exp < today_iso:
        return False
    return True


def download_anac_soa_csvs(dest_dir: Path, force: bool = False) -> tuple[Path, Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    att_path = dest_dir / "attestato_CKAN.csv"
    cat_path = dest_dir / "categorie_rilasciate_CKAN.csv"
    headers = {"User-Agent": "go-organic-gtm-engine/0.1"}

    for url, target in ((ANAC_ATTESTATO_URL, att_path), (ANAC_CATEGORIE_URL, cat_path)):
        if target.exists() and target.stat().st_size > 1024 and not force:
            continue
        tmp = target.with_suffix(".csv.tmp")
        with httpx.Client(timeout=180.0, follow_redirects=True, headers=headers) as client:
            with client.stream("GET", url) as resp:
                resp.raise_for_status()
                with tmp.open("wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=1 << 16):
                        f.write(chunk)
        tmp.replace(target)
    return att_path, cat_path


def parse_and_filter_anac_soa(
    attestato_csv: Path,
    categorie_csv: Path,
    min_classifica: str = "III-BIS",
    exclude_consortia: bool = True,
    today_iso: str | None = None,
    category_min_classifica: dict[str, str] | None = None,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    today = today_iso or date.today().isoformat()
    default_min_rank = SOA_CLASSIFICA_RANK[min_classifica.upper()]
    cat_overrides = {
        k.upper(): SOA_CLASSIFICA_RANK[v.upper()]
        for k, v in (category_min_classifica if category_min_classifica is not None else CATEGORY_MIN_CLASSIFICA_DEFAULT).items()
    }

    stato_counts: Counter[str] = Counter()
    active_attestations: dict[str, dict[str, object]] = {}
    total_att_rows = 0

    with attestato_csv.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, delimiter=";")
        for row in reader:
            total_att_rows += 1
            stato = (row.get("ATA_attestato_stato") or "").strip()
            stato_counts[stato or "(blank)"] += 1
            exp_5y = (row.get("ATA_attestato_dataScadenzaValiditaQuinquennale") or "").strip()
            if not is_active_attestation(stato, exp_5y, today):
                continue
            piva = normalize_piva(row.get("ATA_impresa_codiceFiscale") or "")
            if not piva:
                continue
            att_id = (row.get("_idAttestazione") or "").strip()
            if not att_id:
                continue
            name = (row.get("ATA_impresa_denominazione") or "").strip()
            prov_code = (row.get("ATA_provincia_codice") or "").strip().upper()
            prov_name = (row.get("ATA_provincia_nome") or "").strip()
            legal_form, is_consortium = classify_legal_form(name)
            active_attestations[att_id] = {
                "piva": piva,
                "company_name": name,
                "legal_form": legal_form,
                "is_consortium": is_consortium,
                "province_code": prov_code,
                "province_name": prov_name,
                "region": PROVINCE_TO_REGION.get(prov_code, "Other"),
            }

    # Join categorie_rilasciate_CKAN.csv and aggregate by P.IVA
    by_piva: dict[str, dict[str, object]] = {}
    total_cat_rows = 0

    with categorie_csv.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, delimiter=";")
        for row in reader:
            total_cat_rows += 1
            att_id = (row.get("_idAttestazione") or "").strip()
            att = active_attestations.get(att_id)
            if not att:
                continue
            cat = re.sub(r"\s+", "", (row.get("ATCR_categoria") or "").strip().upper())
            cls = re.sub(r"\s+", "", (row.get("ATCR_classifica") or "").strip().upper())
            if cat not in TARGET_SOA_CATEGORIES:
                continue
            rank = SOA_CLASSIFICA_RANK.get(cls, 0)
            req_rank = cat_overrides.get(cat, default_min_rank)
            if rank < req_rank:
                continue
            if exclude_consortia and att["is_consortium"]:
                continue

            piva = str(att["piva"])
            existing = by_piva.get(piva)
            if not existing:
                by_piva[piva] = {
                    **att,
                    "categories": {cat},
                    "max_rank": rank,
                    "max_soa_classifica": cls,
                    "estimated_min_eur": SOA_CLASSIFICA_EUR.get(cls, 0),
                    "source": "anac_soa_v2",
                }
            else:
                existing["categories"].add(cat)
                if rank > int(existing["max_rank"]):
                    existing["max_rank"] = rank
                    existing["max_soa_classifica"] = cls
                    existing["estimated_min_eur"] = SOA_CLASSIFICA_EUR.get(cls, 0)

    companies: list[dict[str, object]] = []
    region_counts: Counter[str] = Counter()
    cluster_counts: Counter[str] = Counter()
    category_counts: Counter[str] = Counter()
    classifica_counts: Counter[str] = Counter()
    legal_counts: Counter[str] = Counter()

    for rec in by_piva.values():
        cats = sorted(rec.pop("categories"))
        rec.pop("max_rank")
        # Assign primary sector cluster (prioritize S1 -> S3 -> S4)
        clusters = [TARGET_SOA_CATEGORIES[c] for c in cats]
        if "S1_HVAC_MEP" in clusters:
            primary_cluster = "S1_HVAC_MEP"
        elif "S3_Machinery_OEM" in clusters:
            primary_cluster = "S3_Machinery_OEM"
        else:
            primary_cluster = "S4_Metal_Electrical"

        rec["soa_categories"] = ";".join(cats)
        rec["sector_cluster"] = primary_cluster
        companies.append(rec)

        region_counts[str(rec["region"])] += 1
        cluster_counts[primary_cluster] += 1
        classifica_counts[str(rec["max_soa_classifica"])] += 1
        legal_counts[str(rec["legal_form"])] += 1
        for c in cats:
            category_counts[c] += 1

    companies.sort(key=lambda r: (-int(r["estimated_min_eur"]), str(r["company_name"])))

    summary: dict[str, object] = {
        "as_of_date": today,
        "min_classifica": min_classifica,
        "exclude_consortia": exclude_consortia,
        "raw_attestato_rows": total_att_rows,
        "raw_categorie_rows": total_cat_rows,
        "active_attestations_all_categories": len(active_attestations),
        "qualified_unique_companies": len(companies),
        "stato_distribution": dict(stato_counts.most_common(12)),
        "by_region_top10": dict(region_counts.most_common(10)),
        "by_sector_cluster": dict(cluster_counts),
        "by_soa_category": dict(category_counts.most_common()),
        "by_max_classifica": dict(classifica_counts.most_common()),
        "by_legal_form": dict(legal_counts.most_common()),
    }
    return companies, summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest official ANAC Attestazioni SOA v2 open data.")
    parser.add_argument("--data-dir", required=True, help="Private runtime data directory")
    parser.add_argument("--db", required=True, help="SQLite DB output path")
    parser.add_argument("--report", required=True, help="Summary JSON report path")
    parser.add_argument("--min-classifica", default="III-BIS", help="Default minimum SOA classifica (default III-BIS)")
    parser.add_argument("--og1-min-classifica", default="IV", help="Minimum classifica for OG1 (default IV / EUR 2.58M)")
    parser.add_argument("--force-download", action="store_true", help="Re-download CSVs even if cached")
    args = parser.parse_args()

    raw_dir = Path(args.data_dir) / "raw" / "anac_soa"
    att_csv, cat_csv = download_anac_soa_csvs(raw_dir, force=args.force_download)
    companies, summary = parse_and_filter_anac_soa(
        att_csv,
        cat_csv,
        min_classifica=args.min_classifica,
        exclude_consortia=True,
        category_min_classifica={"OG1": args.og1_min_classifica},
    )

    conn = init_db(Path(args.db))
    written = upsert_companies(conn, companies)
    conn.close()
    summary["db_upserted_rows"] = written

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
