"""Reverse-engineered Claygent 7-field validator & weighted GTM signal scorer."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, Field, field_validator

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
