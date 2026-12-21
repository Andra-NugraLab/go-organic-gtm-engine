"""Resumable, budget-capped Serper LinkedIn Company URL Discovery (Batch E3).

Finds official `https://www.linkedin.com/company/<slug>` pages for verified Italian
B2B companies whose website does not link to LinkedIn in its HTML/footer.
Applies strict domain/brand or distinctive-name + Italian-context verification
plus cross-company slug collision prevention before merging into `site_signals`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from go_organic_gtm.db import init_db
from go_organic_gtm.enrich.monid_client import extract_linkedin_company_slug
from go_organic_gtm.enrich.website_resolver import (
    GENERIC_STOPWORDS,
    SerperBudget,
    _sld,
    clean_search_name,
    extract_clean_tokens,
    fold_ascii,
)
from go_organic_gtm.env import load_local_env

LINKEDIN_COMPANY_URL_RE = re.compile(
    r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/company/([a-zA-Z0-9\-_%]+)",
    re.I,
)

BLOCKED_LINKEDIN_SLUGS = frozenset({
    "company", "linkedin", "showcase", "admin", "login", "signup",
    "jobs", "about", "people", "posts", "life", "school", "home",
    "mycompany", "setup", "unavailable",
})

BLOCKED_SLUG_SUBSTR_RE = re.compile(
    r"(?:^|-)(?:north-america|usa|us|uk|groupuk|ance|confindustria|hotel|cinema|circuito)(?:$|-)|groupuk$",
    re.I,
)

ITALIAN_CONTEXT_RE = re.compile(
    r"\b(?:italia|italy|s\.?\s*r\.?\s*l\.?|s\.?\s*p\.?\s*a\.?|milano|roma|torino|bologna|"
    r"napoli|firenze|veneto|lombardia|piemonte|lazio|emilia|toscana|puglia|campania|"
    r"sicilia|sede|impianti|costruzioni|azienda)\b",
    re.I,
)

VERIFIED_STATUSES = ("PIVA_VERIFIED", "LEGACY_VERIFIED", "PMI_OPEN_DATA")


def build_linkedin_query(company_name: str, domain: str, region: str = "") -> str:
    clean_name = clean_search_name(company_name)
    if len(clean_name) < 4:
        sld = _sld(domain)
        return f'site:linkedin.com/company "{clean_name}" "{sld}" Italia'
    geo = (region or "").strip() or "Italia"
    return f'site:linkedin.com/company "{clean_name}" {geo}'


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
    return []


def has_italian_linkedin_context(
    link: str,
    title: str,
    snippet: str,
    region: str = "",
    province_name: str = "",
) -> bool:
    link_low = (link or "").lower()
    if "it.linkedin.com/" in link_low:
        return True
    blob = fold_ascii(f"{title} {snippet}").lower()
    for geo in (region, province_name):
        g = fold_ascii((geo or "").strip()).lower()
        if len(g) >= 3 and re.search(rf"\b{re.escape(g)}\b", blob):
            return True
    return bool(ITALIAN_CONTEXT_RE.search(blob))


def pick_verified_linkedin_url(
    organic_results: list[dict[str, Any]],
    *,
    company_name: str,
    domain: str,
    region: str = "",
    province_name: str = "",
    claimed_slugs: set[str] | None = None,
) -> tuple[str, str, str] | None:
    """Return `(canonical_url, slug, match_reason)` or `None` if no result passes verification."""
    blocked = claimed_slugs or set()
    dom_low = (domain or "").strip().lower().removeprefix("www.")
    sld = _sld(dom_low)
    sld_core = re.sub(r"(?:srls|srl|spa|group|italia)$", "", sld)
    if len(sld_core) < 4:
        sld_core = sld
    sld_ok = len(sld_core) >= 4 and sld_core not in GENERIC_STOPWORDS

    company_tokens = extract_clean_tokens(company_name)
    distinctive = [
        t for t in company_tokens
        if t not in GENERIC_STOPWORDS and len(t) >= 3
    ]

    anchor_prefixes: set[str] = set()
    if sld_ok:
        anchor_prefixes.add(re.sub(r"[^a-z0-9]", "", sld_core))
    if company_tokens:
        t0 = company_tokens[0]
        if len(t0) >= 4 and t0 not in GENERIC_STOPWORDS:
            anchor_prefixes.add(t0)
        elif len(company_tokens) >= 2:
            pair = company_tokens[0] + company_tokens[1]
            if len(pair) >= 4:
                anchor_prefixes.add(pair)
    if distinctive and (
        (len(distinctive) >= 2 and len(distinctive[0]) >= 5)
        or (company_tokens and company_tokens[0] in GENERIC_STOPWORDS)
    ):
        anchor_prefixes.add(distinctive[0])
    anchor_prefixes = {p for p in anchor_prefixes if len(p) >= 4}

    for item in organic_results:
        link = str(item.get("link") or "").strip()
        m = LINKEDIN_COMPANY_URL_RE.search(link)
        if not m:
            continue
        raw_slug = m.group(1).strip().strip("/").lower()
        base_url = f"https://www.linkedin.com/company/{raw_slug}"
        slug = extract_linkedin_company_slug(base_url)
        if not slug:
            continue
        slug_low = slug.lower()
        if slug_low in BLOCKED_LINKEDIN_SLUGS or slug_low in blocked:
            continue
        if BLOCKED_SLUG_SUBSTR_RE.search(slug_low):
            continue
        slug_alnum = re.sub(r"[^a-z0-9]", "", slug_low)
        if len(slug_alnum) < 4:
            continue
        canonical_url = f"https://www.linkedin.com/company/{slug_low}"

        title = str(item.get("title") or "")
        snippet = str(item.get("snippet") or "")
        title_low = fold_ascii(title).lower()
        snippet_low = fold_ascii(snippet).lower()
        slug_anchored = any(slug_alnum.startswith(pref) for pref in anchor_prefixes)

        # Check A: Full domain explicitly listed in snippet + brand anchor in slug
        if dom_low and dom_low in snippet_low:
            has_domain_or_brand_in_slug = (
                slug_anchored
                or (len(sld_core) >= 4 and sld_core in slug_alnum)
                or any(len(t) >= 5 and t in slug_alnum for t in distinctive)
            )
            if has_domain_or_brand_in_slug:
                return canonical_url, slug_low, "DOMAIN_IN_SNIPPET"
            continue

        # All non-domain matches require slug-start anchor (blocks snippet-only & prefix collisions)
        if not slug_anchored:
            continue

        if sld_ok and (slug_alnum.startswith(sld_core) or sld in slug_alnum):
            return canonical_url, slug_low, "SLD_BRAND_MATCH"

        # Check B: Distinctive company-name tokens + Italian context
        if not distinctive:
            continue
        if not has_italian_linkedin_context(link, title, snippet, region=region, province_name=province_name):
            continue
        haystack = f"{title_low} {slug_low}"
        if len(distinctive) == 1:
            tok = distinctive[0]
            if len(tok) >= 5 and re.search(rf"\b{re.escape(tok)}\b", haystack):
                return canonical_url, slug_low, "NAME_SINGLE_IT_MATCH"
        else:
            hits = sum(1 for tok in distinctive if re.search(rf"\b{re.escape(tok)}\b", haystack))
            if hits >= math.ceil(0.6 * len(distinctive)):
                return canonical_url, slug_low, "NAME_MULTI_IT_MATCH"

    return None


async def search_linkedin_one(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    budget: SerperBudget,
    serper_key: str,
    target: dict[str, str],
) -> tuple[dict[str, str], list[dict[str, Any]], int | None, bool]:
    """Return `(target, organic_results, status_code, budget_ok)`."""
    if not await budget.acquire():
        return target, [], None, False
    query = build_linkedin_query(target["company_name"], target["domain"], target.get("region", ""))
    async with sem:
        try:
            r = await client.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": serper_key, "Content-Type": "application/json"},
                json={"q": query, "gl": "it", "hl": "it", "num": 5},
                timeout=12.0,
            )
            if r.status_code != 200:
                return target, [], r.status_code, True
            organic = r.json().get("organic", [])
            return target, (organic if isinstance(organic, list) else []), 200, True
        except Exception:
            return target, [], 0, True


async def run_discovery_batch(
    targets: list[dict[str, str]],
    *,
    max_serper_calls: int,
    concurrency: int = 8,
    claimed_slugs: set[str] | None = None,
) -> tuple[list[dict[str, str]], list[str], dict[str, Any]]:
    serper_key = os.getenv("SERPER_API_KEY", "").strip()
    if not serper_key:
        raise SystemExit("SERPER_API_KEY is missing in environment / .env.")

    t0 = time.perf_counter()
    budget = SerperBudget(max_serper_calls)
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    claimed = set(claimed_slugs or set())
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency)

    async with httpx.AsyncClient(limits=limits) as client:
        outcomes = await asyncio.gather(
            *(search_linkedin_one(client, sem, budget, serper_key, t) for t in targets)
        )

    matches: list[dict[str, str]] = []
    checked_domains: list[str] = []
    match_reasons: Counter[str] = Counter()
    http_status_counts: Counter[str] = Counter()
    no_match = 0
    skipped_budget = 0
    fatal_http_errors = 0

    for target, organic, status_code, budget_ok in outcomes:
        if not budget_ok:
            skipped_budget += 1
            continue
        if status_code is not None:
            http_status_counts[str(status_code)] += 1
        if status_code in (400, 401, 403, 429):
            fatal_http_errors += 1
            continue
        if status_code != 200:
            continue
        checked_domains.append(target["domain"])
        res = pick_verified_linkedin_url(
            organic,
            company_name=target["company_name"],
            domain=target["domain"],
            region=target.get("region", ""),
            province_name=target.get("province_name", ""),
            claimed_slugs=claimed,
        )
        if res is None:
            no_match += 1
            continue
        canonical_url, slug, reason = res
        claimed.add(slug)
        match_reasons[reason] += 1
        matches.append({
            "piva": target["piva"],
            "domain": target["domain"],
            "linkedin_url": canonical_url,
            "slug": slug,
            "match_reason": reason,
        })

    queried = len(checked_domains)
    summary: dict[str, Any] = {
        "targets_queued": len(targets),
        "serper_calls_used": budget.used,
        "max_serper_calls": budget.max_calls,
        "domains_checked_ok": queried,
        "matches_found": len(matches),
        "hit_rate_pct": round(100.0 * len(matches) / queried, 1) if queried else 0.0,
        "no_match": no_match,
        "skipped_budget": skipped_budget,
        "fatal_http_errors": fatal_http_errors,
        "match_reasons": dict(match_reasons),
        "http_status_counts": dict(http_status_counts),
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
    }
    return matches, checked_domains, summary


def merge_linkedin_urls_into_db(conn: Any, matches: list[dict[str, str]]) -> int:
    updated = 0
    with conn:
        for m in matches:
            dom = m["domain"]
            url = m["linkedin_url"]
            row = conn.execute(
                "SELECT linkedin_urls FROM site_signals WHERE domain = ?",
                (dom,),
            ).fetchone()
            if not row:
                continue
            existing = _parse_json_list(row[0])
            if any("linkedin.com/company" in u.lower() for u in existing):
                continue
            if url not in existing:
                existing.append(url)
            conn.execute(
                "UPDATE site_signals SET linkedin_urls = ? WHERE domain = ?",
                (json.dumps(existing, ensure_ascii=False), dom),
            )
            updated += 1
    return updated


def load_claimed_slugs(conn: Any) -> set[str]:
    slugs: set[str] = set()
    for (raw,) in conn.execute(
        "SELECT linkedin_urls FROM site_signals WHERE linkedin_urls IS NOT NULL AND linkedin_urls <> '' AND linkedin_urls <> '[]'"
    ).fetchall():
        for u in _parse_json_list(raw):
            s = extract_linkedin_company_slug(u)
            if s:
                slugs.add(s.lower())
    has_lp = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='linkedin_company_profiles'"
    ).fetchone()
    if has_lp:
        for (s,) in conn.execute("SELECT slug FROM linkedin_company_profiles WHERE slug IS NOT NULL AND slug <> ''").fetchall():
            slugs.add(str(s).strip().lower())
    return slugs


def load_checkpoint(path_str: str) -> set[str]:
    if not path_str:
        return set()
    p = Path(path_str)
    if not p.exists():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        vals = data.get("checked_domains", []) if isinstance(data, dict) else []
        return {str(d).strip().lower() for d in vals if str(d).strip()}
    except Exception:
        return set()


def save_checkpoint(path_str: str, checked: set[str]) -> None:
    if not path_str:
        return
    p = Path(path_str)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"checked_domains": sorted(checked)}, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Resumable Serper LinkedIn company URL discovery (Batch E3).")
    parser.add_argument("--db", required=True, help="Local SQLite DB path")
    parser.add_argument("--env-file", default="", help="Optional explicit .env file path")
    parser.add_argument("--tiers", default="TIER_1_MIDMARKET_10M,TIER_2_MIDMARKET_5M", help="Comma-separated icp_tier filter")
    parser.add_argument("--limit", type=int, default=300, help="Max companies to query")
    parser.add_argument("--max-serper-calls", type=int, default=300, help="Hard Serper API call cap")
    parser.add_argument("--concurrency", type=int, default=8, help="Concurrent HTTP requests")
    parser.add_argument("--checkpoint-file", default="", help="JSON file storing already-checked domains")
    parser.add_argument("--output-domains-file", default="", help="Optional newline list of newly discovered domains")
    parser.add_argument("--output-report", required=True, help="Aggregate JSON report path (zero PII)")
    args = parser.parse_args()

    load_local_env(env_file=args.env_file or None, override=bool(args.env_file))
    conn = init_db(Path(args.db))
    checked_set = load_checkpoint(args.checkpoint_file)
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    tier_ph = ",".join("?" for _ in tiers)
    st_sql = ", ".join(f"'{s}'" for s in VERIFIED_STATUSES)

    rows = conn.execute(
        f"""
        SELECT c.piva, c.company_name, s.domain, COALESCE(c.region, ''), COALESCE(c.province_name, '')
        FROM account_scores a
        JOIN companies c ON c.piva = a.piva
        JOIN site_signals s ON s.domain = c.domain
        WHERE c.website_resolution_status IN ({st_sql})
          AND s.reachable = 1
          AND a.missing_enrichment LIKE '%LINKEDIN_COMPANY_URL%'
          AND a.icp_tier IN ({tier_ph})
        ORDER BY a.priority_score DESC, c.estimated_min_eur DESC
        """,
        tuple(tiers),
    ).fetchall()

    targets: list[dict[str, str]] = []
    seen_doms: set[str] = set()
    for piva, cname, dom, region, prov in rows:
        dom_low = str(dom or "").strip().lower()
        if not dom_low or dom_low in checked_set or dom_low in seen_doms:
            continue
        seen_doms.add(dom_low)
        targets.append({
            "piva": str(piva),
            "company_name": str(cname or ""),
            "domain": dom_low,
            "region": str(region or ""),
            "province_name": str(prov or ""),
        })
        if len(targets) >= args.limit:
            break

    claimed_slugs = load_claimed_slugs(conn)
    matches, checked_now, summary = asyncio.run(
        run_discovery_batch(
            targets,
            max_serper_calls=args.max_serper_calls,
            concurrency=args.concurrency,
            claimed_slugs=claimed_slugs,
        )
    )
    updated_rows = merge_linkedin_urls_into_db(conn, matches)
    conn.close()

    checked_set.update(checked_now)
    save_checkpoint(args.checkpoint_file, checked_set)

    if args.output_domains_file:
        out_df = Path(args.output_domains_file)
        out_df.parent.mkdir(parents=True, exist_ok=True)
        out_df.write_text("\n".join(sorted({m["domain"] for m in matches})) + ("\n" if matches else ""), encoding="utf-8")

    summary["site_signals_updated"] = updated_rows
    summary["checkpoint_total_checked"] = len(checked_set)
    out = Path(args.output_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
