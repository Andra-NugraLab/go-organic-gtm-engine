"""Free Monid Hunter Discover S2/S3/S1 Italian Mid-Market Seeder + P.IVA Footer Verifier.

Stage 1 ($0): Paginates `hunterio /discover` via MonidClient across Italian mid-market
companies (51-1000 employees first, then 11-50), filtering out existing SQLite domains
and directory/parked domains.
Stage 2 ($0): Asynchronously fetches each candidate's corporate website + up to 2 legal
subpages to extract and mathematically verify its real 11-digit Italian Partita IVA
(Art. 2250 c.c. + Agenzia delle Entrate Luhn checksum) before inserting into SQLite.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from go_organic_gtm.db import init_db, upsert_companies
from go_organic_gtm.enrich.async_crawler import UA, clean_domain, extract_pivas_from_html
from go_organic_gtm.enrich.monid_client import MonidBudget, MonidClient
from go_organic_gtm.enrich.website_resolver import (
    ITALIAN_SIGNAL_RE,
    PARKING_HTML_RE,
    is_directory_domain,
    is_parked_or_blocked_domain,
    pick_piva_subpages,
)

# Official Agenzia delle Entrate 3-digit provincial office codes (digits 8-10 of Italian P.IVA)
PIVA_OFFICE_MAP: dict[str, tuple[str, str]] = {
    "001": ("TO", "Piemonte"), "002": ("VC", "Piemonte"), "003": ("NO", "Piemonte"),
    "004": ("CN", "Piemonte"), "005": ("AT", "Piemonte"), "006": ("AL", "Piemonte"),
    "007": ("AO", "Valle d'Aosta"), "008": ("IM", "Liguria"), "009": ("SV", "Liguria"),
    "010": ("GE", "Liguria"), "011": ("SP", "Liguria"), "012": ("VA", "Lombardia"),
    "013": ("CO", "Lombardia"), "014": ("SO", "Lombardia"), "015": ("MI", "Lombardia"),
    "016": ("BG", "Lombardia"), "017": ("BS", "Lombardia"), "018": ("PV", "Lombardia"),
    "019": ("CR", "Lombardia"), "020": ("MN", "Lombardia"), "021": ("BZ", "Trentino-Alto Adige"),
    "022": ("TN", "Trentino-Alto Adige"), "023": ("VR", "Veneto"), "024": ("VI", "Veneto"),
    "025": ("BL", "Veneto"), "026": ("TV", "Veneto"), "027": ("VE", "Veneto"),
    "028": ("PD", "Veneto"), "029": ("RO", "Veneto"), "030": ("UD", "Friuli-Venezia Giulia"),
    "031": ("GO", "Friuli-Venezia Giulia"), "032": ("TS", "Friuli-Venezia Giulia"),
    "033": ("PC", "Emilia-Romagna"), "034": ("PR", "Emilia-Romagna"), "035": ("RE", "Emilia-Romagna"),
    "036": ("MO", "Emilia-Romagna"), "037": ("BO", "Emilia-Romagna"), "038": ("FE", "Emilia-Romagna"),
    "039": ("RA", "Emilia-Romagna"), "040": ("FC", "Emilia-Romagna"), "041": ("PU", "Marche"),
    "042": ("AN", "Marche"), "043": ("MC", "Marche"), "044": ("AP", "Marche"),
    "045": ("MS", "Toscana"), "046": ("LU", "Toscana"), "047": ("PT", "Toscana"),
    "048": ("FI", "Toscana"), "049": ("LI", "Toscana"), "050": ("PI", "Toscana"),
    "051": ("AR", "Toscana"), "052": ("SI", "Toscana"), "053": ("GR", "Toscana"),
    "054": ("PG", "Umbria"), "055": ("TR", "Umbria"), "056": ("VT", "Lazio"),
    "057": ("RI", "Lazio"), "058": ("RM", "Lazio"), "059": ("LT", "Lazio"),
    "060": ("FR", "Lazio"), "061": ("CE", "Campania"), "062": ("BN", "Campania"),
    "063": ("NA", "Campania"), "064": ("AV", "Campania"), "065": ("SA", "Campania"),
    "066": ("AQ", "Abruzzo"), "067": ("TE", "Abruzzo"), "068": ("PE", "Abruzzo"),
    "069": ("CH", "Abruzzo"), "070": ("CB", "Molise"), "071": ("FG", "Puglia"),
    "072": ("BA", "Puglia"), "073": ("TA", "Puglia"), "074": ("BR", "Puglia"),
    "075": ("LE", "Puglia"), "076": ("PZ", "Basilicata"), "077": ("MT", "Basilicata"),
    "078": ("CS", "Calabria"), "079": ("CZ", "Calabria"), "080": ("RC", "Calabria"),
    "081": ("TP", "Sicilia"), "082": ("PA", "Sicilia"), "083": ("ME", "Sicilia"),
    "084": ("AG", "Sicilia"), "085": ("CL", "Sicilia"), "086": ("EN", "Sicilia"),
    "087": ("CT", "Sicilia"), "088": ("RG", "Sicilia"), "089": ("SR", "Sicilia"),
    "090": ("SS", "Sardegna"), "091": ("NU", "Sardegna"), "092": ("CA", "Sardegna"),
    "093": ("PN", "Friuli-Venezia Giulia"), "094": ("IS", "Molise"), "095": ("OR", "Sardegna"),
    "096": ("BI", "Piemonte"), "097": ("LC", "Lombardia"), "098": ("LO", "Lombardia"),
    "099": ("RN", "Emilia-Romagna"), "100": ("PO", "Toscana"), "101": ("KR", "Calabria"),
    "102": ("VV", "Calabria"), "103": ("VB", "Piemonte"), "104": ("OT", "Sardegna"),
    "105": ("OG", "Sardegna"), "106": ("VS", "Sardegna"), "107": ("CI", "Sardegna"),
    "108": ("MB", "Lombardia"), "109": ("FM", "Marche"), "110": ("BT", "Puglia"),
    "111": ("SU", "Sardegna"),
}

VALID_SPECIAL_OFFICES = frozenset({120, 121, 888, 999})

S3_INDUSTRIES = [
    "Machinery Manufacturing",
    "Industrial Machinery Manufacturing",
    "Mechanical or Industrial Engineering",
    "Industrial Automation",
    "Automation Machinery Manufacturing",
]

S2_INDUSTRIES = [
    "Wholesale",
    "Wholesale Building Materials",
    "Building Materials",
    "Wholesale Import and Export",
]

S1_HVAC_KEYWORDS = [
    "hvac",
    "termoidraulica",
    "riscaldamento",
    "climatizzazione",
    "impianti industriali",
]

MIDMARKET_HEADCOUNTS = ["51-200", "201-500", "501-1000"]
TIER2_HEADCOUNTS = ["11-50"]


def is_valid_italian_piva(piva: str) -> bool:
    """Validate 11-digit Italian Partita IVA (office code + official Luhn mod-10)."""
    s = (piva or "").strip()
    if len(s) != 11 or not s.isdigit() or not s.isascii():
        return False
    if s[:7] == "0000000":
        return False
    office = int(s[7:10])
    if not (1 <= office <= 111 or office in VALID_SPECIAL_OFFICES):
        return False
    total = 0
    for idx, ch in enumerate(s):
        d = int(ch)
        if idx % 2 == 0:
            total += d
        else:
            doubled = d * 2
            total += doubled - 9 if doubled >= 10 else doubled
    return total % 10 == 0


def piva_office_to_region(piva: str) -> tuple[str, str]:
    """Derive Italian (province_code, region) from digits 8-10 of a valid P.IVA."""
    s = (piva or "").strip()
    if len(s) != 11 or not s.isdigit():
        return ("", "")
    return PIVA_OFFICE_MAP.get(s[7:10], ("", ""))


def _unwrap_hunter_rows(raw: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    inner = raw.get("output") or raw.get("result") or raw.get("data") or raw
    if isinstance(inner, dict) and isinstance(inner.get("body"), dict):
        inner = inner["body"]
    if isinstance(inner, dict) and isinstance(inner.get("data"), list):
        rows = [r for r in inner["data"] if isinstance(r, dict)]
        meta = inner.get("meta") or {}
        total = int(meta.get("results") or len(rows)) if isinstance(meta, dict) else len(rows)
        return rows, total
    return [], 0


def discover_net_new_domains(
    client: MonidClient,
    existing_domains: set[str],
    *,
    target_domains: int = 2200,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Paginate free `hunterio /discover` across Tier-1 (51-1000) then Tier-2 (11-50)."""
    buckets: list[dict[str, Any]] = [
        {
            "label": "S3_Machinery_51_1000",
            "sector_cluster": "S3_Machinery_Spec",
            "headcount_tag": "HUNTER_51_1000",
            "estimated_min_eur": 10_000_000,
            "target": min(1000, target_domains),
            "base_body": {
                "headquarters_location": {"include": [{"country": "IT"}]},
                "headcount": MIDMARKET_HEADCOUNTS,
                "industry": {"include": S3_INDUSTRIES},
            },
        },
        {
            "label": "S2_Wholesale_51_1000",
            "sector_cluster": "S2_Catalog_Wholesale",
            "headcount_tag": "HUNTER_51_1000",
            "estimated_min_eur": 10_000_000,
            "target": min(700, target_domains),
            "base_body": {
                "headquarters_location": {"include": [{"country": "IT"}]},
                "headcount": MIDMARKET_HEADCOUNTS,
                "industry": {"include": S2_INDUSTRIES},
            },
        },
        {
            "label": "S1_HVAC_51_1000",
            "sector_cluster": "S1_HVAC_Service",
            "headcount_tag": "HUNTER_51_1000",
            "estimated_min_eur": 10_000_000,
            "target": min(300, target_domains),
            "base_body": {
                "headquarters_location": {"include": [{"country": "IT"}]},
                "headcount": MIDMARKET_HEADCOUNTS,
                "keywords": {"include": S1_HVAC_KEYWORDS, "match": "any"},
            },
        },
        {
            "label": "S3_Machinery_11_50",
            "sector_cluster": "S3_Machinery_Spec",
            "headcount_tag": "HUNTER_11_50",
            "estimated_min_eur": 2_500_000,
            "target": target_domains,
            "base_body": {
                "headquarters_location": {"include": [{"country": "IT"}]},
                "headcount": TIER2_HEADCOUNTS,
                "industry": {"include": S3_INDUSTRIES},
            },
        },
        {
            "label": "S2_Wholesale_11_50",
            "sector_cluster": "S2_Catalog_Wholesale",
            "headcount_tag": "HUNTER_11_50",
            "estimated_min_eur": 2_500_000,
            "target": target_domains,
            "base_body": {
                "headquarters_location": {"include": [{"country": "IT"}]},
                "headcount": TIER2_HEADCOUNTS,
                "industry": {"include": S2_INDUSTRIES},
            },
        },
    ]

    seen_domains: set[str] = set(existing_domains)
    candidates: list[dict[str, Any]] = []
    bucket_stats: list[dict[str, Any]] = []

    for b in buckets:
        if len(candidates) >= target_domains:
            break
        added_this_bucket = 0
        pages_fetched = 0
        skipped_existing = 0
        skipped_blocked = 0
        meta_total = 0
        offset = 0

        while (
            added_this_bucket < b["target"]
            and len(candidates) < target_domains
            and client.budget.calls_used < client.budget.max_calls
        ):
            body = {**b["base_body"], "limit": 100, "offset": offset}
            raw = client.run("hunterio", "/discover", body=body, estimated_cost_usd=0.0)
            pages_fetched += 1
            rows, meta_total = _unwrap_hunter_rows(raw)
            if not rows:
                break
            for r in rows:
                dom = clean_domain(str(r.get("domain") or ""))
                org = str(r.get("organization") or "").strip()
                if not dom or not org:
                    continue
                if is_directory_domain(dom) or is_parked_or_blocked_domain(dom):
                    skipped_blocked += 1
                    continue
                if dom in seen_domains:
                    skipped_existing += 1
                    continue
                seen_domains.add(dom)
                candidates.append({
                    "domain": dom,
                    "company_name": org,
                    "sector_cluster": b["sector_cluster"],
                    "headcount_tag": b["headcount_tag"],
                    "estimated_min_eur": b["estimated_min_eur"],
                    "bucket": b["label"],
                })
                added_this_bucket += 1
                if added_this_bucket >= b["target"] or len(candidates) >= target_domains:
                    break
            offset += len(rows)
            if len(rows) < 100 or offset >= meta_total:
                break

        bucket_stats.append({
            "label": b["label"],
            "meta_total": meta_total,
            "pages_fetched": pages_fetched,
            "added": added_this_bucket,
            "skipped_existing": skipped_existing,
            "skipped_blocked": skipped_blocked,
        })

    return candidates, {"buckets": bucket_stats, "total_candidates": len(candidates)}


