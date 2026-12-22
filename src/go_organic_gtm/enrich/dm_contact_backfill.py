"""Zero-cost local backfill for direct DM contact fields & email verification (Migration 006).

Four strictly non-destructive, PEC-blocked passes ($0.00 API spend):
1. SOURCE_URL_LINKEDIN: copies existing `linkedin.com/in/` URLs from `source_url` into `dm_linkedin_url`.
2. LEGACY_MASTER_VERIFIED: maps `DM_Email` and `DM_LinkedIn` from legacy CRM snapshot/CSV by domain + name.
3. EMAILABLE_TRACK_B: applies exact-matched `VALID` / `CATCH_ALL` statuses from Emailable JSON output.
4. SITE_SIGNALS_MATCH: attaches same-domain personal emails from `site_signals.emails_found` to matching DMs.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from go_organic_gtm.db import (
    init_db,
    normalize_verification_status,
    sanitize_dm_email,
    upsert_decision_makers,
)

VERIFIED_STATUSES = ("PIVA_VERIFIED", "LEGACY_VERIFIED", "PMI_OPEN_DATA")
INVALID_DM_NAMES = frozenset({
    "", "tbd", "n/a", "na", "-", "none", "null", "not_found", "not_published", "unknown",
})
ROLE_PREFIX_BLOCKLIST = frozenset({
    "info", "commerciale", "vendite", "amministrazione", "ufficio",
    "segreteria", "privacy", "hr", "jobs", "careers", "marketing",
    "sales", "export", "ordini", "preventivi", "assistenza", "support",
})


def _norm_domain(raw: object) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    s = re.sub(r"^https?://", "", s).split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
    return s.removeprefix("www.").strip(".")


def _norm_name(raw: object) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip().lower()


def _valid_dm_name(raw: object) -> str:
    s = re.sub(r"\s+", " ", str(raw or "")).strip()
    if s.lower() in INVALID_DM_NAMES:
        return ""
    parts = [p for p in re.split(r"\s+", s) if len(re.sub(r"[^a-zA-ZÀ-ÿ]", "", p)) >= 2]
    return s if len(parts) >= 2 else ""


def _norm_linkedin_in_url(raw: object) -> str:
    s = str(raw or "").strip()
    if not s or "linkedin.com/in/" not in s.lower():
        return ""
    if not s.lower().startswith(("http://", "https://")):
        s = "https://" + s.lstrip("/")
    return s.split("?", 1)[0].strip()


def _load_legacy_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as f:
            return [{k: str(v or "") for k, v in row.items()} for row in csv.DictReader(f)]
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list) and raw and isinstance(raw[0], list):
        headers = [str(h) for h in raw[0]]
        rows: list[dict[str, str]] = []
        for arr in raw[1:]:
            padded = list(arr) + [""] * max(0, len(headers) - len(arr))
            rows.append({h: str(v or "") for h, v in zip(headers, padded)})
        return rows
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        return [{str(k): str(v or "") for k, v in d.items()} for d in raw]
    return []


def _match_same_domain_personal_email(full_name: str, company_domain: str, emails: list[str]) -> str:
    dom = _norm_domain(company_domain)
    if not dom:
        return ""
    parts = [re.sub(r"[^a-z]", "", p.lower()) for p in full_name.split()]
    parts = [p for p in parts if len(p) >= 2]
    if len(parts) < 2:
        return ""
    first, last = parts[0], parts[-1]
    if len(last) < 4:
        return ""
    for raw_em in emails:
        em = sanitize_dm_email(raw_em)
        if not em:
            continue
        local, _, host = em.partition("@")
        host_norm = host.removeprefix("www.").strip(".")
        if host_norm != dom and not host_norm.endswith(f".{dom}"):
            continue
        if local in ROLE_PREFIX_BLOCKLIST:
            continue
        local_clean = re.sub(r"[^a-z]", "", local)
        local_tokens = {t for t in re.split(r"[._\-]+", local) if t}
        if local_clean in (first + last, last + first, first[0] + last) or (
            first in local_tokens and last in local_tokens
        ):
            return em
    return ""


def run_dm_contact_backfill(
    conn: sqlite3.Connection,
    *,
    legacy_snapshot_path: Path | None = None,
    emailable_json_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    prev_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        return _run_dm_contact_backfill_impl(
            conn,
            legacy_snapshot_path=legacy_snapshot_path,
            emailable_json_path=emailable_json_path,
            dry_run=dry_run,
        )
    finally:
        conn.row_factory = prev_factory


def _run_dm_contact_backfill_impl(
    conn: sqlite3.Connection,
    *,
    legacy_snapshot_path: Path | None = None,
    emailable_json_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    v_ph = ",".join("?" for _ in VERIFIED_STATUSES)

    verified_companies = conn.execute(
        f"""
        SELECT piva, domain, website_url, company_email, email_verification_status, email_verified_at
        FROM companies
        WHERE website_resolution_status IN ({v_ph})
        """,
        VERIFIED_STATUSES,
    ).fetchall()
    ver_pivas = {str(r["piva"]) for r in verified_companies}
    dom_to_company: dict[str, dict[str, Any]] = {}
    for r in verified_companies:
        d = _norm_domain(r["domain"])
        if d:
            dom_to_company[d] = dict(r)

    dm_rows = [dict(r) for r in conn.execute("SELECT * FROM decision_makers").fetchall()]
    by_key: dict[str, dict[str, Any]] = {str(r["dm_key"]): r for r in dm_rows}
    by_piva_name: dict[tuple[str, str], str] = {
        (str(r["piva"]), _norm_name(r["full_name"])): str(r["dm_key"]) for r in dm_rows
    }

    # Pass 1: Copy existing linkedin.com/in/ URLs from source_url -> dm_linkedin_url
    pass1_updates = 0
    for r in by_key.values():
        if not str(r.get("dm_linkedin_url") or "").strip():
            li = _norm_linkedin_in_url(r.get("source_url"))
            if li:
                r["dm_linkedin_url"] = li
                if not str(r.get("contact_source") or "").strip():
                    r["contact_source"] = str(r.get("source_type") or "")
                pass1_updates += 1

    # Pass 2: Legacy Master Verified snapshot / CSV
    pass2_emails = 0
    pass2_li = 0
    pass2_new_dms = 0
    pass2_updated_existing = 0
    legacy_upserts: list[dict[str, Any]] = []
    if legacy_snapshot_path and legacy_snapshot_path.exists():
        for lr in _load_legacy_rows(legacy_snapshot_path):
            dom = _norm_domain(lr.get("Website_Corporate") or lr.get("Website") or lr.get("Domain"))
            comp = dom_to_company.get(dom)
            if not comp:
                continue
            piva = str(comp["piva"])
            dm_name = _valid_dm_name(lr.get("DM_Name"))
            if not dm_name:
                continue
            dm_email = sanitize_dm_email(lr.get("DM_Email"))
            dm_li = _norm_linkedin_in_url(lr.get("DM_LinkedIn"))
            key_existing = by_piva_name.get((piva, _norm_name(dm_name)))
            if not dm_email and not dm_li and not key_existing:
                continue
            dm_key = key_existing or f"{piva}::{_norm_name(dm_name)}"
            role_title = str(lr.get("DM_Title_Verified") or "").strip() or "Decision Maker"
            rec = by_key.get(dm_key)
            if rec is None:
                rec = {
                    "dm_key": dm_key,
                    "piva": piva,
                    "domain": str(comp.get("domain") or dom),
                    "full_name": dm_name,
                    "role_title": role_title,
                    "role_priority": 80,
                    "source_type": "LEGACY_MASTER_VERIFIED",
                    "source_url": dm_li or str(comp.get("website_url") or f"https://{dom}/"),
                    "evidence_snippet": f"Backfilled from legacy Master_Verified ({lr.get('Account_ID', '').strip()})",
                    "dm_email": dm_email,
                    "dm_phone": "",
                    "dm_linkedin_url": dm_li,
                    "email_verification_status": "UNVERIFIED",
                    "email_verified_at": None,
                    "contact_source": "LEGACY_MASTER_VERIFIED" if (dm_email or dm_li) else "",
                }
                by_key[dm_key] = rec
                by_piva_name[(piva, _norm_name(dm_name))] = dm_key
                pass2_new_dms += 1
                if dm_email:
                    pass2_emails += 1
                if dm_li:
                    pass2_li += 1
            else:
                changed = False
                if dm_email and not str(rec.get("dm_email") or "").strip():
                    rec["dm_email"] = dm_email
                    pass2_emails += 1
                    changed = True
                if dm_li and not str(rec.get("dm_linkedin_url") or "").strip():
                    rec["dm_linkedin_url"] = dm_li
                    pass2_li += 1
                    changed = True
                if changed:
                    if not str(rec.get("contact_source") or "").strip():
                        rec["contact_source"] = "LEGACY_MASTER_VERIFIED"
                    pass2_updated_existing += 1
            legacy_upserts.append(rec)

    # Pass 3: Emailable Track B exact verification status backfill
    pass3_dm_valid = 0
    pass3_dm_catchall = 0
    pass3_company_catchall = 0
    company_ver_updates: list[tuple[str, str, str]] = []
    if emailable_json_path and emailable_json_path.exists():
        em_obj = json.loads(emailable_json_path.read_text(encoding="utf-8"))
        as_of = str((em_obj.get("summary") or {}).get("asOf") or "").strip()
        verified_ts = f"{as_of}T00:00:00+00:00" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of) else None
        for acc in em_obj.get("accounts") or []:
            status = str(acc.get("Status") or "").strip().upper()
            dom = _norm_domain(acc.get("Target_Domain"))
            comp = dom_to_company.get(dom)
            if not comp:
                continue
            piva = str(comp["piva"])
            if status == "VERIFIED_DELIVERABLE":
                v_em = sanitize_dm_email(acc.get("Verified_DM_Email"))
                if not v_em:
                    continue
                dm_name = _valid_dm_name(acc.get("DM_Name"))
                dm_key = by_piva_name.get((piva, _norm_name(dm_name))) if dm_name else None
                if not dm_key:
                    # Fallback: exact email match on an existing DM for the same piva
                    for k, r in by_key.items():
                        if str(r.get("piva")) == piva and sanitize_dm_email(r.get("dm_email")) == v_em:
                            dm_key = k
                            break
                if not dm_key:
                    continue
                rec = by_key[dm_key]
                if not str(rec.get("dm_email") or "").strip():
                    rec["dm_email"] = v_em
                rec["email_verification_status"] = "VALID"
                if verified_ts:
                    rec["email_verified_at"] = verified_ts
                if not str(rec.get("contact_source") or "").strip():
                    rec["contact_source"] = "EMAILABLE_TRACK_B"
                pass3_dm_valid += 1
            elif status == "CATCH_ALL":
                ca_em = sanitize_dm_email(acc.get("Catch_All_Sample"))
                if not ca_em:
                    continue
                for r in by_key.values():
                    if str(r.get("piva")) == piva and sanitize_dm_email(r.get("dm_email")) == ca_em:
                        if normalize_verification_status(r.get("email_verification_status")) == "UNVERIFIED":
                            r["email_verification_status"] = "CATCH_ALL"
                            if verified_ts:
                                r["email_verified_at"] = verified_ts
                            pass3_dm_catchall += 1
                if sanitize_dm_email(comp.get("company_email")) == ca_em:
                    if normalize_verification_status(comp.get("email_verification_status")) == "UNVERIFIED":
                        company_ver_updates.append(("CATCH_ALL", verified_ts or "", piva))
                        pass3_company_catchall += 1

    # Pass 4: SITE_SIGNALS_MATCH (same-domain personal email -> existing verified DM)
    sig_emails_by_dom: dict[str, list[str]] = {}
    sig_emails_by_piva: dict[str, list[str]] = {}
    for srow in conn.execute("SELECT domain, piva, emails_found FROM site_signals").fetchall():
        raw_list = srow["emails_found"]
        if not raw_list or raw_list == "[]":
            continue
        try:
            parsed = json.loads(raw_list)
            ems = [str(x) for x in parsed] if isinstance(parsed, list) else []
        except Exception:
            ems = []
        if not ems:
            continue
        sd = _norm_domain(srow["domain"])
        sp = str(srow["piva"] or "").strip()
        if sd:
            sig_emails_by_dom[sd] = ems
        if sp:
            sig_emails_by_piva.setdefault(sp, []).extend(ems)

    pass4_matches = 0
    for r in by_key.values():
        piva = str(r.get("piva") or "")
        if piva not in ver_pivas:
            continue
        if str(r.get("dm_email") or "").strip():
            continue
        dom = _norm_domain(r.get("domain"))
        ems = sig_emails_by_dom.get(dom) or sig_emails_by_piva.get(piva) or []
        if not ems or not dom:
            continue
        matched = _match_same_domain_personal_email(str(r.get("full_name") or ""), dom, ems)
        if matched:
            r["dm_email"] = matched
            if not str(r.get("contact_source") or "").strip():
                r["contact_source"] = "SITE_SIGNALS_MATCH"
            pass4_matches += 1

    if not dry_run:
        upsert_decision_makers(conn, list(by_key.values()))
        if company_ver_updates:
            with conn:
                conn.executemany(
                    """
                    UPDATE companies
                    SET email_verification_status = ?,
                        email_verified_at = COALESCE(NULLIF(?, ''), email_verified_at)
                    WHERE piva = ?
                      AND email_verification_status = 'UNVERIFIED'
                    """,
                    company_ver_updates,
                )

    ver_dms = [r for r in by_key.values() if str(r.get("piva")) in ver_pivas]
    status_counts: dict[str, int] = {}
    src_counts: dict[str, int] = {}
    for r in ver_dms:
        st = normalize_verification_status(r.get("email_verification_status"))
        status_counts[st] = status_counts.get(st, 0) + 1
        cs = str(r.get("contact_source") or "").strip() or "(none)"
        src_counts[cs] = src_counts.get(cs, 0) + 1

    return {
        "dry_run": dry_run,
        "pass1_source_url_linkedin_copied": pass1_updates,
        "pass2_legacy_new_dms_inserted": pass2_new_dms,
        "pass2_legacy_existing_dms_updated": pass2_updated_existing,
        "pass2_legacy_dm_emails_filled": pass2_emails,
        "pass2_legacy_dm_linkedin_filled": pass2_li,
        "pass3_emailable_dm_valid": pass3_dm_valid,
        "pass3_emailable_dm_catch_all": pass3_dm_catchall,
        "pass3_emailable_company_catch_all": pass3_company_catchall,
        "pass4_site_signals_dm_emails_matched": pass4_matches,
        "verified_dms_total": len(ver_dms),
        "verified_dm_email_filled": sum(1 for r in ver_dms if str(r.get("dm_email") or "").strip()),
        "verified_dm_phone_filled": sum(1 for r in ver_dms if str(r.get("dm_phone") or "").strip()),
        "verified_dm_linkedin_filled": sum(1 for r in ver_dms if str(r.get("dm_linkedin_url") or "").strip()),
        "verified_by_email_verification_status": status_counts,
        "verified_by_contact_source": src_counts,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Zero-cost local backfill for Migration 006 DM contact fields.")
    parser.add_argument("--db", required=True, help="Local SQLite DB path")
    parser.add_argument("--legacy-snapshot", default="", help="Optional path to legacy Master_Verified JSON/CSV")
    parser.add_argument("--emailable-json", default="", help="Optional path to Emailable verification JSON")
    parser.add_argument("--dry-run", action="store_true", help="Compute projected counts without writing SQLite")
    parser.add_argument("--output-report", required=True, help="Aggregate JSON report path (zero PII)")
    args = parser.parse_args()

    conn = init_db(Path(args.db))
    summary = run_dm_contact_backfill(
        conn,
        legacy_snapshot_path=Path(args.legacy_snapshot) if args.legacy_snapshot else None,
        emailable_json_path=Path(args.emailable_json) if args.emailable_json else None,
        dry_run=args.dry_run,
    )
    conn.close()

    out = Path(args.output_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
