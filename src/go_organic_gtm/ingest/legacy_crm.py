"""Audit and merge legacy CRM accounts (Master_Verified + recoverable Discard_Backlog)
into the relational SQLite database with strict 11-digit P.IVA deduplication.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter
from pathlib import Path

from go_organic_gtm.config import PROVINCE_TO_REGION
from go_organic_gtm.db import init_db, upsert_companies
from go_organic_gtm.enrich.async_crawler import clean_domain
from go_organic_gtm.guardrails.deliverability import is_pec_email
from go_organic_gtm.ingest.anac_soa import classify_legal_form, normalize_piva

REJECT_MARKERS = (
    "liquidaz",
    "insolvency",
    "falliment",
    "cessata",
    "concorsuale",
    "corporate_hq_lock",
    "corporate_group_sub",
    "duplicate_piva",
    "micro_installer",
    "disqualified",
)

RECOVERABLE_PREFIXES = (
    "missing_website_",
    "no_website_thermal_srl_",
)

SECTOR_MAP = {
    "S1_HVAC_Service": "S1_HVAC_MEP",
    "S2_Catalog_Wholesale": "S2_Catalog_Wholesale",
    "S3_Machinery_Spec": "S3_Machinery_OEM",
}


def parse_rev_eur(raw: str) -> int:
    digits = re.sub(r"[^\d]", "", raw or "")
    return int(digits) if digits else 0


def clean_non_pec_email(raw: str) -> str:
    for cand in re.split(r"[;,\s]+", raw or ""):
        em = cand.strip().lower()
        if "@" in em and not is_pec_email(em) and em not in {"not_found", "not_published", "pec_only"}:
            return em
    return ""


def merge_legacy_crm(
    *,
    master_json: Path,
    archive_csv: Path,
    discard_csv: Path,
    db_path: Path,
) -> dict[str, object]:
    # 1. Build Account_ID -> {piva, legal_status} from archive_enrich_verified.csv
    archive_map: dict[str, dict[str, str]] = {}
    if archive_csv.exists():
        with archive_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                aid = (r.get("Account_ID") or "").strip()
                if aid:
                    archive_map[aid] = {
                        "piva": normalize_piva(r.get("P_IVA") or ""),
                        "legal_status": (r.get("Legal_Status") or "").strip(),
                    }

    conn = init_db(db_path)
    existing_pivas = {row[0] for row in conn.execute("SELECT piva FROM companies").fetchall()}

    to_upsert: list[dict[str, object]] = []
    seen_batch_pivas: set[str] = set()
    stats: Counter[str] = Counter()
    reject_reasons: Counter[str] = Counter()

    # 2. Process Master_Verified (369 verified accounts)
    master_rows = json.loads(master_json.read_text(encoding="utf-8-sig"))
    h = master_rows[0]
    idx = {k: i for i, k in enumerate(h)}

    def mget(row: list[str], col: str) -> str:
        i = idx.get(col, -1)
        return str(row[i]).strip() if 0 <= i < len(row) else ""

    for r in master_rows[1:]:
        aid = mget(r, "Account_ID")
        arch = archive_map.get(aid, {})
        piva = arch.get("piva") or f"LEGACY-{aid}"
        if piva in seen_batch_pivas:
            stats["master_duplicate_skipped"] += 1
            continue
        seen_batch_pivas.add(piva)

        name = mget(r, "Company_Name")
        legal_form, is_cons = classify_legal_form(name)
        web = mget(r, "Website_Corporate")
        if not web.lower().startswith(("http://", "https://")):
            web = ""
        dom = clean_domain(web)
        prov_raw = mget(r, "Province").upper()
        prov_code = f"IT-{prov_raw}" if len(prov_raw) == 2 else (prov_raw if prov_raw.startswith("IT-") else "IT-RM")

        if piva in existing_pivas:
            stats["master_merged_into_existing_anac"] += 1
        else:
            stats["master_newly_inserted"] += 1

        to_upsert.append(
            {
                "piva": piva,
                "company_name": name,
                "legal_form": legal_form,
                "is_consortium": is_cons,
                "province_code": prov_code,
                "province_name": mget(r, "City"),
                "region": PROVINCE_TO_REGION.get(prov_code, "Lazio"),
                "sector_cluster": SECTOR_MAP.get(mget(r, "Sector_Code"), "S1_HVAC_MEP"),
                "ateco_2025": mget(r, "ATECO_Code"),
                "estimated_min_eur": parse_rev_eur(mget(r, "Revenue_EUR")),
                "website_url": web,
                "domain": dom,
                "company_email": clean_non_pec_email(mget(r, "Company_Email")),
                "company_phone": mget(r, "Company_Phone"),
                "website_resolution_status": "LEGACY_VERIFIED" if web else "PENDING",
                "website_match_confidence": "LEGACY_MASTER" if web else "",
                "source": "legacy_crm_master",
            }
        )

    # 3. Audit & recover eligible Discard_Backlog rows
    if discard_csv.exists():
        with discard_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                stats["discard_total_inspected"] += 1
                aid = (r.get("Account_ID") or "").strip()
                reason = (r.get("Discard_Reason") or "").strip()
                arch = archive_map.get(aid, {})
                legal_st = arch.get("legal_status", "")
                combined_check = f"{reason} {legal_st}".lower()

                if any(bad in combined_check for bad in REJECT_MARKERS):
                    stats["discard_permanently_rejected"] += 1
                    reject_reasons[reason[:50] or "legal_status_rejected"] += 1
                    continue

                if not reason.lower().startswith(RECOVERABLE_PREFIXES):
                    stats["discard_permanently_rejected"] += 1
                    reject_reasons[reason[:50] or "other"] += 1
                    continue

                piva = normalize_piva(r.get("P_IVA") or "") or arch.get("piva", "")
                if not piva:
                    stats["discard_rejected_no_piva"] += 1
                    continue
                if piva in seen_batch_pivas:
                    stats["discard_duplicate_in_master"] += 1
                    continue
                seen_batch_pivas.add(piva)

                name = (r.get("Company_Name") or "").strip()
                legal_form, is_cons = classify_legal_form(name)
                if is_cons:
                    stats["discard_rejected_consortium"] += 1
                    continue

                prov_raw = (r.get("Province") or "RM").strip().upper()
                prov_code = f"IT-{prov_raw}" if len(prov_raw) == 2 else "IT-RM"

                if piva in existing_pivas:
                    stats["discard_merged_into_existing_anac"] += 1
                else:
                    stats["discard_recovered_inserted"] += 1

                to_upsert.append(
                    {
                        "piva": piva,
                        "company_name": name,
                        "legal_form": legal_form,
                        "is_consortium": False,
                        "province_code": prov_code,
                        "province_name": (r.get("City") or "").strip(),
                        "region": PROVINCE_TO_REGION.get(prov_code, "Lazio"),
                        "sector_cluster": "S1_HVAC_MEP",
                        "ateco_2025": (r.get("ATECO_Code") or "").strip(),
                        "estimated_min_eur": parse_rev_eur(r.get("Revenue_EUR") or ""),
                        "website_url": "",
                        "domain": "",
                        "website_resolution_status": "PENDING",
                        "source": "legacy_crm_recovered",
                    }
                )

    written = upsert_companies(conn, to_upsert)
    total_db = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    conn.close()

    return {
        "records_upserted": written,
        "total_companies_in_db_after_merge": total_db,
        "stats": dict(stats),
        "top_permanent_reject_reasons": dict(reject_reasons.most_common(10)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Merge legacy CRM Master + recoverable Discard rows into SQLite.")
    parser.add_argument("--master-json", required=True)
    parser.add_argument("--archive-csv", required=True)
    parser.add_argument("--discard-csv", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--report", required=True)
    args = parser.parse_args()

    summary = merge_legacy_crm(
        master_json=Path(args.master_json),
        archive_csv=Path(args.archive_csv),
        discard_csv=Path(args.discard_csv),
        db_path=Path(args.db),
    )
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