async def _fetch_html(client: httpx.AsyncClient, url: str) -> tuple[str, str]:
    try:
        r = await client.get(url)
        if r.status_code >= 400:
            return "", ""
        ctype = (r.headers.get("content-type") or "").lower()
        if ctype and "html" not in ctype and "text" not in ctype:
            return "", ""
        return r.text[:450_000], str(r.url)
    except Exception:
        return "", ""


async def _verify_one_domain(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    cand: dict[str, Any],
) -> dict[str, Any]:
    dom = str(cand["domain"])
    async with sem:
        html, final_url = await _fetch_html(client, f"https://{dom}")
        if not html:
            html, final_url = await _fetch_html(client, f"http://{dom}")
        if not html:
            return {"status": "UNREACHABLE", "domain": dom}

        final_dom = clean_domain(final_url) or dom
        if is_directory_domain(final_dom) or is_parked_or_blocked_domain(final_dom):
            return {"status": "BLOCKED_REDIRECT", "domain": dom}
        if PARKING_HTML_RE.search(html):
            return {"status": "PARKED", "domain": dom}

        is_italian = final_dom.endswith(".it") or bool(ITALIAN_SIGNAL_RE.search(html))
        counts: Counter[str] = Counter()
        for p in extract_pivas_from_html(html):
            if is_valid_italian_piva(p):
                counts[p] += 1

        if not counts:
            for sub in pick_piva_subpages(html, final_url, final_dom, limit=2):
                sub_html, _ = await _fetch_html(client, sub)
                if not sub_html:
                    continue
                if not is_italian and ITALIAN_SIGNAL_RE.search(sub_html):
                    is_italian = True
                for p in extract_pivas_from_html(sub_html):
                    if is_valid_italian_piva(p):
                        counts[p] += 1
                if counts:
                    break

        if not counts or not is_italian:
            return {"status": "NO_VALID_IT_PIVA", "domain": dom}

        best_piva, _ = counts.most_common(1)[0]
        prov, region = piva_office_to_region(best_piva)
        return {
            "status": "PIVA_VERIFIED",
            "record": {
                "piva": best_piva,
                "company_name": cand["company_name"],
                "province_code": prov,
                "region": region,
                "sector_cluster": cand["sector_cluster"],
                "max_soa_classifica": cand["headcount_tag"],
                "estimated_min_eur": int(cand["estimated_min_eur"]),
                "website_url": final_url,
                "domain": final_dom,
                "website_resolution_status": "PIVA_VERIFIED",
                "website_match_confidence": "hunter_discover_piva_footer",
                "source": "monid_hunter_discover_v1",
            },
        }


