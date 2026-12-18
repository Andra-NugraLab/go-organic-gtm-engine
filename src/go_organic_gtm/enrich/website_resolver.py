"""Resumable, Codex-ready Italian B2B Website Resolver.

Tier 1 (EUR 0, zero rate-limit):
  - Generates deterministic Italian corporate domain candidates from company_name
  - Fast async DNS pre-check (skips NXDOMAIN in ~10ms)
  - Async HTTP fetch + Art. 2250 c.c. 11-digit P.IVA footer & legal-subpage verification
  - Rejects parked/broker/redirect domains and conflicting P.IVA homonyms

Tier 2 (Optional pluggable search API via SERPER_API_KEY / BRAVE_API_KEY env var):
  - Queries official search APIs with a strict credit cap (--max-serper-calls)
  - Filters directory/parked domains and still anchors by P.IVA + Italian-ness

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
from go_organic_gtm.enrich.async_crawler import BAD_EXT, UA, clean_domain, extract_pivas_from_html
from go_organic_gtm.env import load_local_env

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
    "edili", "edile", "lavori", "generali", "industriali", "industriale", "tecnica", "impiantistica",
    "termoidraulica", "meccanica", "italiana", "nord", "sud", "roma", "milano", "studio", "impresa",
})

DIRECTORY_DOMAINS = frozenset({
    "reportaziende.it", "ufficiocamerale.it", "fatturatoitalia.it", "paginegialle.it",
    "paginebianche.it", "kompass.com", "europages.it", "europages.com", "linkedin.com",
    "facebook.com", "instagram.com", "registroimprese.it", "informazione-aziende.it",
    "creditsafe.com", "dnb.com", "atoka.io", "aziende.it", "impresa.italia.it",
    "icribis.com", "visura.it", "tuttoimpresa.it", "infoimprese.it", "google.com",
    "wikipedia.org", "youtube.com", "rome2rio.com", "highergov.com", "infobel.com",
    "grabjobs.co", "industrychemistry.com", "unina.it", "indeed.com", "glassdoor.it",
    "glassdoor.com", "infojobs.it", "finalscout.com", "rocketreach.co", "zoominfo.com",
    "lusha.com", "apollo.io", "signalhire.com", "cri.it", "unae.it", "unict.it", "ingenio-web.it", "xrayfinance.it", "buildings.com",
    "topaziende.quotidiano.net", "quotidiano.net", "registroaziende.it", "ee-partner.com",
    "fatturatoazienda.it", "fatturatoaziende.it", "visurissima.it", "trustbuild.it",
    "edilnet.it", "amministrazionicomunali.it", "reportazienda.it", "fabiodisconzi.com",
    "helioswatt.org", "ancealessandria.it", "anceemilia.it", "lavorincasa.it",
    "coobiz.it", "auditservicecertification.com", "marketingaziende.it", "camcom.it",
})

PARKED_OR_REDIRECT_DOMAINS = frozenset({
    "nidoma.com", "domainseller.site", "atom.com", "sedo.com", "sedoparking.com",
    "dan.com", "afternic.com", "hugedomains.com", "godaddy.com", "bodis.com",
    "parkingcrew.net", "above.com", "namecheap.com", "opensea.io", "x.com",
    "twitter.com", "tiktok.com", "pinterest.com", "linktr.ee", "wordpress.com",
    "blogspot.com", "wixsite.com",
})

BLOCKED_PORTAL_DOMAIN_RE = re.compile(
    r"(?:^|\.)(?:[a-z0-9-]+today\.it|(?:provincia|comune|regione|ance)\.[a-z0-9.-]+\.it|(?:confindustria|ance)[a-z0-9.-]*\.it|[a-z0-9-]+\.gov\.it)$",
    re.I,
)

PARKING_HTML_RE = re.compile(
    r"(?:domain\s+is\s+for\s+sale|buy\s+this\s+domain|questo\s+dominio\s+(?:e|è)\s+in\s+vendita|"
    r"dominio\s+parcheggiato|parked\s+(?:free|domain)|make\s+an\s+offer\s+on\s+this\s+domain|"
    r"domain\s+broker|nidoma\.com|sedoparking|atom\.com/lpd|courtesy\s+of\s+godaddy)",
    re.I,
)

ITALIAN_SIGNAL_RE = re.compile(
    r"(?:\+39|0039|partita\s*iva|p\.?\s*iva|codice\s*fiscale|\bs\.?\s*r\.?\s*l\.?\b|"
    r"\bs\.?\s*p\.?\s*a\.?\b|\bcontatti\b|\bchi\s+siamo\b|\bsede\s+legale\b)",
    re.I,
)

PIVA_SUBPAGE_PRIORITY = (
    "privacy", "note-legali", "legal", "cookie", "contatt", "contact",
    "societa-trasparente", "chi-siamo", "azienda",
)


class SerperBudget:
    """Async-safe credit cap for Tier 2 search API calls."""

    def __init__(self, max_calls: int) -> None:
        self.max_calls = max(0, int(max_calls))
        self.used = 0
        self._lock = asyncio.Lock()

    async def acquire(self) -> bool:
        async with self._lock:
            if self.used >= self.max_calls:
                return False
            self.used += 1
            return True


def fold_ascii(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def extract_clean_tokens(company_name: str) -> list[str]:
    base = fold_ascii(company_name).lower()
    base = LEGAL_SUFFIX_RE.sub(" ", base)
    base = re.sub(r"[^a-z0-9]+", " ", base).strip()
    return [t for t in base.split() if len(t) >= 2]


def clean_search_name(company_name: str) -> str:
    cleaned = LEGAL_SUFFIX_RE.sub(" ", (company_name or "").replace('"', " "))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -.,")
    return cleaned or (company_name or "").strip()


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


def is_parked_or_blocked_domain(domain: str) -> bool:
    d = (domain or "").lower().lstrip("www.")
    if not d:
        return True
    if BLOCKED_PORTAL_DOMAIN_RE.search(d):
        return True
    return is_directory_domain(d) or any(
        d == bad or d.endswith("." + bad) for bad in PARKED_OR_REDIRECT_DOMAINS
    )


def _sld(domain: str) -> str:
    parts = [p for p in (domain or "").lower().lstrip("www.").split(".") if p]
    return parts[-2] if len(parts) >= 2 else (parts[0] if parts else "")


def pick_piva_subpages(home_html: str, base_url: str, domain: str, limit: int = 2) -> list[str]:
    """Select subpages prioritized for Art. 2250 c.c. P.IVA verification."""
    scored: list[tuple[int, str]] = []
    seen: set[str] = {base_url.rstrip("/")}
    for href in re.findall(r'(?is)<a\b[^>]*href=["\']([^"\']+)["\']', home_html):
        if href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full = urljoin(base_url, href.strip())
        if clean_domain(full) != domain:
            continue
        low = full.lower()
        if any(low.endswith(ext) for ext in BAD_EXT):
            continue
        norm = full.rstrip("/")
        if norm in seen:
            continue
        for prio, hint in enumerate(PIVA_SUBPAGE_PRIORITY):
            if hint in low:
                seen.add(norm)
                scored.append((prio, full))
                break
    scored.sort(key=lambda item: item[0])
    return [u for _, u in scored[:limit]]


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


def has_italian_site_signal(html: str, domain: str, province: str = "") -> bool:
    if (domain or "").lower().endswith(".it"):
        return True
    if re.search(r'<html[^>]*\blang=["\']it\b', html, re.I):
        return True
    if ITALIAN_SIGNAL_RE.search(html):
        return True
    if province and len(province.strip()) >= 4:
        if re.search(rf"\b{re.escape(province.strip())}\b", html, re.I):
            return True
    return False


def verify_html_against_company(
    html: str,
    expected_piva: str,
    company_name: str,
    final_url: str = "",
    province: str = "",
) -> str:
    """Return 'PIVA_VERIFIED', 'PIVA_MISMATCH', 'CANDIDATE_NAME_MATCH', or 'NO_MATCH'."""
    if not html:
        return "NO_MATCH"
    dom = clean_domain(final_url) if final_url else ""
    if dom and is_parked_or_blocked_domain(dom):
        return "NO_MATCH"
    if PARKING_HTML_RE.search(html):
        return "NO_MATCH"

    # 1. Explicit Art. 2250 c.c. P.IVA check
    pivas = set(extract_pivas_from_html(html))
    if expected_piva and expected_piva in pivas:
        return "PIVA_VERIFIED"

    # Also check raw 11-digit string (allowing spaces/dashes) inside <footer>
    m_footer = re.search(r"(?is)<footer\b.*?</footer>", html)
    footer_text = re.sub(r"(?s)<[^>]+>", " ", m_footer.group(0)) if m_footer else html[-8000:]
    if expected_piva:
        compact_footer = re.sub(r"(?<=\d)[\s.\-](?=\d)", "", footer_text)
        if re.search(rf"(?<!\d){re.escape(expected_piva)}(?!\d)", compact_footer):
            return "PIVA_VERIFIED"

    # Guard against Italian homonyms: if site explicitly publishes a DIFFERENT P.IVA, reject!
    if expected_piva and pivas and expected_piva not in pivas:
        return "PIVA_MISMATCH"

    # 2. Fallback: title/h1 distinctive token match (strict Italian + non-generic gate)
    distinctive = [t for t in extract_clean_tokens(company_name) if t not in GENERIC_STOPWORDS and len(t) >= 4]
    if not distinctive:
        return "NO_MATCH"
    if len(distinctive) == 1 and len(distinctive[0]) < 6 and dom and not dom.endswith(".it"):
        return "NO_MATCH"
    if not has_italian_site_signal(html, dom, province):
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
    budget: SerperBudget | None = None,
) -> list[str]:
    """Optional Tier 2 search API hook (capped by SerperBudget)."""
    serper_key = os.getenv("SERPER_API_KEY", "").strip()
    if serper_key:
        if budget is not None and not await budget.acquire():
            return []
        q_name = clean_search_name(company_name)
        try:
            r = await client.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": serper_key, "Content-Type": "application/json"},
                json={"q": f'"{q_name}" {province} Italia', "gl": "it", "hl": "it", "num": 5},
                timeout=8.0,
            )
            if r.status_code == 200:
                urls = [item.get("link", "") for item in r.json().get("organic", [])]
                return [u for u in urls if u and not is_parked_or_blocked_domain(clean_domain(u))][:3]
        except Exception:
            pass

    brave_key = os.getenv("BRAVE_API_KEY", "").strip()
    if brave_key:
        if budget is not None and not await budget.acquire():
            return []
        q_name = clean_search_name(company_name)
        try:
            r = await client.get(
                "https://api.search.brave.com/res/v1/web/search",
                headers={"X-Subscription-Token": brave_key, "Accept": "application/json"},
                params={"q": f'"{q_name}" {province} Italia', "count": 5},
                timeout=8.0,
            )
            if r.status_code == 200:
                urls = [item.get("url", "") for item in r.json().get("web", {}).get("results", [])]
                return [u for u in urls if u and not is_parked_or_blocked_domain(clean_domain(u))][:3]
        except Exception:
            pass
    return []


async def probe_candidate_url(
    client: httpx.AsyncClient,
    url: str,
    expected_piva: str,
    company_name: str,
    province: str = "",
) -> tuple[str, str]:
    orig_dom = clean_domain(url)
    try:
        r = await client.get(url)
        if r.status_code >= 400:
            return "NO_MATCH", ""
        html = r.text[:600_000]
        final_url = str(r.url)
        final_dom = clean_domain(final_url)
        if is_parked_or_blocked_domain(final_dom):
            return "NO_MATCH", ""

        verdict = verify_html_against_company(html, expected_piva, company_name, final_url=final_url, province=province)
        if verdict == "PIVA_VERIFIED":
            return verdict, final_url
        if verdict == "PIVA_MISMATCH":
            return verdict, ""

        # Check up to 2 prioritized legal/contact subpages for P.IVA
        for sub in pick_piva_subpages(html, final_url, final_dom, limit=2):
            try:
                rs = await client.get(sub)
                if rs.status_code == 200:
                    sub_verdict = verify_html_against_company(
                        rs.text[:400_000], expected_piva, company_name, final_url=final_url, province=province
                    )
                    if sub_verdict == "PIVA_VERIFIED":
                        return "PIVA_VERIFIED", final_url
                    if sub_verdict == "PIVA_MISMATCH":
                        return "PIVA_MISMATCH", ""
            except Exception:
                pass

        # Reject cross-host redirects on weak CANDIDATE_NAME_MATCH (e.g. botta.com -> atom.com)
        if verdict == "CANDIDATE_NAME_MATCH":
            if orig_dom and final_dom and _sld(orig_dom) != _sld(final_dom):
                return "NO_MATCH", ""
            return verdict, final_url
    except Exception:
        pass
    return "NO_MATCH", ""


async def resolve_one(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    rec: dict[str, str],
    budget: SerperBudget | None = None,
    skip_tier2: bool = False,
) -> dict[str, str]:
    piva = rec["piva"]
    name = rec["company_name"]
    prov = rec.get("province_name", "")

    async with sem:
        cands = generate_domain_candidates(name)
        dns_flags = await asyncio.gather(*(dns_exists(c) for c in cands))
        live_cands = [c for c, ok in zip(cands, dns_flags) if ok]

        name_match_fallback = ""
        for dom in live_cands:
            for prefix in ("https://www.", "https://"):
                verdict, final_url = await probe_candidate_url(client, prefix + dom, piva, name, province=prov)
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

        if not skip_tier2:
            tier2_urls = await search_tier2_candidates(client, name, prov, budget=budget)
            for u in tier2_urls:
                verdict, final_url = await probe_candidate_url(client, u, piva, name, province=prov)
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
    max_serper_calls: int = 30,
    skip_tier2: bool = False,
) -> tuple[list[dict[str, str]], dict[str, object]]:
    t0 = time.perf_counter()
    sem = asyncio.Semaphore(concurrency)
    budget = SerperBudget(max_serper_calls)
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(
        headers={"User-Agent": UA},
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
        limits=limits,
    ) as client:
        results = await asyncio.gather(
            *(resolve_one(client, sem, rec, budget=budget, skip_tier2=skip_tier2) for rec in targets)
        )

    elapsed = round(time.perf_counter() - t0, 2)
    counts = Counter(r["website_resolution_status"] for r in results)
    conf_counts = Counter(r["website_match_confidence"] for r in results)
    n = len(targets)
    summary = {
        "tested": n,
        "concurrency": concurrency,
        "elapsed_seconds": elapsed,
        "companies_per_second": round(n / elapsed, 2) if elapsed > 0 else 0.0,
        "piva_verified": counts.get("PIVA_VERIFIED", 0),
        "piva_verified_pct": round(100.0 * counts.get("PIVA_VERIFIED", 0) / n, 1) if n else 0.0,
        "tier1_piva_verified": conf_counts.get("TIER1_SLUG_PIVA", 0),
        "tier2_piva_verified": conf_counts.get("TIER2_SEARCH_PIVA", 0),
        "candidate_name_match": counts.get("CANDIDATE_NAME_MATCH", 0),
        "unresolved_slug": counts.get("UNRESOLVED_SLUG", 0),
        "total_resolved_or_candidate": counts.get("PIVA_VERIFIED", 0) + counts.get("CANDIDATE_NAME_MATCH", 0),
        "tier2_api_enabled": (not skip_tier2) and bool(os.getenv("SERPER_API_KEY") or os.getenv("BRAVE_API_KEY")),
        "serper_calls_used": budget.used,
        "max_serper_calls": budget.max_calls,
    }
    return results, summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Resumable Italian B2B Website Resolver (Codex-ready CLI).")
    parser.add_argument("--db", required=True, help="SQLite DB path")
    parser.add_argument("--env-file", default="", help="Optional explicit .env file path")
    parser.add_argument("--limit", type=int, default=50, help="Batch size (default 50)")
    parser.add_argument("--region", default="", help="Optional region filter (e.g. Lombardia)")
    parser.add_argument("--cluster", default="", help="Optional sector_cluster filter")
    parser.add_argument("--statuses", default="PENDING", help="Comma-separated website_resolution_status values to process")
    parser.add_argument("--concurrency", type=int, default=20, help="Async concurrency")
    parser.add_argument("--max-serper-calls", type=int, default=30, help="Max Tier 2 search API calls per batch")
    parser.add_argument("--skip-tier2", action="store_true", help="Disable Tier 2 search API even if key is set")
    parser.add_argument("--output-report", required=True, help="Aggregate JSON report path")
    args = parser.parse_args()

    load_local_env(env_file=args.env_file or None, override=bool(args.env_file))

    statuses = [s.strip() for s in args.statuses.split(",") if s.strip()]
    if not statuses:
        statuses = ["PENDING"]

    conn = init_db(Path(args.db))
    placeholders = ", ".join("?" for _ in statuses)
    where = [f"website_resolution_status IN ({placeholders})"]
    params: list[object] = list(statuses)
    if statuses == ["PENDING"]:
        where.append("(website_url IS NULL OR website_url = '')")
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

    results, summary = asyncio.run(
        run_batch(
            targets,
            concurrency=args.concurrency,
            max_serper_calls=args.max_serper_calls,
            skip_tier2=args.skip_tier2,
        )
    )
    update_website_resolution(conn, results)
    conn.close()

    summary["region_filter"] = args.region or "ALL"
    summary["cluster_filter"] = args.cluster or "ALL"
    summary["statuses_filter"] = statuses

    out = Path(args.output_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
