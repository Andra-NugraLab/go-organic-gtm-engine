"""Deliverability & compliance guardrails (PEC block, suppression gate, DNS DoH)."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request

from go_organic_gtm.config import PEC_MARKERS

HOLD_REVIEW_STATUSES = {
    "Enterprise_Check_Required",
    "Needs_Account_Check",
    "Pending_Clay_Enrichment",
    "HOLD_OR_CHECK",
}

DKIM_SELECTORS = ("google", "resend", "selector1", "s1")


def is_pec_email(email: str) -> bool:
    em = (email or "").strip().lower()
    return any(marker in em for marker in PEC_MARKERS)


def classify_send_eligibility(
    *,
    email: str,
    verification_status: str,
    review_status: str,
    opt_outs: set[str],
    replied: set[str],
    bounced: set[str],
) -> tuple[str, str]:
    em = (email or "").strip().lower()
    verif = (verification_status or "").strip()
    rev = (review_status or "").strip()

    if not em:
        return "BLOCKED_NO_EMAIL", "No published email"
    if is_pec_email(em):
        return "BLOCKED_PEC", f"Italian PEC/blocked domain ({em.split('@')[-1]})"
    if not verif.startswith("VERIFIED_DELIVERABLE"):
        return "BLOCKED_UNVERIFIED", f"Verification status is {verif or 'EMPTY'}"
    if em in opt_outs:
        return "BLOCKED_SUPPRESSED_OPTOUT", "Contact opted out"
    if em in replied:
        return "BLOCKED_REPLIED", "Stop-on-reply triggered"
    if em in bounced:
        return "BLOCKED_BOUNCED", "Hard bounce suppressed"
    if rev in HOLD_REVIEW_STATUSES:
        return "HELD_ACCOUNT", f"Account held ({rev})"
    return "ELIGIBLE", "Cleared all pre-send gates"


def query_doh(name: str, rtype: str) -> list[str]:
    qs = urllib.parse.urlencode({"name": name, "type": rtype})
    req = urllib.request.Request(
        f"https://dns.google/resolve?{qs}",
        headers={"Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return [str(ans.get("data", "")).strip().strip('"') for ans in payload.get("Answer", [])]


def audit_domain_dns(domain: str) -> dict[str, object]:
    mx = query_doh(domain, "MX")
    txt = query_doh(domain, "TXT")
    dmarc = query_doh(f"_dmarc.{domain}", "TXT")
    spf = [r for r in txt if "v=spf1" in r.lower()]
    dmarc_valid = [r for r in dmarc if "v=dmarc1" in r.lower()]
    dkim_found = {
        sel: vals
        for sel in DKIM_SELECTORS
        if (vals := query_doh(f"{sel}._domainkey.{domain}", "TXT"))
    }
    return {
        "domain": domain,
        "mx_pass": bool(mx),
        "spf_pass": bool(spf),
        "dmarc_pass": bool(dmarc_valid),
        "dkim_pass": bool(dkim_found),
        "cold_outreach_ready": bool(mx and spf and dmarc_valid and dkim_found),
    }
