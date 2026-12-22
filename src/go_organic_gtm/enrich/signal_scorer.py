"""Reverse-engineered Claygent 7-field validator, explainable signal attribution & scorer."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from go_organic_gtm.db import init_db, upsert_account_scores

VERIFIED_STATUSES = ("PIVA_VERIFIED", "LEGACY_VERIFIED", "PMI_OPEN_DATA")

TIER_1_EMAIL_PREFIXES = (
    "commerciale", "vendite", "preventivi", "direzione", "marketing",
    "ufficiocommerciale", "ufficio.commerciale", "sales", "export",
    "clienti", "orders", "ordini",
)

MKT_SALES_ROLE_KEYWORDS = (
    "marketing", "cmo", "digital", "sales", "commerciale", "vendite",
    "business development", "sviluppo commerciale", "cco", "comunicazione",
)

CSUITE_OWNER_ROLE_KEYWORDS = (
    "ceo", "amministratore", "presidente", "legale rappresentante",
    "titolare", "fondatore", "owner", "managing director", "direttore generale",
)

RECOMMENDED_ANGLES = {
    "SITE_UNREACHABLE": "Verify the live corporate domain and primary contact before pitching search or AI visibility work.",
    "AI_CRAWLER_BLOCKED": "Show that the site currently blocks AI assistants like ChatGPT and Perplexity from reading their offer, losing qualified B2B inquiries before sales hears about them.",
    "PAID_ADS_ORGANIC_GAP": "Lead with paid spend efficiency: they already buy ads today, so strengthening organic search and AI answer visibility lowers acquisition cost on high-intent B2B buyers.",
    "AI_SEARCH_SCHEMA_GAP": "Show how making their services and catalog clearer for Google and AI assistants helps procurement teams and technical buyers find them first.",
    "BROCHURE_AGENCY_SITE": "Position a diagnostic audit alongside their current agency's brochure site, focusing on missed organic and AI-assisted B2B demand rather than criticizing design.",
    "ACTIVE_PAID_ADVERTISER": "Anchor on their active ad budget: pair paid campaigns with compounding organic and AI search demand so pipeline does not rely only on ad clicks.",
    "MIDMARKET_BASELINE_FIT": "Offer a focused Demand Opportunity Map showing where Italian B2B buyers search for their category across Google and AI assistants today.",
}

BANNED_WHY_NOW_TOKENS = (
    "sku",
    "dati strutturati",
    "json-ld",
    "schema",
    "\u2014",  # em-dash
)


class ClaySignalRecord(BaseModel):
    """Strict 7-field schema replicating Go/Organic Claygent output with QA gates."""

    icp_fit_flag: Literal["MID_B2B_FIT", "ENTERPRISE_GROUP_CHECK", "LOW_FIT"]
    fit_reason: str = Field(min_length=15, max_length=400)
    signal_code: Literal[
        "AI_CRAWLER_BLOCKED",
        "PAID_ADS_ORGANIC_GAP",
        "AI_SEARCH_SCHEMA_GAP",
        "BROCHURE_AGENCY_SITE",
        "COMMERCIAL_MOMENTUM",
    ]
    signal_summary: str = Field(min_length=10, max_length=300)
    evidence_date: str = Field(description="YYYY-MM-DD within 12 months or EVERGREEN_SITE_STATE")
    signal_source_url: str = Field(min_length=10)
    why_now: str = Field(min_length=20, max_length=360)

    @field_validator("signal_source_url")
    @classmethod
    def check_url(cls, v: str) -> str:
        s = v.strip()
        if not s.lower().startswith(("http://", "https://")):
            raise ValueError("signal_source_url must start with http:// or https://")
        return s

    @field_validator("evidence_date")
    @classmethod
    def check_freshness_gate(cls, v: str) -> str:
        s = v.strip()
        if s == "EVERGREEN_SITE_STATE":
            return s
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            raise ValueError("evidence_date must be YYYY-MM-DD or EVERGREEN_SITE_STATE")
        parsed = date.fromisoformat(s)
        cutoff = date.today() - timedelta(days=366)
        if parsed < cutoff:
            raise ValueError(f"evidence_date {s} fails 12-month freshness gate (cutoff {cutoff})")
        return s

    @field_validator("why_now")
    @classmethod
    def check_banned_jargon(cls, v: str) -> str:
        low = v.lower()
        for tok in BANNED_WHY_NOW_TOKENS:
            if tok in low:
                raise ValueError(f"why_now contains banned token: {tok!r}")
        return v.strip()


def score_account_signals(
    *,
    has_schema_jsonld: bool,
    blocks_ai_crawlers: bool,
    running_google_ads: bool,
    running_meta_ads: bool,
    incumbent_agency: str,
    has_tier1_commercial_email: bool,
    has_governance_pdf: bool,
    high_revenue_or_soa_tier: bool,
) -> int:
    """Compute deterministic 0-100 B2B SEO / AI Search opportunity score."""
    score = 0
    if not has_schema_jsonld:
        score += 25
    if blocks_ai_crawlers:
        score += 15
    if running_google_ads or running_meta_ads:
        score += 20
    if incumbent_agency.strip():
        score += 10
    if has_tier1_commercial_email:
        score += 10
    if has_governance_pdf:
        score += 10
    if high_revenue_or_soa_tier:
        score += 10
    return min(score, 100)


def _parse_json_list(raw: object) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    s = str(raw).strip()
    if not s or s == "[]":
        return []
    try:
        parsed = json.loads(s)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    return [s]


def _has_tier1_email(emails: list[str]) -> bool:
    for em in emails:
        if "@" not in em:
            continue
        local = em.split("@", 1)[0].strip().lower()
        if any(local == p or local.startswith(p) for p in TIER_1_EMAIL_PREFIXES):
            return True
    return False


def _format_eur_short(val: int) -> str:
    if val >= 1_000_000:
        return f"EUR {val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"EUR {val // 1_000}K"
    return ""


def explain_account_signals(
    company: dict[str, Any],
    site_signal: dict[str, Any] | None = None,
    linkedin_profile: dict[str, Any] | None = None,
    decision_makers: list[dict[str, Any]] | None = None,
    sales_intel: dict[str, Any] | None = None,
) -> dict[str, object]:
    """Build deterministic explainable GTM signal attribution, ICP tier & gap flags."""
    piva = str(company.get("piva") or "").strip()
    domain = str(company.get("domain") or (site_signal or {}).get("domain") or "").strip()
    sector = str(company.get("sector_cluster") or "").strip()
    region = str(company.get("region") or "").strip()
    est_eur = int(company.get("estimated_min_eur") or 0)
    soa_cls = str(company.get("max_soa_classifica") or "").strip()
    company_email = str(company.get("company_email") or "").strip()
    company_phone = str(company.get("company_phone") or "").strip()

    li = linkedin_profile or {}
    emp_count = int(li.get("employee_count") or 0) if li.get("employee_count") is not None else 0
    company_size = str(li.get("company_size") or "").strip()

    if est_eur >= 10_000_000 or emp_count >= 100:
        icp_tier = "TIER_1_MIDMARKET_10M"
        tier_pts = 35
    elif est_eur >= 5_000_000 or emp_count >= 50:
        icp_tier = "TIER_2_MIDMARKET_5M"
        tier_pts = 25
    elif est_eur >= 1_500_000 or emp_count >= 20:
        icp_tier = "TIER_3_CORE_B2B"
        tier_pts = 15
    else:
        icp_tier = "TIER_4_SMB_OR_UNKNOWN"
        tier_pts = 5

    fit_parts: list[str] = []
    if sector:
        fit_parts.append(sector)
    if est_eur > 0:
        rev_txt = f"est >= {_format_eur_short(est_eur)}"
        if soa_cls:
            rev_txt += f" (SOA {soa_cls})"
        fit_parts.append(rev_txt)
    if emp_count > 0:
        fit_parts.append(f"{emp_count} LinkedIn emp")
    elif company_size:
        fit_parts.append(f"size {company_size}")
    if region:
        fit_parts.append(region)
    icp_fit_reason = " | ".join(fit_parts) if fit_parts else "Verified Italian B2B account (pending firmographics)"

    sig = site_signal or {}
    reachable = bool(sig.get("reachable"))
    sig_emails = _parse_json_list(sig.get("emails_found"))
    gov_pdfs = _parse_json_list(sig.get("governance_pdf_urls"))
    li_urls = _parse_json_list(sig.get("linkedin_urls"))
    has_li_company_url = bool(li.get("linkedin_url")) or any("linkedin.com/company" in u.lower() for u in li_urls)

    has_email = bool(company_email or sig_emails)
    has_phone = bool(company_phone or _parse_json_list(sig.get("phones_found")))

    dms = decision_makers or []
    has_any_dm = len(dms) > 0
    has_personal_li_dm = any(
        "linkedin.com/in/" in str(d.get("dm_linkedin_url") or "").lower()
        or "linkedin.com/in/" in str(d.get("source_url") or "").lower()
        for d in dms
    )
    has_mkt_sales_dm = any(
        any(k in str(d.get("role_title") or "").lower() for k in MKT_SALES_ROLE_KEYWORDS)
        for d in dms
    )
    has_priority_dm = has_mkt_sales_dm or any(
        any(k in str(d.get("role_title") or "").lower() for k in CSUITE_OWNER_ROLE_KEYWORDS)
        for d in dms
    )

    tags: list[str] = []
    reasons: list[str] = []

    if reachable:
        has_schema = bool(sig.get("has_schema_jsonld"))
        blocks_ai = bool(sig.get("blocks_ai_crawlers"))
        google_ads = bool(sig.get("running_google_ads"))
        meta_ads = bool(sig.get("running_meta_ads"))
        agency = str(sig.get("incumbent_agency") or "").strip()
        tier1_email = _has_tier1_email(sig_emails + ([company_email] if company_email else []))
        has_pdf = len(gov_pdfs) > 0
        high_tier = est_eur >= 1_500_000

        signal_score = score_account_signals(
            has_schema_jsonld=has_schema,
            blocks_ai_crawlers=blocks_ai,
            running_google_ads=google_ads,
            running_meta_ads=meta_ads,
            incumbent_agency=agency,
            has_tier1_commercial_email=tier1_email,
            has_governance_pdf=has_pdf,
            high_revenue_or_soa_tier=high_tier,
        )

        if not has_schema:
            tags.append("MISSING_SCHEMA_JSONLD")
            reasons.append("Missing structured data / JSON-LD (+25: lower Google & AI Search visibility)")
        if blocks_ai:
            tags.append("BLOCKS_AI_CRAWLERS")
            reasons.append("Blocks AI crawlers in robots.txt (+15: invisible to ChatGPT/Perplexity/Claude)")
        if google_ads or meta_ads:
            paid_src = "Google + Meta Ads" if (google_ads and meta_ads) else ("Google Ads" if google_ads else "Meta Ads")
            tags.append("ACTIVE_PAID_ADS")
            reasons.append(f"Active {paid_src} spend (+20: proven digital budget, leaking organic demand)")
        if agency:
            tags.append("INCUMBENT_AGENCY")
            clean_agency = agency.replace("\u2014", "-").strip()[:60]
            reasons.append(f"Legacy web agency detected: {clean_agency} (+10)")
        if tier1_email:
            tags.append("TIER1_COMMERCIAL_EMAIL")
            reasons.append("Direct commercial email available (+10)")
        if has_pdf:
            tags.append("GOVERNANCE_PDF")
            reasons.append("Governance/SOA PDFs published (+10)")
        if high_tier:
            tags.append("HIGH_REVENUE_SCALE")
            reasons.append("Mid-market scale >= EUR 1.5M (+10)")

        if blocks_ai:
            primary_code = "AI_CRAWLER_BLOCKED"
        elif (google_ads or meta_ads) and not has_schema:
            primary_code = "PAID_ADS_ORGANIC_GAP"
        elif not has_schema:
            primary_code = "AI_SEARCH_SCHEMA_GAP"
        elif agency:
            primary_code = "BROCHURE_AGENCY_SITE"
        elif google_ads or meta_ads:
            primary_code = "ACTIVE_PAID_ADVERTISER"
        else:
            primary_code = "MIDMARKET_BASELINE_FIT"

        if not reasons:
            reasons.append("Reachable corporate site with baseline SEO markup; review for mid-market organic upside.")
        signal_reasons = "; ".join(reasons)
    else:
        signal_score = 0
        primary_code = "SITE_UNREACHABLE"
        tags.append("SITE_UNREACHABLE")
        reasons.append("Website unreachable or not yet crawled; verify live domain before outreach.")

    intel = sales_intel or {}
    has_fresh_momentum_check = bool(str(intel.get("observed_at") or "").strip())
    has_claygent_7_field = bool(
        str(intel.get("why_now") or "").strip() and str(intel.get("icp_fit_flag") or "").strip()
    )
    momentum_type = str(intel.get("momentum_type") or "NONE").strip()
    momentum_boost = 0
    if bool(intel.get("is_fresh_12m")) and momentum_type and momentum_type != "NONE":
        tags.append(f"MOMENTUM_{momentum_type}")
        pub_label = str(intel.get("published_at") or "").strip() or "live careers"
        obs_label = str(intel.get("observed_at") or "").strip()[:10]
        m_sum = str(intel.get("momentum_summary") or "").replace("\u2014", "-").strip()[:120]
        obs_part = f", observed {obs_label}" if obs_label else ""
        reasons.append(f"Fresh momentum {momentum_type} ({pub_label}{obs_part}): {m_sum} (+5)")
        momentum_boost = 5
    signal_reasons = "; ".join(reasons)

    if has_personal_li_dm and has_email:
        outreach_readiness = "READY_MULTI_CHANNEL"
    elif has_any_dm and has_email:
        outreach_readiness = "READY_NAMED_DM_EMAIL"
    elif reachable and has_email:
        outreach_readiness = "READY_COMPANY_EMAIL_CALL"
    elif has_phone:
        outreach_readiness = "READY_PHONE_ONLY"
    else:
        outreach_readiness = "NEEDS_ENRICHMENT"

    reach_bonus = 0
    if has_personal_li_dm:
        reach_bonus += 8
    if has_priority_dm:
        reach_bonus += 6
    if has_email:
        reach_bonus += 4
    if has_phone:
        reach_bonus += 2
    reach_bonus = min(reach_bonus, 20)
    priority_score = max(0, min(100, tier_pts + round(signal_score * 0.45) + reach_bonus + momentum_boost))

    missing: list[str] = []
    if not reachable:
        missing.append("SITE_CRAWL")
    if not has_li_company_url:
        missing.append("LINKEDIN_COMPANY_URL")
    if emp_count <= 0:
        missing.append("LINKEDIN_HEADCOUNT")
    if not has_any_dm:
        missing.append("ANY_DECISION_MAKER")
    if not has_mkt_sales_dm:
        missing.append("MARKETING_SALES_DM")
    if not has_personal_li_dm:
        missing.append("PERSONAL_LINKEDIN_DM")
    if not has_fresh_momentum_check:
        missing.append("FRESH_MOMENTUM")
    if not has_claygent_7_field:
        missing.append("CLAYGENT_7_FIELD")

    return {
        "piva": piva,
        "domain": domain,
        "icp_tier": icp_tier,
        "icp_fit_reason": icp_fit_reason,
        "signal_score": signal_score,
        "priority_score": priority_score,
        "signal_tags": json.dumps(tags, ensure_ascii=False),
        "signal_reasons": signal_reasons,
        "primary_signal_code": primary_code,
        "recommended_angle": RECOMMENDED_ANGLES[primary_code],
        "outreach_readiness": outreach_readiness,
        "missing_enrichment": json.dumps(missing, ensure_ascii=False),
    }


def score_database_accounts(
    conn: sqlite3.Connection,
    *,
    only_verified: bool = True,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    conn.row_factory = sqlite3.Row
    where = ""
    if only_verified:
        st = ", ".join(f"'{s}'" for s in VERIFIED_STATUSES)
        where = f"WHERE website_resolution_status IN ({st})"
    companies = [dict(r) for r in conn.execute(f"SELECT * FROM companies {where}").fetchall()]

    sig_by_piva: dict[str, dict[str, Any]] = {}
    sig_by_domain: dict[str, dict[str, Any]] = {}
    for r in conn.execute("SELECT * FROM site_signals").fetchall():
        d = dict(r)
        p = str(d.get("piva") or "").strip()
        dom = str(d.get("domain") or "").strip().lower()
        if p and (p not in sig_by_piva or int(d.get("signal_score") or 0) > int(sig_by_piva[p].get("signal_score") or 0)):
            sig_by_piva[p] = d
        if dom:
            sig_by_domain[dom] = d

    li_by_piva: dict[str, dict[str, Any]] = {}
    li_by_domain: dict[str, dict[str, Any]] = {}
    has_li = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='linkedin_company_profiles'").fetchone()
    if has_li:
        for r in conn.execute("SELECT * FROM linkedin_company_profiles").fetchall():
            d = dict(r)
            p = str(d.get("piva") or "").strip()
            dom = str(d.get("domain") or "").strip().lower()
            if p:
                li_by_piva[p] = d
            if dom:
                li_by_domain[dom] = d

    dms_by_piva: dict[str, list[dict[str, Any]]] = {}
    has_dm = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_makers'").fetchone()
    if has_dm:
        dm_cols = {r[1] for r in conn.execute("PRAGMA table_info(decision_makers)").fetchall()}
        li_sel = "dm_linkedin_url" if "dm_linkedin_url" in dm_cols else "'' AS dm_linkedin_url"
        for r in conn.execute(f"SELECT piva, role_title, source_url, source_type, {li_sel} FROM decision_makers").fetchall():
            d = dict(r)
            dms_by_piva.setdefault(str(d["piva"]), []).append(d)

    intel_by_piva: dict[str, dict[str, Any]] = {}
    has_intel = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_sales_intelligence'").fetchone()
    if has_intel:
        for r in conn.execute("SELECT * FROM account_sales_intelligence").fetchall():
            d = dict(r)
            p = str(d.get("piva") or "").strip()
            if p:
                intel_by_piva[p] = d

    scored: list[dict[str, object]] = []
    tier_counts: Counter[str] = Counter()
    code_counts: Counter[str] = Counter()
    readiness_counts: Counter[str] = Counter()
    missing_counts: Counter[str] = Counter()

    for c in companies:
        p = str(c["piva"])
        dom = str(c.get("domain") or "").strip().lower()
        sig = sig_by_piva.get(p) or (sig_by_domain.get(dom) if dom else None)
        li = li_by_piva.get(p) or (li_by_domain.get(dom) if dom else None)
        dms = dms_by_piva.get(p, [])
        rec = explain_account_signals(
            c,
            site_signal=sig,
            linkedin_profile=li,
            decision_makers=dms,
            sales_intel=intel_by_piva.get(p),
        )
        scored.append(rec)
        tier_counts[str(rec["icp_tier"])] += 1
        code_counts[str(rec["primary_signal_code"])] += 1
        readiness_counts[str(rec["outreach_readiness"])] += 1
        for m in json.loads(str(rec["missing_enrichment"])):
            missing_counts[m] += 1

    n = len(scored)
    summary: dict[str, object] = {
        "accounts_scored": n,
        "only_verified": only_verified,
        "avg_signal_score": round(sum(int(r["signal_score"]) for r in scored) / n, 1) if n else 0.0,
        "avg_priority_score": round(sum(int(r["priority_score"]) for r in scored) / n, 1) if n else 0.0,
        "by_icp_tier": dict(tier_counts),
        "by_primary_signal_code": dict(code_counts),
        "by_outreach_readiness": dict(readiness_counts),
        "missing_enrichment_counts": dict(missing_counts),
    }
    return scored, summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Compute explainable GTM account scores for SQLite companies.")
    parser.add_argument("--db", required=True, help="Local SQLite DB path")
    parser.add_argument("--only-verified", action="store_true", help="Only score verified companies")
    parser.add_argument("--output-report", required=True, help="Aggregate JSON summary path (zero PII)")
    args = parser.parse_args()

    conn = init_db(Path(args.db))
    scored, summary = score_database_accounts(conn, only_verified=args.only_verified)
    upserted = upsert_account_scores(conn, scored)
    conn.close()
    summary["account_scores_upserted"] = upserted

    out = Path(args.output_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