async def verify_piva_batch(
    candidates: list[dict[str, Any]],
    *,
    concurrency: int = 25,
    timeout_s: float = 8.0,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(
        headers={"User-Agent": UA},
        timeout=httpx.Timeout(timeout_s),
        follow_redirects=True,
        limits=limits,
    ) as client:
        outcomes = await asyncio.gather(*(_verify_one_domain(client, sem, c) for c in candidates))

    status_counts: Counter[str] = Counter()
    verified: list[dict[str, Any]] = []
    for o in outcomes:
        st = str(o.get("status") or "UNKNOWN")
        status_counts[st] += 1
        if st == "PIVA_VERIFIED" and "record" in o:
            verified.append(o["record"])
    return verified, dict(status_counts)


def main() -> None:
    parser = argparse.ArgumentParser(description="Free Monid Hunter Discover Italian S2/S3 Seeder.")
    parser.add_argument("--db", required=True, help="Path to local SQLite DB")
    parser.add_argument("--seed-jsonl", required=True, help="Output JSONL path for net-new domain pool")
    parser.add_argument("--target-domains", type=int, default=2200, help="Target net-new domains to discover")
    parser.add_argument("--concurrency", type=int, default=25, help="Async HTTP verification concurrency")
    parser.add_argument("--max-monid-calls", type=int, default=35, help="Hard cap on Hunter Discover pages")
    parser.add_argument("--output-report", required=True, help="Aggregate JSON report path (zero raw PII)")
    args = parser.parse_args()

    t0 = time.perf_counter()
    db_path = Path(args.db)
    conn = init_db(db_path)

    existing_domains = {
        clean_domain(str(r[0]))
        for r in conn.execute("SELECT domain FROM companies WHERE domain IS NOT NULL AND domain <> ''")
        if r[0]
    }
    existing_pivas = {
        str(r[0]).strip()
        for r in conn.execute("SELECT piva FROM companies WHERE piva IS NOT NULL AND piva <> ''")
        if r[0]
    }

    budget = MonidBudget(max_calls=args.max_monid_calls, max_spend_usd=0.01)
    with MonidClient(budget=budget) as client:
        bal_before = client.balance_usd()
        candidates, discover_stats = discover_net_new_domains(
            client,
            existing_domains,
            target_domains=args.target_domains,
        )
        bal_after = client.balance_usd()

    seed_path = Path(args.seed_jsonl)
    seed_path.parent.mkdir(parents=True, exist_ok=True)
    with seed_path.open("w", encoding="utf-8") as fh:
        for c in candidates:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")

    verified_raw, verify_counts = asyncio.run(
        verify_piva_batch(candidates, concurrency=args.concurrency)
    )

    # Strictly skip existing P.IVAs and deduplicate within batch (zero overwrite of ANAC SOA rows)
    seen_batch_pivas: set[str] = set()
    to_insert: list[dict[str, Any]] = []
    skipped_existing_piva = 0
    skipped_dup_batch_piva = 0
    for rec in verified_raw:
        piva = str(rec["piva"])
        if piva in existing_pivas:
            skipped_existing_piva += 1
            continue
        if piva in seen_batch_pivas:
            skipped_dup_batch_piva += 1
            continue
        seen_batch_pivas.add(piva)
        to_insert.append(rec)

    inserted = upsert_companies(conn, to_insert) if to_insert else 0
    conn.close()

    by_sector = Counter(str(r["sector_cluster"]) for r in to_insert)
    by_tier = Counter(str(r["max_soa_classifica"]) for r in to_insert)
    by_region = Counter(str(r["region"] or "Unknown") for r in to_insert)

    report = {
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
        "monid_balance_before_usd": bal_before,
        "monid_balance_after_usd": bal_after,
        "monid_delta_usd": round(bal_before - bal_after, 6),
        "monid_budget": budget.summary(),
        "discover": discover_stats,
        "verify_counts": verify_counts,
        "verified_raw": len(verified_raw),
        "skipped_existing_piva": skipped_existing_piva,
        "skipped_dup_batch_piva": skipped_dup_batch_piva,
        "inserted_new_verified": inserted,
        "piva_hit_rate_pct": round(100.0 * len(verified_raw) / len(candidates), 1) if candidates else 0.0,
        "inserted_by_sector": dict(by_sector),
        "inserted_by_tier": dict(by_tier),
        "inserted_top_regions": dict(by_region.most_common(12)),
    }

    out = Path(args.output_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
