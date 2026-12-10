"""Async Italian B2B Site Crawler (sellbird v2).

Refactored from synchronous v1 into `asyncio` + `httpx` for 5,000-domain scale:
- Email de-obfuscation (Cloudflare XOR, JSON-LD, WP data-attrs, mailto, [at]/[dot])
- Hard Italian PEC / GPDP / placeholder filtering
- Italian phone extraction (Mobile vs Landline, filtering out 11-digit P.IVA)
- Art. 2250 c.c. footer P.IVA extraction
- Governance/certification PDF discovery (SOA, ISO 9001, Modello 231, Codice Etico)
- SEO / AI Search signal detection (JSON-LD, robots.txt AI bots, Google/Meta Ads, agency)
"""

from __future__ import annotations

import argparse
import asyncio
import html as html_lib
import json
import re
import time
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import httpx

from go_organic_gtm.config import (
    BAD_EMAIL_DOMAINS,
    BLOCKED_EMAIL_LOCALS,
    PEC_MARKERS,
)
from go_organic_gtm.db import init_db, update_companies_from_crawl, upsert_site_signals
from go_organic_gtm.enrich.signal_scorer import score_account_signals
from go_organic_gtm.env import load_local_env

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

BAD_EXT = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js",
    ".woff", ".woff2", ".ttf", ".ico", ".pdf", ".mp4", ".xml",
)

TIER_1_COMMERCIAL = (
    "commerciale", "vendite", "preventivi", "direzione", "marketing",
    "ufficiocommerciale", "ufficio.commerciale", "sales", "export",
    "clienti", "orders", "ordini",
)

TIER_2_GENERAL = (
    "info", "contatti", "contact", "segreteria", "ufficio", "office",
    "sedi", "service", "assistenza", "support", "help", "hello", "mail",
)

AI_CRAWLERS = ("gptbot", "claudebot", "perplexitybot", "google-extended", "oai-searchbot")

BENIGN_AGENCY_HOSTS = (
    "google.", "facebook.", "instagram.", "linkedin.", "youtube.", "twitter.",
    "x.com", "iubenda.", "cookiebot.", "wordpress.", "shopify.", "wix.",
    "aruba.", "register.", "whatsapp.", "wa.me", "t.me", "maps.",
)

EMAIL_RE = re.compile(
    r"(?<![a-z0-9._%+\-])[a-z0-9][a-z0-9._%+\-]{0,63}@"
    r"[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?){0,6}\.[a-z]{2,24}"
    r"(?![a-z0-9\-])",
    re.I,
)

AT_DOT_RE = re.compile(
    r"\b([a-z0-9][a-z0-9._%+\-]{0,40})\s*"
    r"(?:\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\})\s*"
    r"([a-z0-9\-]+(?:\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}|\.)\s*[a-z0-9\-]+)+)\b",
    re.I,
)

KNOWN_TLDS = frozenset({"it", "com", "eu", "net", "org", "info", "biz", "srl", "ai", "io", "co", "de", "fr"})

PHONE_RE = re.compile(
    r"(?:(?:\+|00)39[\s.\-]?)?(?:0\d{1,3}[\s.\-]?\d{5,8}|3\d{2}[\s.\-]?\d{6,7})\b"
)

PIVA_CTX_RE = re.compile(
    r"(?:p\.?\s*iva|partita\s*iva|c\.?\s*f\.?|codice\s*fiscale|vat|p\.?\s*i\.?)[\s:.\-/]{1,12}(?:IT\s*)?((?:\d[\s.\-]?){11})(?!\d)",
    re.I,
)

GOV_PDF_RE = re.compile(
    r"(?:soa|iso[\s_\-]?9001|231|codice[\s_\-]?etico|parita|bilancio|certificaz|politica[\s_\-]?qualita|sa8000)",
    re.I,
)

CREDIT_PHRASE_RE = re.compile(
    r"(?:realizzato\s+da|web\s+agency|credits|powered\s+by|sito\s+web\s+by|developed\s+by|made\s+by)",
    re.I,
)

SUBPAGE_HINTS = ("contatt", "contact", "chi-siamo", "about", "azienda", "certificaz", "privacy")


