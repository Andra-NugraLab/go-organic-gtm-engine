"""Relational storage layer (SQLite with Postgres-compatible schema)."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

EMAIL_VERIFICATION_STATUSES = frozenset({
    "UNVERIFIED",
    "VALID",
    "CATCH_ALL",
    "INVALID",
    "SUPPRESSED",
})

PEC_EMAIL_RE = re.compile(
    r"(?:@[^\s@]*\bpec\b|@pec[-.]|@(?:legalmail|postecert|arubapec|gigapec|lamiapec|prontopec|infopec)\.|prontopec|gpdp\.it)",
    re.I,
)


def sanitize_dm_email(val: object) -> str:
    """Return lowercased non-PEC email or empty string if invalid/PEC."""
    s = str(val or "").strip().lower()
    if not s or "@" not in s or any(ch.isspace() for ch in s):
        return ""
    if PEC_EMAIL_RE.search(s):
        return ""
    local, _, dom = s.partition("@")
    if not local or "." not in dom:
        return ""
    return s


def normalize_verification_status(val: object) -> str:
    """Normalize verification status into allowed enum values."""
    s = str(val or "").strip().upper()
    return s if s in EMAIL_VERIFICATION_STATUSES else "UNVERIFIED"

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
    website_resolution_status TEXT NOT NULL DEFAULT 'PENDING',
    website_match_confidence TEXT DEFAULT '',
    email_verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
    email_verified_at TEXT,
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

CREATE TABLE IF NOT EXISTS decision_makers (
    dm_key TEXT PRIMARY KEY,
    piva TEXT NOT NULL,
    domain TEXT,
    full_name TEXT NOT NULL,
    role_title TEXT NOT NULL,
    role_priority INTEGER NOT NULL DEFAULT 0,
    source_type TEXT NOT NULL,
    source_url TEXT NOT NULL,
    evidence_snippet TEXT,
    dm_email TEXT NOT NULL DEFAULT '',
    dm_phone TEXT NOT NULL DEFAULT '',
    dm_linkedin_url TEXT NOT NULL DEFAULT '',
    email_verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
    email_verified_at TEXT,
    contact_source TEXT NOT NULL DEFAULT '',
    extracted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS linkedin_company_profiles (
    domain TEXT PRIMARY KEY,
    piva TEXT,
    slug TEXT NOT NULL,
    company_name TEXT,
    linkedin_url TEXT,
    employee_count INTEGER,
    company_size TEXT,
    followers INTEGER,
    industry TEXT,
    headquarters TEXT,
    founded INTEGER,
    specialties TEXT,
    enriched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_scores (
    piva TEXT PRIMARY KEY,
    domain TEXT,
    icp_tier TEXT NOT NULL,
    icp_fit_reason TEXT NOT NULL,
    signal_score INTEGER NOT NULL DEFAULT 0,
    priority_score INTEGER NOT NULL DEFAULT 0,
    signal_tags TEXT NOT NULL DEFAULT '[]',
    signal_reasons TEXT NOT NULL,
    primary_signal_code TEXT NOT NULL,
    recommended_angle TEXT NOT NULL,
    outreach_readiness TEXT NOT NULL,
    missing_enrichment TEXT NOT NULL DEFAULT '[]',
    scored_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_sales_intelligence (
    piva TEXT PRIMARY KEY,
    domain TEXT,
    icp_fit_flag TEXT NOT NULL,
    fit_reason TEXT NOT NULL,
    signal_code TEXT NOT NULL,
    signal_summary TEXT NOT NULL,
    evidence_date TEXT NOT NULL,
    signal_source_url TEXT NOT NULL,
    why_now TEXT NOT NULL,
    momentum_type TEXT NOT NULL DEFAULT 'NONE',
    momentum_summary TEXT NOT NULL DEFAULT '',
    momentum_source_url TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    observed_at TEXT NOT NULL,
    is_fresh_12m INTEGER NOT NULL DEFAULT 0,
    intel_source TEXT NOT NULL DEFAULT 'BATCH_E5_HYBRID',
    enriched_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(SCHEMA_SQL)
    # Safe idempotent migration for existing DBs
    cols = {row[1] for row in conn.execute("PRAGMA table_info(companies)").fetchall()}
    if "website_resolution_status" not in cols:
        conn.execute("ALTER TABLE companies ADD COLUMN website_resolution_status TEXT NOT NULL DEFAULT 'PENDING'")
    if "website_match_confidence" not in cols:
        conn.execute("ALTER TABLE companies ADD COLUMN website_match_confidence TEXT DEFAULT ''")
    if "email_verification_status" not in cols:
        conn.execute("ALTER TABLE companies ADD COLUMN email_verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED'")
    if "email_verified_at" not in cols:
        conn.execute("ALTER TABLE companies ADD COLUMN email_verified_at TEXT")

    dm_cols = {row[1] for row in conn.execute("PRAGMA table_info(decision_makers)").fetchall()}
    if "dm_email" not in dm_cols:
        conn.execute("ALTER TABLE decision_makers ADD COLUMN dm_email TEXT NOT NULL DEFAULT ''")
    if "dm_phone" not in dm_cols:
        conn.execute("ALTER TABLE decision_makers ADD COLUMN dm_phone TEXT NOT NULL DEFAULT ''")
    if "dm_linkedin_url" not in dm_cols:
        conn.execute("ALTER TABLE decision_makers ADD COLUMN dm_linkedin_url TEXT NOT NULL DEFAULT ''")
    if "email_verification_status" not in dm_cols:
        conn.execute("ALTER TABLE decision_makers ADD COLUMN email_verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED'")
    if "email_verified_at" not in dm_cols:
        conn.execute("ALTER TABLE decision_makers ADD COLUMN email_verified_at TEXT")
    if "contact_source" not in dm_cols:
        conn.execute("ALTER TABLE decision_makers ADD COLUMN contact_source TEXT NOT NULL DEFAULT ''")
    conn.commit()
    return conn


def upsert_companies(conn: sqlite3.Connection, records: Iterable[dict[str, object]]) -> int:
    now = utc_now_iso()
    rows = []
    for r in records:
        w = str(r.get("website_url", "") or "").strip()
        default_res_status = "LEGACY_VERIFIED" if w else "PENDING"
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
                w,
                r.get("domain", ""),
                r.get("company_email", ""),
                r.get("company_phone", ""),
                r.get("phone_type", ""),
                r.get("website_resolution_status", default_res_status),
                r.get("website_match_confidence", ""),
                normalize_verification_status(r.get("email_verification_status")),
                (str(r.get("email_verified_at") or "").strip() or None),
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
        phone_type, website_resolution_status, website_match_confidence,
        email_verification_status, email_verified_at,
        source, created_at, updated_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(piva) DO UPDATE SET
        company_name=COALESCE(NULLIF(excluded.company_name, ''), companies.company_name),
        legal_form=COALESCE(NULLIF(excluded.legal_form, ''), companies.legal_form),
        province_code=COALESCE(NULLIF(excluded.province_code, ''), companies.province_code),
        province_name=COALESCE(NULLIF(excluded.province_name, ''), companies.province_name),
        region=COALESCE(NULLIF(excluded.region, ''), companies.region),
        sector_cluster=COALESCE(NULLIF(excluded.sector_cluster, ''), companies.sector_cluster),
        ateco_2025=COALESCE(NULLIF(excluded.ateco_2025, ''), companies.ateco_2025),
        soa_categories=COALESCE(NULLIF(excluded.soa_categories, ''), companies.soa_categories),
        max_soa_classifica=COALESCE(NULLIF(excluded.max_soa_classifica, ''), companies.max_soa_classifica),
        estimated_min_eur=MAX(excluded.estimated_min_eur, companies.estimated_min_eur),
        website_url=COALESCE(NULLIF(excluded.website_url, ''), companies.website_url),
        domain=COALESCE(NULLIF(excluded.domain, ''), companies.domain),
        company_email=COALESCE(NULLIF(excluded.company_email, ''), companies.company_email),
        company_phone=COALESCE(NULLIF(excluded.company_phone, ''), companies.company_phone),
        phone_type=COALESCE(NULLIF(excluded.phone_type, ''), companies.phone_type),
        website_resolution_status=CASE
            WHEN NULLIF(excluded.website_url, '') IS NOT NULL THEN excluded.website_resolution_status
            ELSE companies.website_resolution_status
        END,
        website_match_confidence=COALESCE(NULLIF(excluded.website_match_confidence, ''), companies.website_match_confidence),
        email_verification_status=CASE
            WHEN excluded.email_verification_status <> 'UNVERIFIED' THEN excluded.email_verification_status
            ELSE companies.email_verification_status
        END,
        email_verified_at=COALESCE(NULLIF(excluded.email_verified_at, ''), companies.email_verified_at),
        updated_at=excluded.updated_at
    """
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def update_website_resolution(
    conn: sqlite3.Connection,
    updates: Iterable[dict[str, str]],
) -> int:
    now = utc_now_iso()
    rows = [
        (
            u.get("website_url", ""),
            u.get("domain", ""),
            u["website_resolution_status"],
            u.get("website_match_confidence", ""),
            now,
            u["piva"],
        )
        for u in updates
    ]
    sql = """
    UPDATE companies
    SET website_url = ?,
        domain = ?,
        website_resolution_status = ?,
        website_match_confidence = ?,
        updated_at = ?
    WHERE piva = ?
      AND website_resolution_status NOT IN ('LEGACY_VERIFIED', 'PMI_OPEN_DATA')
    """
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def update_companies_from_crawl(
    conn: sqlite3.Connection,
    updates: Iterable[dict[str, str]],
) -> int:
    """Non-destructively fill company_email, company_phone, phone_type when empty."""
    now = utc_now_iso()
    rows = [
        (
            u.get("company_email", "") or "",
            u.get("company_phone", "") or "",
            u.get("company_phone", "") or "",
            u.get("phone_type", "") or "",
            now,
            u["piva"],
        )
        for u in updates
        if u.get("piva")
    ]
    if not rows:
        return 0
    sql = """
    UPDATE companies
    SET company_email = COALESCE(NULLIF(company_email, ''), ?),
        company_phone = COALESCE(NULLIF(company_phone, ''), ?),
        phone_type = CASE
            WHEN (company_phone IS NULL OR company_phone = '') AND NULLIF(?, '') IS NOT NULL THEN ?
            ELSE phone_type
        END,
        updated_at = ?
    WHERE piva = ?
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


def upsert_decision_makers(conn: sqlite3.Connection, records: Iterable[dict[str, object]]) -> int:
    now = utc_now_iso()
    rows = []
    for r in records:
        rows.append(
            (
                r["dm_key"],
                r["piva"],
                r.get("domain", "") or "",
                r["full_name"],
                r["role_title"],
                int(r.get("role_priority", 0) or 0),
                r.get("source_type", "GOVERNANCE_PDF"),
                r.get("source_url", ""),
                r.get("evidence_snippet", "") or "",
                sanitize_dm_email(r.get("dm_email")),
                str(r.get("dm_phone", "") or "").strip(),
                str(r.get("dm_linkedin_url", "") or "").strip(),
                normalize_verification_status(r.get("email_verification_status")),
                (str(r.get("email_verified_at") or "").strip() or None),
                str(r.get("contact_source", "") or "").strip(),
                r.get("extracted_at", now),
            )
        )
    if not rows:
        return 0
    sql = """
    INSERT INTO decision_makers (
        dm_key, piva, domain, full_name, role_title, role_priority,
        source_type, source_url, evidence_snippet,
        dm_email, dm_phone, dm_linkedin_url,
        email_verification_status, email_verified_at, contact_source,
        extracted_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(dm_key) DO UPDATE SET
        domain=COALESCE(NULLIF(excluded.domain, ''), decision_makers.domain),
        role_title=CASE
            WHEN excluded.role_priority >= decision_makers.role_priority THEN excluded.role_title
            ELSE decision_makers.role_title
        END,
        role_priority=MAX(excluded.role_priority, decision_makers.role_priority),
        source_type=CASE
            WHEN excluded.role_priority >= decision_makers.role_priority THEN excluded.source_type
            ELSE decision_makers.source_type
        END,
        source_url=CASE
            WHEN excluded.role_priority >= decision_makers.role_priority THEN excluded.source_url
            ELSE decision_makers.source_url
        END,
        evidence_snippet=CASE
            WHEN excluded.role_priority >= decision_makers.role_priority THEN excluded.evidence_snippet
            ELSE decision_makers.evidence_snippet
        END,
        dm_email=COALESCE(NULLIF(excluded.dm_email, ''), decision_makers.dm_email),
        dm_phone=COALESCE(NULLIF(excluded.dm_phone, ''), decision_makers.dm_phone),
        dm_linkedin_url=COALESCE(NULLIF(excluded.dm_linkedin_url, ''), decision_makers.dm_linkedin_url),
        email_verification_status=CASE
            WHEN excluded.email_verification_status <> 'UNVERIFIED' THEN excluded.email_verification_status
            ELSE decision_makers.email_verification_status
        END,
        email_verified_at=COALESCE(NULLIF(excluded.email_verified_at, ''), decision_makers.email_verified_at),
        contact_source=COALESCE(NULLIF(excluded.contact_source, ''), decision_makers.contact_source),
        extracted_at=excluded.extracted_at
    """
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def upsert_linkedin_company_profiles(
    conn: sqlite3.Connection,
    records: Iterable[dict[str, object]],
) -> int:
    now = utc_now_iso()
    rows = []
    for r in records:
        rows.append(
            (
                r["domain"],
                r.get("piva", "") or "",
                r["slug"],
                r.get("company_name", "") or "",
                r.get("linkedin_url", "") or "",
                int(r["employee_count"]) if r.get("employee_count") is not None else None,
                r.get("company_size", "") or "",
                int(r["followers"]) if r.get("followers") is not None else None,
                r.get("industry", "") or "",
                r.get("headquarters", "") or "",
                int(r["founded"]) if r.get("founded") is not None else None,
                r.get("specialties", "") or "",
                r.get("enriched_at", now),
            )
        )
    if not rows:
        return 0
    sql = """
    INSERT INTO linkedin_company_profiles (
        domain, piva, slug, company_name, linkedin_url,
        employee_count, company_size, followers, industry,
        headquarters, founded, specialties, enriched_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(domain) DO UPDATE SET
        piva=COALESCE(NULLIF(excluded.piva, ''), linkedin_company_profiles.piva),
        slug=excluded.slug,
        company_name=COALESCE(NULLIF(excluded.company_name, ''), linkedin_company_profiles.company_name),
        linkedin_url=COALESCE(NULLIF(excluded.linkedin_url, ''), linkedin_company_profiles.linkedin_url),
        employee_count=COALESCE(excluded.employee_count, linkedin_company_profiles.employee_count),
        company_size=COALESCE(NULLIF(excluded.company_size, ''), linkedin_company_profiles.company_size),
        followers=COALESCE(excluded.followers, linkedin_company_profiles.followers),
        industry=COALESCE(NULLIF(excluded.industry, ''), linkedin_company_profiles.industry),
        headquarters=COALESCE(NULLIF(excluded.headquarters, ''), linkedin_company_profiles.headquarters),
        founded=COALESCE(excluded.founded, linkedin_company_profiles.founded),
        specialties=COALESCE(NULLIF(excluded.specialties, ''), linkedin_company_profiles.specialties),
        enriched_at=excluded.enriched_at
    """
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def upsert_account_scores(
    conn: sqlite3.Connection,
    records: Iterable[dict[str, object]],
) -> int:
    now = utc_now_iso()
    rows = [
        (
            r["piva"],
            r.get("domain", "") or "",
            r["icp_tier"],
            r["icp_fit_reason"],
            int(r.get("signal_score", 0) or 0),
            int(r.get("priority_score", 0) or 0),
            r.get("signal_tags", "[]") or "[]",
            r["signal_reasons"],
            r["primary_signal_code"],
            r["recommended_angle"],
            r["outreach_readiness"],
            r.get("missing_enrichment", "[]") or "[]",
            r.get("scored_at", now),
        )
        for r in records
    ]
    if not rows:
        return 0
    sql = """
    INSERT INTO account_scores (
        piva, domain, icp_tier, icp_fit_reason, signal_score, priority_score,
        signal_tags, signal_reasons, primary_signal_code, recommended_angle,
        outreach_readiness, missing_enrichment, scored_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(piva) DO UPDATE SET
        domain=excluded.domain,
        icp_tier=excluded.icp_tier,
        icp_fit_reason=excluded.icp_fit_reason,
        signal_score=excluded.signal_score,
        priority_score=excluded.priority_score,
        signal_tags=excluded.signal_tags,
        signal_reasons=excluded.signal_reasons,
        primary_signal_code=excluded.primary_signal_code,
        recommended_angle=excluded.recommended_angle,
        outreach_readiness=excluded.outreach_readiness,
        missing_enrichment=excluded.missing_enrichment,
        scored_at=excluded.scored_at
    """
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def upsert_account_sales_intelligence(
    conn: sqlite3.Connection,
    records: Iterable[dict[str, object]],
) -> int:
    now = utc_now_iso()
    rows = [
        (
            r["piva"],
            r.get("domain", "") or "",
            r["icp_fit_flag"],
            r["fit_reason"],
            r["signal_code"],
            r["signal_summary"],
            r["evidence_date"],
            r["signal_source_url"],
            r["why_now"],
            r.get("momentum_type", "NONE") or "NONE",
            r.get("momentum_summary", "") or "",
            r.get("momentum_source_url", "") or "",
            r.get("published_at", "") or "",
            r.get("observed_at", now) or now,
            int(bool(r.get("is_fresh_12m", False))),
            r.get("intel_source", "BATCH_E5_HYBRID") or "BATCH_E5_HYBRID",
            r.get("enriched_at", now) or now,
        )
        for r in records
    ]
    if not rows:
        return 0
    sql = """
    INSERT INTO account_sales_intelligence (
        piva, domain, icp_fit_flag, fit_reason, signal_code, signal_summary,
        evidence_date, signal_source_url, why_now, momentum_type,
        momentum_summary, momentum_source_url, published_at, observed_at,
        is_fresh_12m, intel_source, enriched_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(piva) DO UPDATE SET
        domain=excluded.domain,
        icp_fit_flag=excluded.icp_fit_flag,
        fit_reason=excluded.fit_reason,
        signal_code=excluded.signal_code,
        signal_summary=excluded.signal_summary,
        evidence_date=excluded.evidence_date,
        signal_source_url=excluded.signal_source_url,
        why_now=excluded.why_now,
        momentum_type=excluded.momentum_type,
        momentum_summary=excluded.momentum_summary,
        momentum_source_url=excluded.momentum_source_url,
        published_at=excluded.published_at,
        observed_at=excluded.observed_at,
        is_fresh_12m=excluded.is_fresh_12m,
        intel_source=excluded.intel_source,
        enriched_at=excluded.enriched_at
    """
    with conn:
        conn.executemany(sql, rows)
    return len(rows)
