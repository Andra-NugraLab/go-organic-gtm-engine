"""Relational storage layer (SQLite with Postgres-compatible schema)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS companies (
    piva TEXT PRIMARY KEY,
    company_name TEXT NOT NULL,
    legal_form TEXT,
    is_consortium INTEGER NOT NULL DEFAULT 0,
    province_code TEXT,
    province_name TEXT,
    region TEXT,
    sector_cluster TEXT,
    ateco_2025 TEXT,
    soa_categories TEXT,
    max_soa_classifica TEXT,
    estimated_min_eur INTEGER NOT NULL DEFAULT 0,
    website_url TEXT,
    domain TEXT,
    company_email TEXT,
    company_phone TEXT,
    phone_type TEXT,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS site_signals (
    domain TEXT PRIMARY KEY,
    piva TEXT,
    reachable INTEGER NOT NULL DEFAULT 0,
    http_status INTEGER,
    piva_footer_match INTEGER NOT NULL DEFAULT 0,
    has_schema_jsonld INTEGER NOT NULL DEFAULT 0,
    blocks_ai_crawlers INTEGER NOT NULL DEFAULT 0,
    running_google_ads INTEGER NOT NULL DEFAULT 0,
    running_meta_ads INTEGER NOT NULL DEFAULT 0,
    incumbent_agency TEXT,
    governance_pdf_urls TEXT,
    linkedin_urls TEXT,
    emails_found TEXT,
    phones_found TEXT,
    signal_score INTEGER NOT NULL DEFAULT 0,
    crawled_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS suppressions (
    email TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def upsert_companies(conn: sqlite3.Connection, records: Iterable[dict[str, object]]) -> int:
    now = utc_now_iso()
    rows = []
    for r in records:
        rows.append(
            (
                r["piva"],
                r["company_name"],
                r.get("legal_form", ""),
                int(bool(r.get("is_consortium", False))),
                r.get("province_code", ""),
                r.get("province_name", ""),
                r.get("region", ""),
                r.get("sector_cluster", ""),
                r.get("ateco_2025", ""),
                r.get("soa_categories", ""),
                r.get("max_soa_classifica", ""),
                int(r.get("estimated_min_eur", 0) or 0),
                r.get("website_url", ""),
                r.get("domain", ""),
                r.get("company_email", ""),
                r.get("company_phone", ""),
                r.get("phone_type", ""),
                r.get("source", "anac_soa_v2"),
                now,
                now,
            )
        )
    sql = """
    INSERT INTO companies (
        piva, company_name, legal_form, is_consortium, province_code, province_name,
        region, sector_cluster, ateco_2025, soa_categories, max_soa_classifica,
        estimated_min_eur, website_url, domain, company_email, company_phone,
        phone_type, source, created_at, updated_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(piva) DO UPDATE SET
        company_name=excluded.company_name,
        legal_form=excluded.legal_form,
        is_consortium=excluded.is_consortium,
        province_code=excluded.province_code,
        province_name=excluded.province_name,
        region=excluded.region,
        sector_cluster=excluded.sector_cluster,
        soa_categories=excluded.soa_categories,
        max_soa_classifica=excluded.max_soa_classifica,
        estimated_min_eur=excluded.estimated_min_eur,
        source=excluded.source,
        updated_at=excluded.updated_at
    """
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def upsert_site_signals(conn: sqlite3.Connection, records: Iterable[dict[str, object]]) -> int:
    now = utc_now_iso()
    rows = []
    for r in records:
        rows.append(
            (
                r["domain"],
                r.get("piva", ""),
                int(bool(r.get("reachable", False))),
                r.get("http_status"),
                int(bool(r.get("piva_footer_match", False))),
                int(bool(r.get("has_schema_jsonld", False))),
                int(bool(r.get("blocks_ai_crawlers", False))),
                int(bool(r.get("running_google_ads", False))),
                int(bool(r.get("running_meta_ads", False))),
                r.get("incumbent_agency", ""),
                r.get("governance_pdf_urls", ""),
                r.get("linkedin_urls", ""),
                r.get("emails_found", ""),
                r.get("phones_found", ""),
                int(r.get("signal_score", 0) or 0),
                r.get("crawled_at", now),
            )
        )
    sql = """
    INSERT INTO site_signals (
        domain, piva, reachable, http_status, piva_footer_match,
        has_schema_jsonld, blocks_ai_crawlers, running_google_ads,
        running_meta_ads, incumbent_agency, governance_pdf_urls,
        linkedin_urls, emails_found, phones_found, signal_score, crawled_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(domain) DO UPDATE SET
        piva=excluded.piva,
        reachable=excluded.reachable,
        http_status=excluded.http_status,
        piva_footer_match=excluded.piva_footer_match,
        has_schema_jsonld=excluded.has_schema_jsonld,
        blocks_ai_crawlers=excluded.blocks_ai_crawlers,
        running_google_ads=excluded.running_google_ads,
        running_meta_ads=excluded.running_meta_ads,
        incumbent_agency=excluded.incumbent_agency,
        governance_pdf_urls=excluded.governance_pdf_urls,
        linkedin_urls=excluded.linkedin_urls,
        emails_found=excluded.emails_found,
        phones_found=excluded.phones_found,
        signal_score=excluded.signal_score,
        crawled_at=excluded.crawled_at
    """
    with conn:
        conn.executemany(sql, rows)
    return len(rows)
