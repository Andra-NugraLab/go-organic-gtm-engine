"""Resumable, Codex-ready Italian B2B Website Resolver.

Tier 1 (EUR 0, zero rate-limit):
  - Generates deterministic Italian corporate domain candidates from company_name
  - Fast async DNS pre-check (skips NXDOMAIN in ~10ms)
  - Async HTTP fetch + Art. 2250 c.c. 11-digit P.IVA footer verification (100% homonym-safe)
  - Rejects any candidate displaying a *different* 11-digit P.IVA in its footer

Tier 2 (Optional pluggable search API via SERPER_API_KEY / BRAVE_API_KEY env var):
  - Queries official search APIs, filters directory domains, and still anchors by P.IVA

Checkpoints every batch into SQLite (`website_resolution_status`) so Codex can run
subsequent `--limit 500` batches without ever re-checking processed rows.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import time
import unicodedata
from collections import Counter
from pathlib import Path
from urllib.parse import urljoin

import httpx

from go_organic_gtm.db import init_db, update_website_resolution
from go_organic_gtm.enrich.async_crawler import UA, clean_domain, extract_pivas_from_html, pick_subpages

LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:s\.?\s*r\.?\s*l\.?\s*s?\.?|s\.?\s*p\.?\s*a\.?|s\.?\s*n\.?\s*c\.?|"
    r"s\.?\s*a\.?\s*s\.?|s\.?\s*c\.?\s*a\.?\s*r\.?\s*l\.?|societa['`]?|"
    r"unipersonale|a\s+socio\s+unico|in\s+liquidazione|soc\.?|di\s+.*$)\b",
    re.I,
)

GENERIC_STOPWORDS = frozenset({
    "di", "del", "della", "delle", "dei", "degli", "da", "e", "ed", "la", "le", "il", "lo", "i", "gli",
    "per", "con", "in", "a", "su", "srl", "spa", "srls", "snc", "sas", "gruppo", "group", "italia",
    "impianti", "costruzioni", "servizi", "service", "engineering", "tecnologie", "sistemi", "edilizia",
})

DIRECTORY_DOMAINS = frozenset({
    "reportaziende.it", "ufficiocamerale.it", "fatturatoitalia.it", "paginegialle.it",
    "paginebianche.it", "kompass.com", "europages.it", "europages.com", "linkedin.com",
    "facebook.com", "instagram.com", "registroimprese.it", "informazione-aziende.it",
    "creditsafe.com", "dnb.com", "atoka.io", "aziende.it", "impresa.italia.it",
    "icribis.com", "visura.it", "tuttoimpresa.it", "infoimprese.it", "google.com",
    "wikipedia.org", "youtube.com",
})


def fold_ascii(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def extract_clean_tokens(company_name: str) -> list[str]:
    base = fold_ascii(company_name).lower()
    base = LEGAL_SUFFIX_RE.sub(" ", base)
    base = re.sub(r"[^a-z0-9]+", " ", base).strip()
    return [t for t in base.split() if len(t) >= 2]


def generate_domain_candidates(company_name: str) -> list[str]:
    tokens = extract_clean_tokens(company_name)
    if not tokens:
        return []
    is_srl = bool(re.search(r"\bs\.?\s*r\.?\s*l\.?\b", company_name or "", re.I))
    joined = "".join(tokens)
    hyphen = "-".join(tokens)

    cands: list[str] = []
    if 3 <= len(joined) <= 32:
        cands.append(f"{joined}.it")
        if is_srl and len(joined) <= 26:
            cands.append(f"{joined}srl.it")
        cands.append(f"{joined}.com")
        cands.append(f"{joined}.eu")
    if len(tokens) >= 2 and 4 <= len(hyphen) <= 32 and hyphen != joined:
        cands.append(f"{hyphen}.it")
    if len(tokens) >= 3:
        first_two = "".join(tokens[:2])
        if 6 <= len(first_two) <= 28 and f"{first_two}.it" not in cands:
            cands.append(f"{first_two}.it")
    elif len(tokens) == 2 and len(tokens[0]) >= 5 and tokens[0] not in GENERIC_STOPWORDS:
        if f"{tokens[0]}.it" not in cands:
            cands.append(f"{tokens[0]}.it")

    return list(dict.fromkeys(cands))[:6]


def is_directory_domain(domain: str) -> bool:
    d = (domain or "").lower().lstrip("www.")
    return any(d == bad or d.endswith("." + bad) for bad in DIRECTORY_DOMAINS)


async def dns_exists(host: str, timeout: float = 3.0) -> bool:
    loop = asyncio.get_running_loop()
    try:
        await asyncio.wait_for(
            loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM),
            timeout=timeout,
        )
        return True
    except Exception:
        return False


def verify_html_against_company(html: str, expected_piva: str, company_name: str) -> str:
    """Return 'PIVA_VERIFIED', 'PIVA_MISMATCH', 'CANDIDATE_NAME_MATCH', or 'NO_MATCH'."""
    if not html:
        return "NO_MATCH"
    # 1. Explicit Art. 2250 c.c. P.IVA check
    pivas = set(extract_pivas_from_html(html))
    if expected_piva and expected_piva in pivas:
        return "PIVA_VERIFIED"
    # Also check raw 11-digit string inside <footer>
    m_footer = re.search(r"(?is)<footer\b.*?</footer>", html)
    footer_text = re.sub(r"(?s)<[^>]+>", " ", m_footer.group(0)) if m_footer else html[-8000:]
    if expected_piva and re.search(rf"(?<!\d){re.escape(expected_piva)}(?!\d)", footer_text):
        return "PIVA_VERIFIED"

    # Guard against Italian homonyms: if site explicitly publishes a DIFFERENT P.IVA, reject!
    if expected_piva and pivas and expected_piva not in pivas:
        return "PIVA_MISMATCH"

    # 2. Fallback: title/h1 distinctive token match (only when no conflicting P.IVA exists)
    distinctive = [t for t in extract_clean_tokens(company_name) if t not in GENERIC_STOPWORDS and len(t) >= 4]
    if not distinctive:
        return "NO_MATCH"
    title_m = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    h1_m = re.search(r"(?is)<h1[^>]*>(.*?)</h1>", html)
    head_txt = fold_ascii(f"{title_m.group(1) if title_m else ''} {h1_m.group(1) if h1_m else ''}").lower()
    if all(tok in head_txt for tok in distinctive[:2]):
        return "CANDIDATE_NAME_MATCH"
    return "NO_MATCH"


async def search_tier2_candidates(
    client: httpx.AsyncClient,
    company_name: str,
    province: str,
) -> list[str]:
    """Optional Tier 2 search API hook (activates only if SERPER_API_KEY or BRAVE_API_KEY is set)."""
    serper_key = os.getenv("SERPER_API_KEY", "").strip()
    if serper_key:
        try:
            r = await client.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": serper_key, "Content-Type": "application/json"},
                json={"q": f'"{company_name}" {province} sito ufficiale', "gl": "it", "hl": "it", "num": 5},
                timeout=8.0,
            )
            if r.status_code == 200:
                urls = [item.get("link", "") for item in r.json().get("organic", [])]
                return [u for u in urls if u and not is_directory_domain(clean_domain(u))][:3]
        except Exception:
            pass

    brave_key = os.getenv("BRAVE_API_KEY", "").strip()
    if brave_key:
        try:
            r = await client.get(
                "https://api.search.brave.com/res/v1/web/search",
                headers={"X-Subscription-Token": brave_key, "Accept": "application/json"},
                params={"q": f'"{company_name}" {province}', "count": 5},
                timeout=8.0,
            )
            if r.status_code == 200:
                urls = [item.get("url", "") for item in r.json().get("web", {}).get("results", [])]
                return [u for u in urls if u and not is_directory_domain(clean_domain(u))][:3]
        except Exception:
            pass
    return []


async def probe_candidate_url(
    client: httpx.AsyncClient,
    url: str,
    expected_piva: str,
    company_name: str,
) -> tuple[str, str]:
    try:
        r = await client.get(url)
        if r.status_code >= 400:
            return "NO_MATCH", ""
        html = r.text[:600_000]
        final_url = str(r.url)
        verdict = verify_html_against_company(html, expected_piva, company_name)
        if verdict == "PIVA_VERIFIED":
            return verdict, final_url
        if verdict == "PIVA_MISMATCH":
            return verdict, ""
        # Check 1 contact/privacy subpage for P.IVA if homepage didn't list it
        dom = clean_domain(final_url)
        for sub in pick_subpages(html, final_url, dom, limit=1):
            try:
                rs = await client.get(sub)
                if rs.status_code == 200:
                    sub_verdict = verify_html_against_company(rs.text[:400_000], expected_piva, company_name)
                    if sub_verdict == "PIVA_VERIFIED":
                        return "PIVA_VERIFIED", final_url
                    if sub_verdict == "PIVA_MISMATCH":
                        return "PIVA_MISMATCH", ""
            except Exception:
                pass
        if verdict == "CANDIDATE_NAME_MATCH":
            return verdict, final_url
    except Exception:
        pass
    return "NO_MATCH", ""


async def resolve_one(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    rec: dict[str, str],
) -> dict[str, str]:
    piva = rec["piva"]
    name = rec["company_name"]
    prov = rec.get("province_name", "")

    async with sem:
        cands = generate_domain_candidates(name)
        # Fast parallel DNS pre-check
        dns_flags = await asyncio.gather(*(dns_exists(c) for c in cands))
        live_cands = [c for c, ok in zip(cands, dns_flags) if ok]

        name_match_fallback = ""
        for dom in live_cands:
            for prefix in ("https://www.", "https://"):
                verdict, final_url = await probe_candidate_url(client, prefix + dom, piva, name)
                if verdict == "PIVA_VERIFIED":
                    return {
                        "piva": piva,
                        "website_url": final_url,
                        "domain": clean_domain(final_url),
                        "website_resolution_status": "PIVA_VERIFIED",
                        "website_match_confidence": "TIER1_SLUG_PIVA",
                    }
                if verdict == "CANDIDATE_NAME_MATCH" and not name_match_fallback:
                    name_match_fallback = final_url
                    break
                if verdict == "PIVA_MISMATCH":
                    break

        # Optional Tier 2 search API fallback (only if API key configured)
        tier2_urls = await search_tier2_candidates(client, name, prov)
        for u in tier2_urls:
            verdict, final_url = await probe_candidate_url(client, u, piva, name)
            if verdict == "PIVA_VERIFIED":
                return {
                    "piva": piva,
                    "website_url": final_url,
                    "domain": clean_domain(final_url),
                    "website_resolution_status": "PIVA_VERIFIED",
                    "website_match_confidence": "TIER2_SEARCH_PIVA",
                }
            if verdict == "CANDIDATE_NAME_MATCH" and not name_match_fallback:
                name_match_fallback = final_url

        if name_match_fallback:
            return {
                "piva": piva,
                "website_url": name_match_fallback,
                "domain": clean_domain(name_match_fallback),
                "website_resolution_status": "CANDIDATE_NAME_MATCH",
                "website_match_confidence": "NAME_TITLE_ONLY",
            }

        return {
            "piva": piva,
            "website_url": "",
            "domain": "",
            "website_resolution_status": "UNRESOLVED_SLUG",
            "website_match_confidence": "",
        }


async def run_batch(
    targets: list[dict[str, str]],
    concurrency: int = 20,
    timeout: float = 8.0,
) -> tuple[list[dict[str, str]], dict[str, object]]:
    t0 = time.perf_counter()
    sem = asyncio.Semaphore(concurrency)
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(
        headers={"User-Agent": UA},
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
        limits=limits,
    ) as client:
        results = await asyncio.gather(*(resolve_one(client, sem, rec) for rec in targets))

    elapsed = round(time.perf_counter() - t0, 2)
    counts = Counter(r["website_resolution_status"] for r in results)
    n = len(targets)
    summary = {
        "tested": n,
        "concurrency": concurrency,
        "elapsed_seconds": elapsed,
        "companies_per_second": round(n / elapsed, 2) if elapsed > 0 else 0.0,
        "piva_verified": counts.get("PIVA_VERIFIED", 0),
        "piva_verified_pct": round(100.0 * counts.get("PIVA_VERIFIED", 0) / n, 1) if n else 0.0,
        "candidate_name_match": counts.get("CANDIDATE_NAME_MATCH", 0),
        "unresolved_slug": counts.get("UNRESOLVED_SLUG", 0),
        "total_resolved_or_candidate": counts.get("PIVA_VERIFIED", 0) + counts.get("CANDIDATE_NAME_MATCH", 0),
        "tier2_api_enabled": bool(os.getenv("SERPER_API_KEY") or os.getenv("BRAVE_API_KEY")),
    }
    return results, summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Resumable Italian B2B Website Resolver (Codex-ready CLI).")
    parser.add_argument("--db", required=True, help="SQLite DB path")
    parser.add_argument("--limit", type=int, default=50, help="Batch size (default 50)")
    parser.add_argument("--region", default="", help="Optional region filter (e.g. Lombardia)")
    parser.add_argument("--cluster", default="", help="Optional sector_cluster filter")
    parser.add_argument("--concurrency", type=int, default=20, help="Async concurrency")
    parser.add_argument("--output-report", required=True, help="Aggregate JSON report path")
    args = parser.parse_args()

    conn = init_db(Path(args.db))
    where = ["(website_url IS NULL OR website_url = '')", "website_resolution_status = 'PENDING'"]
    params: list[object] = []
    if args.region:
        where.append("region = ?")
        params.append(args.region)
    if args.cluster:
        where.append("sector_cluster = ?")
        params.append(args.cluster)
    params.append(args.limit)

    sql = f"""
    SELECT piva, company_name, province_name
    FROM companies
    WHERE {' AND '.join(where)}
    ORDER BY estimated_min_eur DESC, company_name ASC
    LIMIT ?
    """
    rows = conn.execute(sql, params).fetchall()
    targets = [{"piva": r[0], "company_name": r[1], "province_name": r[2] or ""} for r in rows]

    results, summary = asyncio.run(run_batch(targets, concurrency=args.concurrency))
    update_website_resolution(conn, results)
    conn.close()

    summary["region_filter"] = args.region or "ALL"
    summary["cluster_filter"] = args.cluster or "ALL"

    out = Path(args.output_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
