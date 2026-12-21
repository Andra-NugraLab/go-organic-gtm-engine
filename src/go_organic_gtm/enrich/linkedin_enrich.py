"""Budget-capped Monid LinkedIn Company Headcount & Decision-Maker Enrichment.

Mode 1 (`company-headcount`):
  Calls `litescrape /linkedin/company` ($0.00015/call, $0 on 404/timeout) for verified
  companies that have a valid LinkedIn company slug in `site_signals.linkedin_urls`,
  storing `employee_count`, `company_size`, `followers`, `industry`, and `headquarters`
  into `linkedin_company_profiles`.

Mode 2 (`people-linkedin`):
  Calls `outbound.dev /companies/people` ($0.002/person, $0 on 0 matches) for top
  priority verified companies (ordered by employee_count / estimated_min_eur /
  signal_score), storing Owner/C-Suite executives with personal `linkedin.com/in/...`
  URLs into `decision_makers` (`source_type = 'MONID_OUTBOUND_LINKEDIN'`).
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from go_organic_gtm.db import (
    init_db,
    upsert_decision_makers,
    upsert_linkedin_company_profiles,
)
from go_organic_gtm.enrich.dm_extractor import (
    _ascii_lower,
    _redact_pec_emails,
    normalize_person_name,
    normalize_role_title,
    role_priority,
)
from go_organic_gtm.enrich.monid_client import (
    MonidAPIError,
    MonidBudget,
    MonidBudgetExceeded,
    MonidClient,
    extract_linkedin_company_slug,
)

LOW_BALANCE_FLOOR_USD = 0.10
LOW_BALANCE_ALERT_USD = 0.15

PERSONA_FILTERS: dict[str, dict[str, Any]] = {
    "exec": {
        "filters": {"job_title_levels": ["owner", "cxo"]},
        "source_type": "MONID_OUTBOUND_LINKEDIN",
        "min_priority": 90,
    },
    "growth": {
        "filters": {
            "job_title_role": ["marketing", "sales", "partnerships"],
            "job_title_levels": ["cxo", "vp", "director", "manager"],
        },
        "source_type": "MONID_OUTBOUND_GROWTH",
        "min_priority": 78,
    },
}


def _parse_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    digits = "".join(ch for ch in str(val) if ch.isdigit())
    return int(digits) if digits else None


def normalize_linkedin_person_url(raw: str | None) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("http://") or s.startswith("https://"):
        return s
    if s.startswith("linkedin.com/"):
        return "https://www." + s
    if s.startswith("www.linkedin.com/"):
        return "https://" + s
    return s


def run_company_headcount_batch(
    client: MonidClient,
    targets: list[dict[str, Any]],
    *,
    workers: int = 8,
    low_balance_floor_usd: float = LOW_BALANCE_FLOOR_USD,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    t0 = time.perf_counter()
    bal_before = client.balance_usd()
    stop_event = threading.Event()
    records: list[dict[str, Any]] = []
    hits = 0
    not_found = 0
    errors = 0
    stopped_low_balance = False

    def _process_one(t: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        if stop_event.is_set():
            return "SKIPPED", None
        est_remaining = bal_before - client.budget.spend_usd
        if est_remaining <= low_balance_floor_usd:
            stop_event.set()
            return "LOW_BALANCE", None
        try:
            raw = client.run(
                "litescrape",
                "/linkedin/company",
                query_params={"company": t["slug"], "timeout": 30},
                estimated_cost_usd=0.00015,
            )
        except MonidBudgetExceeded:
            stop_event.set()
            return "BUDGET_CAP", None
        except MonidAPIError as exc:
            msg = str(exc)
            if "HTTP 402" in msg:
                stop_event.set()
                return "LOW_BALANCE", None
            if "HTTP 404" in msg:
                return "NOT_FOUND", None
            return "ERROR", None
        except Exception:
            return "ERROR", None

        inner = raw.get("output") or raw.get("result") or raw.get("data") or {}
        if isinstance(inner, dict) and isinstance(inner.get("data"), dict):
            inner = inner["data"]
        if not isinstance(inner, dict) or not (inner.get("name") or inner.get("followers") or inner.get("employee_count")):
            return "NOT_FOUND", None

        specs = inner.get("specialties")
        if isinstance(specs, list):
            specs_str = ", ".join(str(x) for x in specs[:20])
        else:
            specs_str = str(specs or "")[:500]

        rec = {
            "domain": t["domain"],
            "piva": t["piva"],
            "slug": t["slug"],
            "company_name": str(inner.get("name") or t.get("company_name") or "")[:200],
            "linkedin_url": str(inner.get("url") or f"https://www.linkedin.com/company/{t['slug']}")[:300],
            "employee_count": _parse_int(inner.get("employee_count") or inner.get("employeeCount")),
            "company_size": str(inner.get("company_size") or inner.get("companySize") or "")[:80],
            "followers": _parse_int(inner.get("followers") or inner.get("followerCount")),
            "industry": str(inner.get("industry") or "")[:120],
            "headquarters": str(inner.get("headquarters") or "")[:160],
            "founded": _parse_int(inner.get("founded")),
            "specialties": specs_str,
        }
        return "HIT", rec

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futs = [pool.submit(_process_one, t) for t in targets]
        for fut in as_completed(futs):
            status, rec = fut.result()
            if status == "HIT" and rec:
                hits += 1
                records.append(rec)
            elif status == "NOT_FOUND":
                not_found += 1
            elif status in ("LOW_BALANCE", "BUDGET_CAP"):
                stopped_low_balance = True
            elif status == "ERROR":
                errors += 1

    bal_after = client.balance_usd()
    emp_50_plus = sum(1 for r in records if (r.get("employee_count") or 0) >= 50)
    emp_100_plus = sum(1 for r in records if (r.get("employee_count") or 0) >= 100)
    emp_250_plus = sum(1 for r in records if (r.get("employee_count") or 0) >= 250)

    summary = {
        "mode": "company-headcount",
        "targets_queued": len(targets),
        "hits": hits,
        "not_found_404": not_found,
        "errors": errors,
        "stopped_early_budget_or_floor": stopped_low_balance,
        "hit_rate_pct": round(100.0 * hits / max(1, hits + not_found + errors), 1),
        "emp_50_plus": emp_50_plus,
        "emp_100_plus": emp_100_plus,
        "emp_250_plus": emp_250_plus,
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
        "balance_before_usd": bal_before,
        "balance_after_usd": bal_after,
        "delta_usd": round(bal_before - bal_after, 6),
        "low_balance_alert": bal_after <= LOW_BALANCE_ALERT_USD,
        "budget": client.budget.summary(),
    }
    return records, summary


def parse_outbound_people_run(
    raw: dict[str, Any],
    *,
    piva: str,
    domain: str,
    source_type: str = "MONID_OUTBOUND_LINKEDIN",
    min_priority: int = 90,
) -> list[dict[str, Any]]:
    inner = raw.get("output") or raw.get("result") or raw.get("data") or {}
    if isinstance(inner, dict):
        people = inner.get("data") or inner.get("people") or inner.get("results") or []
    elif isinstance(inner, list):
        people = inner
    else:
        people = []
    if not isinstance(people, list) or not people:
        return []

    dms: list[dict[str, Any]] = []
    for p in people:
        if not isinstance(p, dict):
            continue
        raw_name = str(p.get("full_name") or p.get("fullName") or "").strip()
        raw_title = str(p.get("job_title") or p.get("jobTitle") or "").strip()
        li_url = normalize_linkedin_person_url(p.get("linkedin_url") or p.get("linkedinUrl"))
        if not raw_name or not li_url:
            continue
        full_name = normalize_person_name(raw_name)
        role_title = normalize_role_title(raw_title) if raw_title else "Executive"
        prio = max(min_priority, role_priority(role_title))
        loc = str(p.get("location_name") or "").strip()
        snip = _redact_pec_emails(f"{raw_title} | {loc}" if loc else raw_title)[:160]
        dms.append({
            "dm_key": f"{piva}::{_ascii_lower(full_name)}",
            "piva": piva,
            "domain": domain,
            "full_name": full_name,
            "role_title": role_title,
            "role_priority": prio,
            "source_type": source_type,
            "source_url": li_url,
            "evidence_snippet": snip,
        })
    return dms


def recover_people_runs(
    client: MonidClient,
    domain_to_piva: dict[str, str],
    *,
    max_pages: int = 20,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Recover already-paid `outbound.dev /companies/people` runs from Monid GET /v1/runs ($0)."""
    t0 = time.perf_counter()
    bal_before = client.balance_usd()
    paid_run_ids: list[str] = []
    cursor: str | None = None
    pages = 0

    while pages < max_pages:
        path = f"/v1/runs?limit=50&cursor={cursor}" if cursor else "/v1/runs?limit=50"
        page = client._request("GET", path)
        pages += 1
        items = page.get("items") or page.get("runs") or page.get("data") or []
        if not isinstance(items, list) or not items:
            break
        for it in items:
            if not isinstance(it, dict):
                continue
            if it.get("provider") != "outbound.dev" or it.get("endpoint") != "/companies/people":
                continue
            if str(it.get("status") or "").upper() != "COMPLETED":
                continue
            cost_val = (it.get("cost") or {}).get("value") if isinstance(it.get("cost"), dict) else 0
            if float(cost_val or 0) > 0:
                rid = it.get("runId") or it.get("id")
                if rid:
                    paid_run_ids.append(str(rid))
        cursor = page.get("cursor") or page.get("nextCursor")
        if not cursor:
            break

    recovered_by_key: dict[str, dict[str, Any]] = {}
    companies_matched: set[str] = set()
    unmatched_domains = 0

    for rid in paid_run_ids:
        detail = client.get_run(rid)
        comp_in = (((detail.get("input") or {}).get("body") or {}).get("company") or {})
        dom = str(comp_in.get("domain") or "").strip().lower().lstrip("www.")
        piva = domain_to_piva.get(dom, "")
        if not piva:
            unmatched_domains += 1
            continue
        dms = parse_outbound_people_run(detail, piva=piva, domain=dom)
        if dms:
            companies_matched.add(piva)
            for d in dms:
                recovered_by_key[str(d["dm_key"])] = d

    bal_after = client.balance_usd()
    all_dms = list(recovered_by_key.values())
    summary = {
        "mode": "recover-people-runs",
        "pages_scanned": pages,
        "paid_runs_found": len(paid_run_ids),
        "companies_matched": len(companies_matched),
        "unmatched_domains": unmatched_domains,
        "people_recovered": len(all_dms),
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
        "balance_before_usd": bal_before,
        "balance_after_usd": bal_after,
        "delta_usd": round(bal_before - bal_after, 6),
    }
    return all_dms, summary


