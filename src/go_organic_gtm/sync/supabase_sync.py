"""Sync local SQLite `companies` table to Supabase PostgreSQL via PostgREST or SQL chunks.

Usage (1-command full sync of 12,506+ rows in ~4s using zero extra drivers):
  $env:SUPABASE_URL = "https://<project-ref>.supabase.co"
  $env:SUPABASE_SERVICE_ROLE_KEY = "<secret-key>"
  uv run python -m go_organic_gtm.sync.supabase_sync --db ../data/gtm_tam_v2.db --via-rest
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path
from urllib.parse import urlparse

import httpx

from go_organic_gtm.db import PEC_EMAIL_RE, normalize_verification_status, sanitize_dm_email
from go_organic_gtm.env import load_local_env

VERIFIED_STATUSES = ("PIVA_VERIFIED", "LEGACY_VERIFIED", "PMI_OPEN_DATA")

COMPANY_COLS = [
    "piva",
    "company_name",
    "legal_form",
    "is_consortium",
    "province_code",
    "province_name",
    "region",
    "sector_cluster",
    "ateco_2025",
    "soa_categories",
    "max_soa_classifica",
    "estimated_min_eur",
    "website_url",
    "domain",
    "company_email",
    "company_phone",
    "phone_type",
    "website_resolution_status",
    "website_match_confidence",
    "email_verification_status",
    "email_verified_at",
    "source",
    "created_at",
    "updated_at",
]

SITE_SIGNAL_COLS = [
    "domain",
    "piva",
    "reachable",
    "http_status",
    "piva_footer_match",
    "has_schema_jsonld",
    "blocks_ai_crawlers",
    "running_google_ads",
    "running_meta_ads",
    "incumbent_agency",
    "governance_pdf_urls",
    "linkedin_urls",
    "emails_found",
    "phones_found",
    "signal_score",
    "crawled_at",
]

SITE_SIGNAL_BOOL_COLS = (
    "reachable",
    "piva_footer_match",
    "has_schema_jsonld",
    "blocks_ai_crawlers",
    "running_google_ads",
    "running_meta_ads",
)

DECISION_MAKER_COLS = [
    "dm_key",
    "piva",
    "domain",
    "full_name",
    "role_title",
    "role_priority",
    "source_type",
    "source_url",
    "evidence_snippet",
    "dm_email",
    "dm_phone",
    "dm_linkedin_url",
    "email_verification_status",
    "email_verified_at",
    "contact_source",
    "extracted_at",
]

LINKEDIN_PROFILE_COLS = [
    "domain",
    "piva",
    "slug",
    "company_name",
    "linkedin_url",
    "employee_count",
    "company_size",
    "followers",
    "industry",
    "headquarters",
    "founded",
    "specialties",
    "enriched_at",
]

ACCOUNT_SCORE_COLS = [
    "piva",
    "domain",
    "icp_tier",
    "icp_fit_reason",
    "signal_score",
    "priority_score",
    "signal_tags",
    "signal_reasons",
    "primary_signal_code",
    "recommended_angle",
    "outreach_readiness",
    "missing_enrichment",
    "scored_at",
]

ACCOUNT_INTEL_COLS = [
    "piva",
    "domain",
    "icp_fit_flag",
    "fit_reason",
    "signal_code",
    "signal_summary",
    "evidence_date",
    "signal_source_url",
    "why_now",
    "momentum_type",
    "momentum_summary",
    "momentum_source_url",
    "published_at",
    "observed_at",
    "is_fresh_12m",
    "intel_source",
    "enriched_at",
]

ACCOUNT_INTEL_BOOL_COLS = ("is_fresh_12m",)


def sql_literal(val: object, is_bool: bool = False, is_int: bool = False) -> str:
    if val is None:
        return "NULL"
    if is_bool:
        return "TRUE" if bool(val) else "FALSE"
    if is_int:
        return str(int(val))
    s = str(val).replace("'", "''")
    return f"'{s}'"


def build_upsert_sql(rows: list[dict[str, object]]) -> str:
    if not rows:
        return ""
    values_sql: list[str] = []
    for r in rows:
        vals = [
            sql_literal(r.get("piva")),
            sql_literal(r.get("company_name")),
            sql_literal(r.get("legal_form", "")),
            sql_literal(r.get("is_consortium", False), is_bool=True),
            sql_literal(r.get("province_code", "")),
            sql_literal(r.get("province_name", "")),
            sql_literal(r.get("region", "")),
            sql_literal(r.get("sector_cluster", "")),
            sql_literal(r.get("ateco_2025", "")),
            sql_literal(r.get("soa_categories", "")),
            sql_literal(r.get("max_soa_classifica", "")),
            sql_literal(r.get("estimated_min_eur", 0), is_int=True),
            sql_literal(r.get("website_url", "")),
            sql_literal(r.get("domain", "")),
            sql_literal(r.get("company_email", "")),
            sql_literal(r.get("company_phone", "")),
            sql_literal(r.get("phone_type", "")),
            sql_literal(r.get("website_resolution_status", "PENDING")),
            sql_literal(r.get("website_match_confidence", "")),
            sql_literal(normalize_verification_status(r.get("email_verification_status"))),
            sql_literal(str(r.get("email_verified_at") or "").strip() or None),
            sql_literal(r.get("source", "")),
            sql_literal(r.get("created_at")),
            sql_literal(r.get("updated_at")),
        ]
        values_sql.append("(" + ", ".join(vals) + ")")

    cols_str = ", ".join(COMPANY_COLS)
    return (
        f"INSERT INTO public.companies ({cols_str}) VALUES\n"
        + ",\n".join(values_sql)
        + "\nON CONFLICT (piva) DO UPDATE SET\n"
        "  company_name = COALESCE(NULLIF(EXCLUDED.company_name, ''), public.companies.company_name),\n"
        "  legal_form = COALESCE(NULLIF(EXCLUDED.legal_form, ''), public.companies.legal_form),\n"
        "  province_code = COALESCE(NULLIF(EXCLUDED.province_code, ''), public.companies.province_code),\n"
        "  province_name = COALESCE(NULLIF(EXCLUDED.province_name, ''), public.companies.province_name),\n"
        "  region = COALESCE(NULLIF(EXCLUDED.region, ''), public.companies.region),\n"
        "  sector_cluster = COALESCE(NULLIF(EXCLUDED.sector_cluster, ''), public.companies.sector_cluster),\n"
        "  ateco_2025 = COALESCE(NULLIF(EXCLUDED.ateco_2025, ''), public.companies.ateco_2025),\n"
        "  soa_categories = COALESCE(NULLIF(EXCLUDED.soa_categories, ''), public.companies.soa_categories),\n"
        "  max_soa_classifica = COALESCE(NULLIF(EXCLUDED.max_soa_classifica, ''), public.companies.max_soa_classifica),\n"
        "  estimated_min_eur = GREATEST(EXCLUDED.estimated_min_eur, public.companies.estimated_min_eur),\n"
        "  website_url = COALESCE(NULLIF(EXCLUDED.website_url, ''), public.companies.website_url),\n"
        "  domain = COALESCE(NULLIF(EXCLUDED.domain, ''), public.companies.domain),\n"
        "  company_email = COALESCE(NULLIF(EXCLUDED.company_email, ''), public.companies.company_email),\n"
        "  company_phone = COALESCE(NULLIF(EXCLUDED.company_phone, ''), public.companies.company_phone),\n"
        "  phone_type = COALESCE(NULLIF(EXCLUDED.phone_type, ''), public.companies.phone_type),\n"
        "  website_resolution_status = CASE WHEN NULLIF(EXCLUDED.website_url, '') IS NOT NULL THEN EXCLUDED.website_resolution_status ELSE public.companies.website_resolution_status END,\n"
        "  website_match_confidence = COALESCE(NULLIF(EXCLUDED.website_match_confidence, ''), public.companies.website_match_confidence),\n"
        "  email_verification_status = CASE WHEN EXCLUDED.email_verification_status <> 'UNVERIFIED' THEN EXCLUDED.email_verification_status ELSE public.companies.email_verification_status END,\n"
        "  email_verified_at = COALESCE(EXCLUDED.email_verified_at, public.companies.email_verified_at),\n"
        "  updated_at = EXCLUDED.updated_at;"
    )


def load_sqlite_companies(
    db_path: Path,
    limit: int = 0,
    only_with_website: bool = False,
    only_verified: bool = False,
) -> list[dict[str, object]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    clauses: list[str] = []
    if only_with_website:
        clauses.append("website_url IS NOT NULL AND website_url <> ''")
    if only_verified:
        st = ", ".join(f"'{s}'" for s in VERIFIED_STATUSES)
        clauses.append(f"website_resolution_status IN ({st})")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    lim = f"LIMIT {int(limit)}" if limit > 0 else ""
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    sel_parts = [
        c if c in existing_cols else (
            "'UNVERIFIED' AS email_verification_status" if c == "email_verification_status" else "NULL AS email_verified_at"
        )
        for c in COMPANY_COLS
    ]
    sql = f"SELECT {', '.join(sel_parts)} FROM companies {where} ORDER BY estimated_min_eur DESC, piva ASC {lim}"
    rows = []
    for r in conn.execute(sql).fetchall():
        d = dict(r)
        d["is_consortium"] = bool(d["is_consortium"])
        d["estimated_min_eur"] = int(d["estimated_min_eur"] or 0)
        d["email_verification_status"] = normalize_verification_status(d.get("email_verification_status"))
        d["email_verified_at"] = str(d.get("email_verified_at") or "").strip() or None
        rows.append(d)
    conn.close()
    return rows


def load_sqlite_site_signals(
    db_path: Path,
    limit: int = 0,
    only_verified: bool = False,
) -> list[dict[str, object]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    where = ""
    if only_verified:
        st = ", ".join(f"'{s}'" for s in VERIFIED_STATUSES)
        where = f"WHERE piva IN (SELECT piva FROM companies WHERE website_resolution_status IN ({st}))"
    lim = f"LIMIT {int(limit)}" if limit > 0 else ""
    sql = f"SELECT {', '.join(SITE_SIGNAL_COLS)} FROM site_signals {where} ORDER BY signal_score DESC, domain ASC {lim}"
    rows = []
    for r in conn.execute(sql).fetchall():
        d = dict(r)
        for col in SITE_SIGNAL_BOOL_COLS:
            d[col] = bool(d[col])
        d["signal_score"] = int(d["signal_score"] or 0)
        d["piva"] = d["piva"] if d.get("piva") else None
        rows.append(d)
    conn.close()
    return rows


def load_sqlite_decision_makers(
    db_path: Path,
    limit: int = 0,
    only_verified: bool = False,
) -> list[dict[str, object]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_makers'"
    ).fetchone()
    if not has_table:
        conn.close()
        return []
    where = ""
    if only_verified:
        st = ", ".join(f"'{s}'" for s in VERIFIED_STATUSES)
        where = f"WHERE piva IN (SELECT piva FROM companies WHERE website_resolution_status IN ({st}))"
    lim = f"LIMIT {int(limit)}" if limit > 0 else ""
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(decision_makers)").fetchall()}
    sel_parts = []
    for c in DECISION_MAKER_COLS:
        if c in existing_cols:
            sel_parts.append(c)
        elif c == "email_verification_status":
            sel_parts.append("'UNVERIFIED' AS email_verification_status")
        elif c == "email_verified_at":
            sel_parts.append("NULL AS email_verified_at")
        else:
            sel_parts.append(f"'' AS {c}")
    sql = f"SELECT {', '.join(sel_parts)} FROM decision_makers {where} ORDER BY role_priority DESC, dm_key ASC {lim}"
    rows = []
    for r in conn.execute(sql).fetchall():
        d = dict(r)
        d["role_priority"] = int(d["role_priority"] or 0)
        d["dm_email"] = sanitize_dm_email(d.get("dm_email"))
        d["dm_phone"] = str(d.get("dm_phone") or "").strip()
        d["dm_linkedin_url"] = str(d.get("dm_linkedin_url") or "").strip()
        d["email_verification_status"] = normalize_verification_status(d.get("email_verification_status"))
        d["email_verified_at"] = str(d.get("email_verified_at") or "").strip() or None
        d["contact_source"] = str(d.get("contact_source") or "").strip()
        rows.append(d)
    conn.close()
    return rows


def load_sqlite_linkedin_profiles(
    db_path: Path,
    limit: int = 0,
    only_verified: bool = False,
) -> list[dict[str, object]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='linkedin_company_profiles'"
    ).fetchone()
    if not has_table:
        conn.close()
        return []
    where = ""
    if only_verified:
        st = ", ".join(f"'{s}'" for s in VERIFIED_STATUSES)
        where = f"WHERE piva IN (SELECT piva FROM companies WHERE website_resolution_status IN ({st}))"
    lim = f"LIMIT {int(limit)}" if limit > 0 else ""
    sql = f"SELECT {', '.join(LINKEDIN_PROFILE_COLS)} FROM linkedin_company_profiles {where} ORDER BY COALESCE(employee_count, 0) DESC, domain ASC {lim}"
    rows = []
    for r in conn.execute(sql).fetchall():
        d = dict(r)
        d["piva"] = d["piva"] if d.get("piva") else None
        for col in ("employee_count", "followers", "founded"):
            d[col] = int(d[col]) if d.get(col) is not None else None
        rows.append(d)
    conn.close()
    return rows


def load_sqlite_account_scores(
    db_path: Path,
    limit: int = 0,
    only_verified: bool = False,
) -> list[dict[str, object]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_scores'"
    ).fetchone()
    if not has_table:
        conn.close()
        return []
    where = ""
    if only_verified:
        st = ", ".join(f"'{s}'" for s in VERIFIED_STATUSES)
        where = f"WHERE piva IN (SELECT piva FROM companies WHERE website_resolution_status IN ({st}))"
    lim = f"LIMIT {int(limit)}" if limit > 0 else ""
    sql = f"SELECT {', '.join(ACCOUNT_SCORE_COLS)} FROM account_scores {where} ORDER BY priority_score DESC, piva ASC {lim}"
    rows = []
    for r in conn.execute(sql).fetchall():
        d = dict(r)
        d["signal_score"] = int(d["signal_score"] or 0)
        d["priority_score"] = int(d["priority_score"] or 0)
        rows.append(d)
    conn.close()
    return rows


def load_sqlite_account_intel(
    db_path: Path,
    limit: int = 0,
    only_verified: bool = False,
) -> list[dict[str, object]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_sales_intelligence'"
    ).fetchone()
    if not has_table:
        conn.close()
        return []
    where = ""
    if only_verified:
        st = ", ".join(f"'{s}'" for s in VERIFIED_STATUSES)
        where = f"WHERE piva IN (SELECT piva FROM companies WHERE website_resolution_status IN ({st}))"
    lim = f"LIMIT {int(limit)}" if limit > 0 else ""
    sql = f"SELECT {', '.join(ACCOUNT_INTEL_COLS)} FROM account_sales_intelligence {where} ORDER BY is_fresh_12m DESC, enriched_at DESC, piva ASC {lim}"
    rows = []
    for r in conn.execute(sql).fetchall():
        d = dict(r)
        for col in ACCOUNT_INTEL_BOOL_COLS:
            d[col] = bool(d[col])
        rows.append(d)
    conn.close()
    return rows


def sync_table_via_rest(
    rows: list[dict[str, object]],
    table: str,
    conflict_col: str,
    supabase_url: str,
    service_role_key: str,
    batch_size: int = 500,
) -> dict[str, int]:
    if not rows:
        return {"rows_synced": 0, "batches": 0}
    endpoint = f"{supabase_url.rstrip('/')}/rest/v1/{table}?on_conflict={conflict_col}"
    headers = {
        "apikey": service_role_key,
        "Authorization": f"Bearer {service_role_key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    sent = 0
    batches = 0
    with httpx.Client(timeout=60.0) as client:
        for i in range(0, len(rows), batch_size):
            chunk = [
                {k: (v.replace("\x00", "") if isinstance(v, str) else v) for k, v in row.items()}
                for row in rows[i : i + batch_size]
            ]
            resp = client.post(endpoint, headers=headers, json=chunk)
            resp.raise_for_status()
            sent += len(chunk)
            batches += 1
    return {"rows_synced": sent, "batches": batches}


def sync_via_rest(rows: list[dict[str, object]], supabase_url: str, service_role_key: str, batch_size: int = 500) -> dict[str, object]:
    res = sync_table_via_rest(rows, "companies", "piva", supabase_url, service_role_key, batch_size=batch_size)
    return {"mode": "postgrest_upsert", **res}


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync SQLite companies & site_signals to Supabase PostgreSQL.")
    parser.add_argument("--db", required=True, help="Path to local SQLite DB")
    parser.add_argument("--env-file", default="", help="Explicit .env file (e.g. .env.prod) to override default Sandbox .env")
    parser.add_argument("--via-rest", action="store_true", help="Push directly via Supabase PostgREST (uses SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY)")
    parser.add_argument("--export-sql-dir", default="", help="Optional directory to write chunked SQL upsert files")
    parser.add_argument("--batch-size", type=int, default=500, help="Batch size per request/chunk")
    parser.add_argument("--limit", type=int, default=0, help="Optional row limit (0 = all)")
    parser.add_argument("--only-with-website", action="store_true", help="Only sync rows that already have website_url")
    parser.add_argument("--only-verified", action="store_true", help="Only sync verified companies (PIVA_VERIFIED, LEGACY_VERIFIED, PMI_OPEN_DATA) and their site_signals")
    parser.add_argument("--companies-only", action="store_true", help="Skip syncing site_signals table")
    parser.add_argument("--sync-dms", action="store_true", help="Also sync decision_makers table (requires 002_add_decision_makers.sql)")
    parser.add_argument("--sync-linkedin", action="store_true", help="Also sync linkedin_company_profiles table (requires 003_add_linkedin_company_profiles.sql)")
    parser.add_argument("--sync-scores", action="store_true", help="Also sync account_scores table (requires 004_add_account_scores.sql)")
    parser.add_argument("--sync-intel", action="store_true", help="Also sync account_sales_intelligence table (requires 005_add_account_sales_intelligence.sql)")
    parser.add_argument("--dry-run", action="store_true", help="Build and audit payloads without writing to Supabase (also honors DRY_RUN=true)")
    args = parser.parse_args()

    load_local_env(env_file=args.env_file or None, override=bool(args.env_file))
    dry_run = bool(args.dry_run) or os.getenv("DRY_RUN", "").strip().lower() in ("1", "true", "yes")

    db_path = Path(args.db)
    rows = load_sqlite_companies(
        db_path,
        limit=args.limit,
        only_with_website=args.only_with_website,
        only_verified=args.only_verified,
    )

    if args.export_sql_dir:
        out_dir = Path(args.export_sql_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        files = 0
        for idx, i in enumerate(range(0, len(rows), args.batch_size), start=1):
            sql = build_upsert_sql(rows[i : i + args.batch_size])
            (out_dir / f"chunk_{idx:03d}.sql").write_text(sql, encoding="utf-8")
            files += 1
        print(json.dumps({"mode": "export_sql", "rows": len(rows), "files": files, "dir": str(out_dir)}, indent=2))
        return

    if args.via_rest:
        url = os.getenv("SUPABASE_URL", "").strip()
        key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
        if not dry_run and (not url or not key):
            raise SystemExit("Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY environment variables (or .env) first.")
        target_host = urlparse(url).hostname or "" if url else "dry_run_no_host"
        sig_rows = load_sqlite_site_signals(db_path, limit=args.limit, only_verified=args.only_verified) if not args.companies_only else []
        dm_rows = load_sqlite_decision_makers(db_path, limit=args.limit, only_verified=args.only_verified) if args.sync_dms else []
        li_rows = load_sqlite_linkedin_profiles(db_path, limit=args.limit, only_verified=args.only_verified) if args.sync_linkedin else []
        sc_rows = load_sqlite_account_scores(db_path, limit=args.limit, only_verified=args.only_verified) if args.sync_scores else []
        intel_rows = load_sqlite_account_intel(db_path, limit=args.limit, only_verified=args.only_verified) if args.sync_intel else []

        if dry_run:
            status_counts: dict[str, int] = {}
            for r in dm_rows:
                st = str(r.get("email_verification_status") or "UNVERIFIED")
                status_counts[st] = status_counts.get(st, 0) + 1
            pec_leaks = {
                "companies_company_email": sum(1 for r in rows if PEC_EMAIL_RE.search(str(r.get("company_email") or ""))),
                "decision_makers_dm_email": sum(1 for r in dm_rows if PEC_EMAIL_RE.search(str(r.get("dm_email") or ""))),
            }
            print(
                json.dumps(
                    {
                        "mode": "dry_run",
                        "target_host": target_host,
                        "only_verified": args.only_verified,
                        "companies_planned": len(rows),
                        "site_signals_planned": len(sig_rows),
                        "decision_makers_planned": len(dm_rows),
                        "linkedin_profiles_planned": len(li_rows),
                        "account_scores_planned": len(sc_rows),
                        "account_intel_planned": len(intel_rows),
                        "dm_contact_stats": {
                            "dm_email_filled": sum(1 for r in dm_rows if r.get("dm_email")),
                            "dm_phone_filled": sum(1 for r in dm_rows if r.get("dm_phone")),
                            "dm_linkedin_url_filled": sum(1 for r in dm_rows if r.get("dm_linkedin_url")),
                            "by_email_verification_status": status_counts,
                        },
                        "pec_leaks": pec_leaks,
                    },
                    indent=2,
                )
            )
            return

        comp_res = sync_table_via_rest(rows, "companies", "piva", url, key, batch_size=args.batch_size)
        sig_res = sync_table_via_rest(sig_rows, "site_signals", "domain", url, key, batch_size=args.batch_size) if sig_rows else {"rows_synced": 0, "batches": 0}
        dm_res = sync_table_via_rest(dm_rows, "decision_makers", "dm_key", url, key, batch_size=args.batch_size) if dm_rows else {"rows_synced": 0, "batches": 0}
        li_res = sync_table_via_rest(li_rows, "linkedin_company_profiles", "domain", url, key, batch_size=args.batch_size) if li_rows else {"rows_synced": 0, "batches": 0}
        sc_res = sync_table_via_rest(sc_rows, "account_scores", "piva", url, key, batch_size=args.batch_size) if sc_rows else {"rows_synced": 0, "batches": 0}
        intel_res = sync_table_via_rest(intel_rows, "account_sales_intelligence", "piva", url, key, batch_size=args.batch_size) if intel_rows else {"rows_synced": 0, "batches": 0}
        print(
            json.dumps(
                {
                    "mode": "postgrest_upsert",
                    "target_host": target_host,
                    "only_verified": args.only_verified,
                    "companies_synced": comp_res["rows_synced"],
                    "site_signals_synced": sig_res["rows_synced"],
                    "decision_makers_synced": dm_res["rows_synced"],
                    "linkedin_profiles_synced": li_res["rows_synced"],
                    "account_scores_synced": sc_res["rows_synced"],
                    "account_intel_synced": intel_res["rows_synced"],
                    "batches": comp_res["batches"] + sig_res["batches"] + dm_res["batches"] + li_res["batches"] + sc_res["batches"] + intel_res["batches"],
                },
                indent=2,
            )
        )
        return

    raise SystemExit("Specify either --via-rest or --export-sql-dir.")


if __name__ == "__main__":
    main()