def clean_domain(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    host = (urlparse(raw).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def decode_cf_email(hex_str: str) -> str:
    try:
        key = int(hex_str[:2], 16)
        return "".join(
            chr(int(hex_str[i:i + 2], 16) ^ key)
            for i in range(2, len(hex_str) - 1, 2)
        )
    except Exception:
        return ""


def is_blocked_or_pec(email: str) -> bool:
    em = (email or "").strip().lower()
    if "@" not in em or len(em) > 100:
        return True
    if any(marker in em for marker in PEC_MARKERS):
        return True
    local, dom = em.rsplit("@", 1)
    if not local or not dom:
        return True
    if local in BLOCKED_EMAIL_LOCALS or local.startswith(("noreply", "no-reply")):
        return True
    if dom in BAD_EMAIL_DOMAINS or any(dom.endswith("." + b) for b in BAD_EMAIL_DOMAINS):
        return True
    if any(em.endswith(ext) or dom.endswith(ext) for ext in BAD_EXT):
        return True
    if ".." in em or "/" in em or "\\" in em or em.startswith(".") or "@" in local:
        return True
    if re.search(r"@\d+x\.", em) or re.fullmatch(r"[0-9a-f]{16,}", local):
        return True
    return False


def clean_email_candidate(raw: str) -> str:
    addr = unquote(html_lib.unescape(raw or "")).strip()
    addr = re.sub(r"^mailto:", "", addr, flags=re.I).split("?")[0].strip()
    addr = addr.strip(".,;:<>()[]{}'\" \t\r\n").lower()
    if not EMAIL_RE.fullmatch(addr) or is_blocked_or_pec(addr):
        return ""
    return addr


def _walk_jsonld_emails(obj: object, out: list[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() == "email" and isinstance(v, str):
                out.append(v)
            else:
                _walk_jsonld_emails(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _walk_jsonld_emails(item, out)


def extract_all_emails(raw_html: str) -> list[str]:
    if not raw_html:
        return []
    raw_html = raw_html[:1_500_000]
    found: list[str] = []
    seen: set[str] = set()

    def add(raw_val: str) -> None:
        addr = clean_email_candidate(raw_val)
        if addr and addr not in seen:
            seen.add(addr)
            found.append(addr)

    # 1. Cloudflare XOR
    for hx in re.findall(r'data-cfemail\s*=\s*["\']([0-9a-fA-F]{4,})["\']', raw_html, flags=re.I):
        add(decode_cf_email(hx))
    for hx in re.findall(r'/cdn-cgi/l/email-protection#([0-9a-fA-F]{4,})', raw_html, flags=re.I):
        add(decode_cf_email(hx))

    # 2. JSON-LD
    for raw_ld in re.findall(r'(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>', raw_html):
        ld_emails: list[str] = []
        try:
            _walk_jsonld_emails(json.loads(raw_ld.strip()), ld_emails)
        except Exception:
            for m in re.finditer(r'"email"\s*:\s*"([^"]+)"', raw_ld, flags=re.I):
                ld_emails.append(m.group(1))
        for val in ld_emails:
            add(val)

    # 3. WP / data-attribute pairs
    for tag in re.finditer(r'(?is)<[a-z][^>]*\bdata-[a-z\-]+\s*=[^>]*>', raw_html):
        raw_tag = tag.group(0)
        if not re.search(r'(?i)\bdata-(?:user|front|mailbox)\s*=', raw_tag):
            continue
        attrs = {
            k.lower(): v
            for k, v in re.findall(r'(?i)\b(data-[a-z\-]+)\s*=\s*["\']([^"\']*)["\']', raw_tag)
        }
        local = next((attrs[k] for k in ("data-user", "data-front", "data-mailbox") if attrs.get(k)), "")
        dom = next((attrs[k] for k in ("data-domain", "data-back") if attrs.get(k)), "")
        if local and dom:
            add(f"{local}@{dom}")

    # 4. mailto & visible text
    text = html_lib.unescape(unquote(raw_html))
    for m in re.findall(r'mailto:([^"\'\s<>?#]+)', text, flags=re.I):
        add(m)
    stripped = re.sub(r'(?is)<(script|style|noscript)\b[^>]*>.*?</\1>', ' ', text)
    for m in EMAIL_RE.finditer(stripped):
        add(m.group(0))

    # 5. Bracketed [at] / [dot]
    plain = re.sub(r'(?s)<[^>]+>', ' ', stripped)
    for m in AT_DOT_RE.finditer(plain):
        dom = re.sub(r'\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\})\s*', '.', m.group(2), flags=re.I)
        dom = dom.replace(" ", "").lower()
        if dom.rpartition(".")[2] in KNOWN_TLDS:
            add(f"{m.group(1)}@{dom}")

    return found


def classify_email_local(email: str) -> str:
    local = email.split("@", 1)[0].lower() if "@" in email else ""
    if any(local == t or local.startswith(t) for t in TIER_1_COMMERCIAL):
        return "TIER_1_COMMERCIAL"
    if any(local == t or local.startswith(t) for t in TIER_2_GENERAL):
        return "TIER_2_GENERAL"
    return "TIER_3_OTHER"


def pick_best_email(emails: list[str], site_domain: str) -> str:
    if not emails:
        return ""
    site_dom = (site_domain or "").lower().lstrip("www.")

    def _rank(email: str) -> tuple[int, int]:
        dom = email.rsplit("@", 1)[1].lower() if "@" in email else ""
        same_dom = 0 if (site_dom and (dom == site_dom or dom.endswith("." + site_dom))) else 1
        tier = classify_email_local(email)
        tier_rank = 0 if tier == "TIER_1_COMMERCIAL" else (1 if tier == "TIER_2_GENERAL" else 2)
        return (same_dom, tier_rank)

    return min(emails, key=_rank)


def classify_phone_type(phones: list[str]) -> str:
    if not phones:
        return ""
    has_mobile = False
    has_landline = False
    for p in phones:
        digits = re.sub(r"\D", "", p)
        if digits.startswith("0039"):
            digits = digits[4:]
        elif digits.startswith("39") and len(digits) >= 11:
            digits = digits[2:]
        if digits.startswith("3"):
            has_mobile = True
        elif digits.startswith("0"):
            has_landline = True
    if has_mobile and has_landline:
        return "Mobile+Landline"
    if has_mobile:
        return "Mobile"
    if has_landline:
        return "Landline"
    return ""


def extract_pivas_from_html(raw_html: str) -> list[str]:
    if not raw_html:
        return []
    plain = re.sub(r'(?s)<[^>]+>', ' ', raw_html)
    seen: list[str] = []
    for m in PIVA_CTX_RE.finditer(plain):
        val = re.sub(r"\D", "", m.group(1))
        if len(val) == 11 and val not in seen:
            seen.append(val)
    return seen


def extract_italian_phones(raw_html: str, exclude_pivas: set[str] | None = None) -> list[str]:
    if not raw_html:
        return []
    pivas = exclude_pivas or set()
    stripped = re.sub(r'(?is)<(script|style|noscript)\b[^>]*>.*?</\1>', ' ', raw_html)
    plain = re.sub(r'(?s)<[^>]+>', ' ', stripped)
    found: list[str] = []
    seen_digits: set[str] = set()

    for m in PHONE_RE.finditer(plain):
        raw = re.sub(r"\s+", " ", m.group(0)).strip()
        digits = re.sub(r"\D", "", raw)
        if digits in pivas or len(digits) < 8 or len(digits) > 14:
            continue
        if len(digits) == 11 and digits.startswith("0") and not raw.startswith(("+39", "0039", "06", "02")):
            continue
        if digits not in seen_digits:
            seen_digits.add(digits)
            found.append(raw)
        if len(found) >= 5:
            break
    return found


def extract_governance_pdfs(raw_html: str, base_url: str) -> list[str]:
    if not raw_html:
        return []
    pdfs: list[str] = []
    seen: set[str] = set()
    for href, anchor in re.findall(r'(?is)<a\b[^>]*href=["\']([^"\']+\.pdf[^"\']*)["\'][^>]*>(.*?)</a>', raw_html):
        if GOV_PDF_RE.search(href) or GOV_PDF_RE.search(anchor):
            full = urljoin(base_url, href.strip())
            if full not in seen:
                seen.add(full)
                pdfs.append(full)
    return pdfs[:10]


def extract_linkedin_urls(raw_html: str) -> list[str]:
    if not raw_html:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for m in re.findall(r'https?://(?:[a-z]{2,3}\.)?linkedin\.com/(?:company|in)/[a-zA-Z0-9\-_%]+/?', raw_html, flags=re.I):
        norm = m.rstrip("/")
        if norm.lower() not in seen:
            seen.add(norm.lower())
            urls.append(norm)
    return urls[:5]


def extract_site_signals(home_html: str, robots_txt: str, site_domain: str) -> dict[str, object]:
    has_schema = bool(
        home_html
        and re.search(r"application/ld\+json", home_html, re.I)
        and re.search(r'"@type"', home_html)
    )
    running_google_ads = bool(
        home_html
        and re.search(r"googleadservices\.com|gtag/js\?id=AW-|google_conversion", home_html, re.I)
    )
    running_meta_ads = bool(
        home_html and re.search(r"fbevents\.js|fbq\s*\(", home_html, re.I)
    )

    blocks_ai = False
    if robots_txt:
        current_agents: list[str] = []
        saw_rule = False
        for raw_line in robots_txt.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                current_agents, saw_rule = [], False
                continue
            low = line.lower()
            if low.startswith("user-agent:"):
                ag = low.split(":", 1)[1].strip()
                current_agents = [ag] if saw_rule else current_agents + [ag]
                saw_rule = False
            elif low.startswith("disallow:"):
                saw_rule = True
                if low.split(":", 1)[1].strip() == "/" and any(
                    bot in ag for ag in current_agents for bot in AI_CRAWLERS
                ):
                    blocks_ai = True
                    break
            elif ":" in low:
                saw_rule = True

    incumbent_agency = ""
    if home_html:
        cleaned = re.sub(r'(?is)<(script|style)\b[^>]*>.*?</\1>', ' ', home_html)
        m_footer = re.search(r'(?is)<footer\b.*?</footer>', cleaned)
        region = m_footer.group(0) if m_footer else cleaned[-10000:]
        for link in re.finditer(r'(?is)<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', region):
            href = link.group(1).strip()
            if not href.startswith("http"):
                continue
            host = clean_domain(href)
            if not host or host == site_domain or any(b in href.lower() or b in host for b in BENIGN_AGENCY_HOSTS):
                continue
            anchor = re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", link.group(2))).strip()
            if not anchor or len(anchor) > 80:
                continue
            ctx = re.sub(r"(?s)<[^>]+>", " ", region[max(0, link.start() - 120):link.start()])
            if CREDIT_PHRASE_RE.search(f"{ctx} {anchor}"):
                incumbent_agency = anchor[:80]
                break

    return {
        "has_schema_jsonld": has_schema,
        "blocks_ai_crawlers": blocks_ai,
        "running_google_ads": running_google_ads,
        "running_meta_ads": running_meta_ads,
        "incumbent_agency": incumbent_agency,
    }


def pick_subpages(home_html: str, base_url: str, domain: str, limit: int = 2) -> list[str]:
    candidates: list[str] = []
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
        if any(h in low for h in SUBPAGE_HINTS) and full.rstrip("/") not in seen:
            seen.add(full.rstrip("/"))
            candidates.append(full)
        if len(candidates) >= limit:
            break
    return candidates


async def crawl_one(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    target: dict[str, str],
) -> dict[str, object]:
    url = target["website_url"].strip()
    if "://" not in url:
        url = "https://" + url
    domain = clean_domain(url)
    expected_piva = target.get("piva", "").strip()

    async with sem:
        try:
            resp = await client.get(url)
            status = resp.status_code
            if status >= 400:
                return {"piva": expected_piva, "domain": domain, "reachable": False, "http_status": status}
            home_html = resp.text[:1_000_000]
            final_url = str(resp.url)
        except Exception:
            return {"piva": expected_piva, "domain": domain, "reachable": False, "http_status": None}

        robots_txt = ""
        try:
            r_rob = await client.get(urljoin(final_url, "/robots.txt"))
            if r_rob.status_code == 200:
                robots_txt = r_rob.text[:50_000]
        except Exception:
            pass

        pages_html = [home_html]
        for sub_url in pick_subpages(home_html, final_url, domain, limit=2):
            try:
                r_sub = await client.get(sub_url)
                if r_sub.status_code == 200:
                    pages_html.append(r_sub.text[:500_000])
            except Exception:
                pass

    combined_html = "\n".join(pages_html)
    emails = extract_all_emails(combined_html)
    pivas = extract_pivas_from_html(combined_html)
    phones = extract_italian_phones(combined_html, exclude_pivas=set(pivas))
    pdfs = extract_governance_pdfs(combined_html, final_url)
    linkedin = extract_linkedin_urls(combined_html)
    signals = extract_site_signals(home_html, robots_txt, domain)

    has_tier1 = any(classify_email_local(e) == "TIER_1_COMMERCIAL" for e in emails)
    sig_score = score_account_signals(
        has_schema_jsonld=bool(signals["has_schema_jsonld"]),
        blocks_ai_crawlers=bool(signals["blocks_ai_crawlers"]),
        running_google_ads=bool(signals["running_google_ads"]),
        running_meta_ads=bool(signals["running_meta_ads"]),
        incumbent_agency=str(signals["incumbent_agency"]),
        has_tier1_commercial_email=has_tier1,
        has_governance_pdf=bool(pdfs),
        high_revenue_or_soa_tier=bool(target.get("high_tier", False)),
    )

    return {
        "piva": expected_piva,
        "domain": domain,
        "reachable": True,
        "http_status": status,
        "piva_footer_match": bool(expected_piva and expected_piva in pivas) or bool(pivas),
        "emails_count": len(emails),
        "has_tier1_email": has_tier1,
        "phones_count": len(phones),
        "pdfs_count": len(pdfs),
        "linkedin_count": len(linkedin),
        "emails": emails,
        "phones": phones,
        "pdfs": pdfs,
        "linkedin": linkedin,
        "best_email": pick_best_email(emails, domain),
        "best_phone": phones[0] if phones else "",
        "phone_type": classify_phone_type(phones),
        "signal_score": sig_score,
        **signals,
    }


async def crawl_domains(
    targets: list[dict[str, str]],
    concurrency: int = 15,
    timeout: float = 10.0,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    t0 = time.perf_counter()
    sem = asyncio.Semaphore(concurrency)
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(
        headers={"User-Agent": UA},
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
        limits=limits,
    ) as client:
        results = await asyncio.gather(*(crawl_one(client, sem, t) for t in targets))

    elapsed = round(time.perf_counter() - t0, 2)
    reachable = [r for r in results if r["reachable"]]
    n = len(targets)
    dps = round(n / elapsed, 2) if elapsed > 0 else 0.0

    summary = {
        "domains_tested": n,
        "concurrency": concurrency,
        "elapsed_seconds": elapsed,
        "domains_per_second": dps,
        "projected_5000_domains_minutes": round((5000 / dps) / 60, 1) if dps > 0 else None,
        "reachable_count": len(reachable),
        "reachable_pct": round(100.0 * len(reachable) / n, 1) if n else 0.0,
        "with_non_pec_email": sum(1 for r in reachable if r["emails_count"] > 0),
        "with_tier1_commercial_email": sum(1 for r in reachable if r["has_tier1_email"]),
        "with_phone": sum(1 for r in reachable if r["phones_count"] > 0),
        "with_piva_in_html": sum(1 for r in reachable if r["piva_footer_match"]),
        "with_governance_pdf": sum(1 for r in reachable if r["pdfs_count"] > 0),
        "with_linkedin": sum(1 for r in reachable if r["linkedin_count"] > 0),
        "missing_schema_jsonld": sum(1 for r in reachable if not r["has_schema_jsonld"]),
        "blocks_ai_crawlers": sum(1 for r in reachable if r["blocks_ai_crawlers"]),
        "running_google_ads": sum(1 for r in reachable if r["running_google_ads"]),
        "running_meta_ads": sum(1 for r in reachable if r["running_meta_ads"]),
        "incumbent_agency_detected": sum(1 for r in reachable if r["incumbent_agency"]),
        "avg_signal_score": round(
            sum(int(r["signal_score"]) for r in reachable) / len(reachable), 1
        ) if reachable else 0.0,
        "http_status_counts": dict(Counter(str(r["http_status"]) for r in results).most_common(8)),
    }
    return results, summary


def persist_crawl_results(conn, results: list[dict[str, object]]) -> dict[str, int]:
    signal_rows: list[dict[str, object]] = []
    company_updates: list[dict[str, str]] = []
    for r in results:
        dom = str(r.get("domain", "") or "").strip()
        if not dom:
            continue
        signal_rows.append(
            {
                "domain": dom,
                "piva": str(r.get("piva", "") or ""),
                "reachable": bool(r.get("reachable", False)),
                "http_status": r.get("http_status"),
                "piva_footer_match": bool(r.get("piva_footer_match", False)),
                "has_schema_jsonld": bool(r.get("has_schema_jsonld", False)),
                "blocks_ai_crawlers": bool(r.get("blocks_ai_crawlers", False)),
                "running_google_ads": bool(r.get("running_google_ads", False)),
                "running_meta_ads": bool(r.get("running_meta_ads", False)),
                "incumbent_agency": str(r.get("incumbent_agency", "") or ""),
                "governance_pdf_urls": json.dumps(r.get("pdfs", []) or [], ensure_ascii=False),
                "linkedin_urls": json.dumps(r.get("linkedin", []) or [], ensure_ascii=False),
                "emails_found": json.dumps(r.get("emails", []) or [], ensure_ascii=False),
                "phones_found": json.dumps(r.get("phones", []) or [], ensure_ascii=False),
                "signal_score": int(r.get("signal_score", 0) or 0),
            }
        )
        if r.get("reachable") and r.get("piva") and (r.get("best_email") or r.get("best_phone")):
            company_updates.append(
                {
                    "piva": str(r["piva"]),
                    "company_email": str(r.get("best_email", "") or ""),
                    "company_phone": str(r.get("best_phone", "") or ""),
                    "phone_type": str(r.get("phone_type", "") or ""),
                }
            )
    saved_signals = upsert_site_signals(conn, signal_rows)
    updated_companies = update_companies_from_crawl(conn, company_updates)
    return {"site_signals_upserted": saved_signals, "companies_enriched": updated_companies}


def main() -> None:
    parser = argparse.ArgumentParser(description="Async Italian B2B site crawler (DB resumable or benchmark JSON).")
    parser.add_argument("--db", default="", help="SQLite DB path (resumable production mode)")
    parser.add_argument("--env-file", default="", help="Optional explicit .env file path")
    parser.add_argument("--input-master-json", default="", help="Legacy read-only Master_Verified JSON benchmark")
    parser.add_argument("--limit", type=int, default=100, help="Number of domains to crawl")
    parser.add_argument("--concurrency", type=int, default=15, help="Async concurrency")
    parser.add_argument("--recrawl", action="store_true", help="Re-crawl domains already in site_signals")
    parser.add_argument("--only-verified", action="store_true", help="Skip CANDIDATE_NAME_MATCH rows in DB mode")
    parser.add_argument("--output-report", required=True, help="Aggregate JSON report path")
    args = parser.parse_args()

    load_local_env(env_file=args.env_file or None, override=bool(args.env_file))

    if not args.db and not args.input_master_json:
        raise SystemExit("Specify either --db or --input-master-json.")

    if args.db:
        conn = init_db(Path(args.db))
        where = ["website_url IS NOT NULL", "website_url <> ''", "domain IS NOT NULL", "domain <> ''"]
        if not args.recrawl:
            where.append("domain NOT IN (SELECT domain FROM site_signals)")
        if args.only_verified:
            where.append("website_resolution_status IN ('PIVA_VERIFIED', 'LEGACY_VERIFIED', 'PMI_OPEN_DATA')")
        sql = f"""
        SELECT piva, website_url, estimated_min_eur
        FROM companies
        WHERE {' AND '.join(where)}
        ORDER BY estimated_min_eur DESC, piva ASC
        LIMIT ?
        """
        rows = conn.execute(sql, (args.limit,)).fetchall()
        targets = [
            {"piva": r[0], "website_url": r[1], "high_tier": int(r[2] or 0) >= 1_500_000}
            for r in rows
        ]
        results, summary = asyncio.run(crawl_domains(targets, concurrency=args.concurrency))
        db_stats = persist_crawl_results(conn, results)
        conn.close()
        summary.update(db_stats)
    else:
        rows = json.loads(Path(args.input_master_json).read_text(encoding="utf-8-sig"))
        h = rows[0]
        idx = {k: i for i, k in enumerate(h)}
        targets = []
        for r in rows[1:]:
            w = r[idx["Website_Corporate"]].strip() if idx["Website_Corporate"] < len(r) else ""
            tier = r[idx["Tier_Category"]].strip() if idx["Tier_Category"] < len(r) else ""
            if w.lower().startswith(("http://", "https://")):
                targets.append({"website_url": w, "high_tier": tier == "Tier_A_Sniper"})
            if len(targets) >= args.limit:
                break
        _, summary = asyncio.run(crawl_domains(targets, concurrency=args.concurrency))

    out = Path(args.output_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