def run_people_linkedin_batch(
    client: MonidClient,
    targets: list[dict[str, Any]],
    *,
    workers: int = 2,
    per_company_limit: int = 3,
    low_balance_floor_usd: float = LOW_BALANCE_FLOOR_USD,
    pacing_delay_s: float = 0.4,
    persona: str = "exec",
    out_checked_pivas: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if persona not in ("exec", "growth", "both"):
        raise ValueError(f"Unsupported persona: {persona!r}")
    passes = ["exec", "growth"] if persona == "both" else [persona]
    t0 = time.perf_counter()
    bal_before = client.balance_usd()
    stop_event = threading.Event()
    best_dms: dict[str, dict[str, Any]] = {}
    checked_pivas: list[str] = []
    companies_with_hits = 0
    companies_empty = 0
    errors = 0
    stopped_low_balance = False

    def _run_persona_pass(t: dict[str, Any], pass_name: str) -> tuple[str, list[dict[str, Any]]]:
        if stop_event.is_set():
            return "SKIPPED", []
        est_remaining = bal_before - client.budget.spend_usd
        if est_remaining <= low_balance_floor_usd:
            stop_event.set()
            return "LOW_BALANCE", []

        cfg = PERSONA_FILTERS[pass_name]
        comp_obj: dict[str, str] = {"domain": t["domain"]}
        if t.get("linkedin_url"):
            comp_obj["linkedinUrl"] = str(t["linkedin_url"])
        body = {
            "company": comp_obj,
            "filters": cfg["filters"],
            "limit": per_company_limit,
        }
        raw: dict[str, Any] | None = None
        for attempt in range(2):
            if pacing_delay_s > 0:
                time.sleep(pacing_delay_s)
            try:
                raw = client.run(
                    "outbound.dev",
                    "/companies/people",
                    body=body,
                    estimated_cost_usd=0.002 * per_company_limit,
                )
            except MonidBudgetExceeded:
                stop_event.set()
                return "BUDGET_CAP", []
            except MonidAPIError as exc:
                msg = str(exc)
                if "HTTP 402" in msg:
                    stop_event.set()
                    return "LOW_BALANCE", []
                if "HTTP 429" in msg and attempt == 0:
                    time.sleep(2.5)
                    continue
                return "ERROR", []
            except Exception:
                return "ERROR", []

            # Handle outbound.dev soft provider 429 returned as HTTP 200 payload
            prov_status = (raw.get("providerResponse") or {}).get("httpStatus") if isinstance(raw, dict) else None
            out_obj = (raw.get("output") or {}) if isinstance(raw, dict) else {}
            retry_after = out_obj.get("retryAfterSeconds") if isinstance(out_obj, dict) else None
            if (prov_status == 429 or retry_after is not None) and attempt == 0:
                sleep_s = min(float(retry_after or 3.0), 10.0)
                if pacing_delay_s > 0:
                    time.sleep(sleep_s)
                raw = None
                continue
            break

        if raw is None:
            return "ERROR", []
        prov_status = (raw.get("providerResponse") or {}).get("httpStatus") if isinstance(raw, dict) else None
        if prov_status == 429:
            return "ERROR", []

        dms = parse_outbound_people_run(
            raw,
            piva=t["piva"],
            domain=t["domain"],
            source_type=cfg["source_type"],
            min_priority=cfg["min_priority"],
        )
        return ("HIT", dms) if dms else ("EMPTY", [])

    def _process_one(t: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]]]:
        company_dms: dict[str, dict[str, Any]] = {}
        saw_error = False
        saw_stop = False
        any_completed = False
        for pass_name in passes:
            status, dms = _run_persona_pass(t, pass_name)
            if status in ("HIT", "EMPTY"):
                any_completed = True
                for d in dms:
                    k = str(d["dm_key"])
                    if k not in company_dms or int(d["role_priority"]) > int(company_dms[k]["role_priority"]):
                        company_dms[k] = d
            elif status == "ERROR":
                saw_error = True
            elif status in ("LOW_BALANCE", "BUDGET_CAP"):
                saw_stop = True
                break
            elif status == "SKIPPED":
                break
        if company_dms:
            return t["piva"], "HIT", list(company_dms.values())
        if saw_stop:
            return t["piva"], "LOW_BALANCE", []
        if saw_error and not any_completed:
            return t["piva"], "ERROR", []
        if any_completed:
            return t["piva"], "EMPTY", []
        return t["piva"], "SKIPPED", []

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futs = [pool.submit(_process_one, t) for t in targets]
        for fut in as_completed(futs):
            piva, status, dms = fut.result()
            if status == "HIT" and dms:
                companies_with_hits += 1
                checked_pivas.append(piva)
                for d in dms:
                    k = str(d["dm_key"])
                    if k not in best_dms or int(d["role_priority"]) > int(best_dms[k]["role_priority"]):
                        best_dms[k] = d
            elif status == "EMPTY":
                companies_empty += 1
                checked_pivas.append(piva)
            elif status in ("LOW_BALANCE", "BUDGET_CAP"):
                stopped_low_balance = True
            elif status == "ERROR":
                errors += 1

    if out_checked_pivas is not None:
        out_checked_pivas.extend(checked_pivas)

    all_dms = list(best_dms.values())
    bal_after = client.balance_usd()
    summary = {
        "mode": "people-linkedin",
        "persona": persona,
        "per_company_limit": per_company_limit,
        "targets_queued": len(targets),
        "companies_with_hits": companies_with_hits,
        "companies_empty": companies_empty,
        "errors": errors,
        "stopped_early_budget_or_floor": stopped_low_balance,
        "hit_rate_pct": round(100.0 * companies_with_hits / max(1, companies_with_hits + companies_empty + errors), 1),
        "total_people_linkedin_extracted": len(all_dms),
        "checked_pivas_count": len(checked_pivas),
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
        "balance_before_usd": bal_before,
        "balance_after_usd": bal_after,
        "delta_usd": round(bal_before - bal_after, 6),
        "low_balance_alert": bal_after <= LOW_BALANCE_ALERT_USD,
        "budget": client.budget.summary(),
    }
    return all_dms, summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Monid LinkedIn Company Headcount & People Enrichment.")
    parser.add_argument("--db", required=True, help="Local SQLite DB path")
    parser.add_argument("--mode", required=True, choices=["company-headcount", "people-linkedin", "recover-people-runs"])
    parser.add_argument("--limit", type=int, default=200, help="Max companies to process")
    parser.add_argument("--max-spend-usd", type=float, default=0.30, help="Hard USD spend cap")
    parser.add_argument("--low-balance-floor-usd", type=float, default=LOW_BALANCE_FLOOR_USD, help="Stop before balance falls below this USD floor")
    parser.add_argument("--domains-file", default="", help="Optional newline-separated domain allowlist (company-headcount mode)")
    parser.add_argument("--persona", default="exec", choices=["exec", "growth", "both"], help="Decision-maker persona filter (people-linkedin mode)")
    parser.add_argument("--per-company-limit", type=int, default=2, help="People per company per persona call (1..5)")
    parser.add_argument("--checkpoint-file", default="", help="Optional JSON checkpoint file storing checked_pivas (people-linkedin mode)")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent worker threads")
    parser.add_argument("--output-report", required=True, help="Aggregate JSON report path")
    args = parser.parse_args()

    db_path = Path(args.db)
    conn = init_db(db_path)

    if args.mode == "company-headcount":
        allowed_domains: set[str] = set()
        if args.domains_file:
            df_path = Path(args.domains_file)
            if df_path.exists():
                allowed_domains = {
                    ln.strip().lower().removeprefix("www.")
                    for ln in df_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                }
        dom_clause = ""
        params: list[Any] = []
        if args.domains_file:
            if not allowed_domains:
                rows = []
            else:
                ph = ",".join("?" for _ in allowed_domains)
                dom_clause = f"AND LOWER(s.domain) IN ({ph})"
                params.extend(sorted(allowed_domains))
                params.append(args.limit * 2)
                rows = conn.execute(
                    f"""
                    SELECT c.piva, c.company_name, s.domain, s.linkedin_urls
                    FROM site_signals s
                    JOIN companies c ON c.piva = s.piva
                    LEFT JOIN linkedin_company_profiles lp ON lp.domain = s.domain
                    WHERE c.website_resolution_status IN ('PIVA_VERIFIED', 'LEGACY_VERIFIED', 'PMI_OPEN_DATA')
                      AND lp.domain IS NULL
                      AND s.linkedin_urls IS NOT NULL AND s.linkedin_urls <> '' AND s.linkedin_urls <> '[]'
                      {dom_clause}
                    ORDER BY COALESCE(c.estimated_min_eur, 0) DESC, s.signal_score DESC
                    LIMIT ?
                    """,
                    tuple(params),
                ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT c.piva, c.company_name, s.domain, s.linkedin_urls
                FROM site_signals s
                JOIN companies c ON c.piva = s.piva
                LEFT JOIN linkedin_company_profiles lp ON lp.domain = s.domain
                WHERE c.website_resolution_status IN ('PIVA_VERIFIED', 'LEGACY_VERIFIED', 'PMI_OPEN_DATA')
                  AND lp.domain IS NULL
                  AND s.linkedin_urls IS NOT NULL AND s.linkedin_urls <> '' AND s.linkedin_urls <> '[]'
                ORDER BY COALESCE(c.estimated_min_eur, 0) DESC, s.signal_score DESC
                LIMIT ?
                """,
                (args.limit * 2,),
            ).fetchall()
        targets: list[dict[str, Any]] = []
        seen_doms: set[str] = set()
        for piva, cname, dom, li_raw in rows:
            slug = extract_linkedin_company_slug(li_raw)
            if not slug or dom in seen_doms:
                continue
            seen_doms.add(dom)
            targets.append({"piva": piva, "company_name": cname, "domain": dom, "slug": slug})
            if len(targets) >= args.limit:
                break

        budget = MonidBudget(max_calls=max(1, len(targets)), max_spend_usd=args.max_spend_usd)
        with MonidClient(budget=budget, timeout_s=50.0) as client:
            recs, summary = run_company_headcount_batch(
                client,
                targets,
                workers=args.workers,
                low_balance_floor_usd=args.low_balance_floor_usd,
            )
        upserted = upsert_linkedin_company_profiles(conn, recs)
        summary["profiles_upserted"] = upserted
    elif args.mode == "recover-people-runs":
        domain_to_piva = {
            str(r[0]).strip().lower().lstrip("www."): str(r[1])
            for r in conn.execute(
                "SELECT domain, piva FROM companies WHERE domain IS NOT NULL AND domain <> ''"
            ).fetchall()
        }
        with MonidClient(budget=MonidBudget(max_calls=1, max_spend_usd=0.0), timeout_s=30.0) as client:
            dms, summary = recover_people_runs(client, domain_to_piva)
        upserted = upsert_decision_makers(conn, dms)
        summary["decision_makers_upserted"] = upserted
    else:
        per_limit = max(1, min(5, int(args.per_company_limit)))
        checked_set: set[str] = set()
        cp_path = Path(args.checkpoint_file) if args.checkpoint_file else None
        if cp_path and cp_path.exists():
            try:
                cp_data = json.loads(cp_path.read_text(encoding="utf-8"))
                vals = cp_data.get("checked_pivas", []) if isinstance(cp_data, dict) else []
                checked_set = {str(p).strip() for p in vals if str(p).strip()}
            except Exception:
                checked_set = set()

        excl_source = "MONID_OUTBOUND_GROWTH" if args.persona == "growth" else "MONID_OUTBOUND_LINKEDIN"
        has_scores = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_scores'").fetchone()
        )
        score_join = "LEFT JOIN account_scores a ON a.piva = c.piva" if has_scores else ""
        score_order = "COALESCE(a.priority_score, 0) DESC," if has_scores else ""

        rows = conn.execute(
            f"""
            SELECT c.piva, c.company_name, s.domain,
                   COALESCE(lp.linkedin_url, '') AS lp_url,
                   s.linkedin_urls
            FROM site_signals s
            JOIN companies c ON c.piva = s.piva
            LEFT JOIN linkedin_company_profiles lp ON lp.domain = s.domain
            {score_join}
            WHERE c.website_resolution_status IN ('PIVA_VERIFIED', 'LEGACY_VERIFIED', 'PMI_OPEN_DATA')
              AND s.reachable = 1
              AND c.piva NOT IN (
                  SELECT DISTINCT piva FROM decision_makers WHERE source_type = ?
              )
              AND (
                  (lp.linkedin_url IS NOT NULL AND lp.linkedin_url <> '')
                  OR (s.linkedin_urls IS NOT NULL AND s.linkedin_urls <> '' AND s.linkedin_urls <> '[]')
              )
            ORDER BY {score_order}
                     COALESCE(lp.employee_count, 0) DESC,
                     COALESCE(c.estimated_min_eur, 0) DESC,
                     COALESCE(s.signal_score, 0) DESC
            """,
            (excl_source,),
        ).fetchall()
        targets = []
        for piva, cname, dom, lp_url, li_raw in rows:
            piva_s = str(piva).strip()
            if not piva_s or piva_s in checked_set:
                continue
            li_url = lp_url
            if not li_url:
                slug = extract_linkedin_company_slug(li_raw)
                if slug:
                    li_url = f"https://www.linkedin.com/company/{slug}"
            targets.append({"piva": piva_s, "company_name": cname, "domain": dom, "linkedin_url": li_url})
            if len(targets) >= args.limit:
                break

        calls_per_target = 2 if args.persona == "both" else 1
        budget = MonidBudget(max_calls=max(1, len(targets) * calls_per_target), max_spend_usd=args.max_spend_usd)
        newly_checked: list[str] = []
        with MonidClient(budget=budget, timeout_s=50.0) as client:
            dms, summary = run_people_linkedin_batch(
                client,
                targets,
                workers=args.workers,
                per_company_limit=per_limit,
                low_balance_floor_usd=args.low_balance_floor_usd,
                persona=args.persona,
                out_checked_pivas=newly_checked,
            )
        upserted = upsert_decision_makers(conn, dms)
        summary["decision_makers_upserted"] = upserted
        if cp_path:
            checked_set.update(newly_checked)
            cp_path.parent.mkdir(parents=True, exist_ok=True)
            cp_path.write_text(json.dumps({"checked_pivas": sorted(checked_set)}, indent=2), encoding="utf-8")
            summary["checkpoint_total_checked"] = len(checked_set)

    conn.close()
    out = Path(args.output_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
