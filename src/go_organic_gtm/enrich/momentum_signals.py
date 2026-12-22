"""Fresh Momentum & Claygent 7-Field Sales Intelligence Engine (Batch E5).

Zero third-party LLM API spend & zero Monid spend:
- Tier 1 ($0 async HTTP): inspects corporate homepage + up to 2 discovered careers
  pages (or fallback `/lavora-con-noi`) + 1 discovered news page for positioning
  evidence and live hiring / expansion / tender signals.
- Tier 2 (optional Serper, `tbs=qdr:y`): runs only for accounts without Tier 1
  momentum, enforcing strict company verification and 12-month freshness gates.
- Synthesizes & validates all 7 `ClaySignalRecord` fields with anti-jargon and
  PEC-redaction guardrails, storing mandatory `published_at` + `observed_at`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
from collections import Counter
from datetime import date, timedelta
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from go_organic_gtm.db import init_db, upsert_account_sales_intelligence, utc_now_iso
from go_organic_gtm.enrich.signal_scorer import (
    BANNED_WHY_NOW_TOKENS,
    ClaySignalRecord,
    VERIFIED_STATUSES,
)
from go_organic_gtm.enrich.website_resolver import (
    GENERIC_STOPWORDS,
    SerperBudget,
    _sld,
    clean_search_name,
    extract_clean_tokens,
    fold_ascii,
)
from go_organic_gtm.env import load_local_env

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

PEC_EMAIL_RE = re.compile(
    r"\b[\w.\-+]+@(?:[\w\-]+\.)*(?:pec|legalmail|postecert|arubapec|gigapec|lamiapec|prontopec)\.[a-z]{2,}\b|\b[\w.\-+]+@gpdp\.it\b",
    re.I,
)

MONTH_MAP: dict[str, int] = {
    "jan": 1, "january": 1, "gen": 1, "gennaio": 1,
    "feb": 2, "february": 2, "febbraio": 2,
    "mar": 3, "march": 3, "marzo": 3,
    "apr": 4, "april": 4, "aprile": 4,
    "may": 5, "mag": 5, "maggio": 5,
    "jun": 6, "june": 6, "giu": 6, "giugno": 6,
    "jul": 7, "july": 7, "lug": 7, "luglio": 7,
    "aug": 8, "august": 8, "ago": 8, "agosto": 8,
    "sep": 9, "sept": 9, "september": 9, "set": 9, "settembre": 9,
    "oct": 10, "october": 10, "ott": 10, "ottobre": 10,
    "nov": 11, "november": 11, "novembre": 11,
    "dec": 12, "december": 12, "dic": 12, "dicembre": 12,
}

ISO_DATE_RE = re.compile(r"(?<!\d)(20\d{2})-(\d{2})-(\d{2})(?!\d)")
EU_DATE_RE = re.compile(r"\b(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\b")
DMY_NAME_RE = re.compile(r"\b(\d{1,2})\s+([a-z]{3,9})\.?\s+(20\d{2})\b", re.I)
MDY_NAME_RE = re.compile(r"\b([a-z]{3,9})\.?\s+(\d{1,2}),?\s+(20\d{2})\b", re.I)
REL_EN_RE = re.compile(r"\b(\d+)\s+(day|days|week|weeks|month|months|year|years|hour|hours)\s+ago\b", re.I)
REL_IT_RE = re.compile(r"\b(\d+)\s+(giorno|giorni|settimana|settimane|mese|mesi|anno|anni|ora|ore)\s+fa\b", re.I)
JSONLD_DATE_RE = re.compile(r'"date(?:Published|Modified)"\s*:\s*"([^"]{8,40})"', re.I)

CAREERS_HREF_RE = re.compile(
    r"(?:lavora[\-_]?con[\-_]?noi|lavora|career|careers|carriere|job|jobs|posizioni[\-_]?aperte|posizioni|join[\-_]?us|work[\-_]?with[\-_]?us)",
    re.I,
)
NEWS_HREF_RE = re.compile(
    r"(?:^|/)(?:news|notizie|press|stampa|blog|novita|eventi|comunicati|media|journal)(?:/|$|\?)",
    re.I,
)
SKIP_EXT_RE = re.compile(r"\.(?:pdf|jpg|jpeg|png|gif|webp|svg|css|js|zip|rar|doc|docx|xls|xlsx|mp4|mp3)$", re.I)

NOISE_DOMAINS = (
    "ufficiocamerale.",
    "reportaziende.",
    "fatturatoitalia.",
    "kompass.",
    "paginegialle.",
    "dnb.com",
    "zoominfo.com",
    "wikipedia.org",
    "infoimprese.",
    "registroimprese.",
    "fatturatototale.",
    "creditsafe.",
    "atoka.io",
    "crunchbase.com",
    "glassdoor.",
    "indeed.",
    "jooble.",
    "bakeca.",
    "subito.it",
    "facebook.com",
    "instagram.com",
    "youtube.com",
)

ITALIAN_CONTEXT_RE = re.compile(
    r"\b(?:italia|italy|s\.?\s*r\.?\s*l\.?|s\.?\s*p\.?\s*a\.?|milano|roma|torino|bologna|"
    r"napoli|firenze|veneto|lombardia|piemonte|lazio|emilia|toscana|puglia|campania|"
    r"sicilia|azienda|impianti|gruppo|stabilimento|sede)\b",
    re.I,
)

COOKIE_PRIVACY_CLAUSE_RE = re.compile(
    r"(?:cookie\s+(?:di\s+)?marketing|finalit[aà]\s+(?:di\s+)?marketing|comunicazioni\s+(?:di\s+)?marketing|"
    r"consenso\s+(?:al\s+)?marketing|marketing\s+diretto|profilazione|gdpr|informativa\s+privacy|"
    r"privacy\s+policy|cookie\s+policy|tutti\s+i\s+diritti\s+riservati|p\.?\s*iva\s*:?\s*\d{11}|"
    r"partita\s+iva\s*:?\s*\d{11}|candidatura\s+spontanea|invia\s+il\s+tuo\s+cv\s+per\s+future|"
    r"offerte\s+di\s+lavoro\s+per\s*[\"\u201c\u201d]|il\s+nostro\s+team\s+tecnico\s+commerciale\s+ti\s+ricontatter|"
    r"richiedi\s+un['\u2019]offerta)",
    re.I,
)

HIRING_CONTEXT_RE = re.compile(
    r"\b(?:assunzion[ei]|assumiamo|cerchiamo|ricerca|ricerchiamo|posizione\s+aperta|posizioni\s+aperte|"
    r"offerta\s+di\s+lavoro|offerte\s+di\s+lavoro|we\s+are\s+hiring|hiring|job\s+opening|"
    r"open\s+position|vacancy|lavora\s+con\s+noi|selezione|seleziona|si\s+ricerca|"
    r"candidati|apply\s+now|unisciti\s+al\s+team)\b",
    re.I,
)

CAREERS_OPEN_ROLE_RE = re.compile(
    r"\b(?:posizioni\s+aperte|offerte\s+di\s+lavoro|ricerchiamo|cerchiamo|si\s+ricerca|"
    r"open\s+positions?|careers|jobs|apply(?:\s+now)?)\b",
    re.I,
)

MARKETING_GROWTH_ROLE_RE = re.compile(
    r"\b(?:marketing\s+manager|digital\s+marketing|web\s+marketing|marketing\s+specialist|"
    r"responsabile\s+marketing|addetto\s+marketing|addetta\s+marketing|marketing\s+coordinator|"
    r"marketing\s+assistant|seo\s+specialist|seo\s+manager|sem\s+specialist|performance\s+marketing|"
    r"e-?commerce\s+manager|e-?commerce\s+specialist|social\s+media\s+manager|"
    r"content\s+marketing|brand\s+manager|growth\s+manager|growth\s+marketing|"
    r"responsabile\s+comunicazione|digital\s+specialist|trade\s+marketing|marketing\s+office)\b",
    re.I,
)

SALES_ROLE_RE = re.compile(
    r"\b(?:sales\s+manager|sales\s+engineer|area\s+manager|export\s+manager|key\s+account|"
    r"account\s+manager|business\s+development|direttore\s+commerciale|responsabile\s+commerciale|"
    r"responsabile\s+vendite|impiegato\s+commerciale|impiegata\s+commerciale|addetto\s+vendite|"
    r"funzionario\s+commerciale|tecnico\s+commerciale|commerciale\s+italia|commerciale\s+estero|"
    r"sales\s+specialist|sales\s+representative|inside\s+sales|preventivista)\b",
    re.I,
)

FUNDING_MA_RE = re.compile(
    r"\b(?:acquisisce|acquisita|acquisizione|fusione|investimento\s+da|round\s+di\s+finanziamento|"
    r"finanziamento\s+da|mini-?bond|minibond|private\s+equity|ingresso\s+di|fondo\s+di\s+investimento|"
    r"acquires|acquired|acquisition|merger|raises\s+\d|funding\s+round|capital\s+increase|"
    r"aumento\s+di\s+capitale|nuovi\s+investitori)\b",
    re.I,
)

TECH_ACQUISITION_RE = re.compile(
    r"\bacquisizione\s+(?:di\s+)?(?:audio|video|dati|immagini|segnali|misure|suoni|clienti|lead|candidature)\b",
    re.I,
)

NEGATIVE_OR_METAPHOR_RE = re.compile(
    r"\b(?:fusione\s+di\s+innovazione|tar\s+(?:\w+\s+)?sospende|sospende\s+l['\u2019]aggiudicazione|"
    r"revoca\s+l['\u2019]appalto|restano\s+tutte\s+le\s+preoccupazioni|nessun\s+piano\s+presentato)\b",
    re.I,
)

CORPORATE_HISTORY_RE = re.compile(
    r"(?:\b(?:chi\s+siamo|about\s+us|after[\-\s]sales|anni\s+di\s+(?:innovazione|storia|esperienza))\b|"
    r"/(?:chi-siamo|about-us|after-sales)(?:/|$|\?))",
    re.I,
)

BLOCKED_SERPER_PATH_RE = re.compile(
    r"/(?:persone|chi-siamo|about-us|after-sales)(?:/|$|\?)",
    re.I,
)

FOREIGN_TLDS = (".de", ".fr", ".co.uk", ".uk", ".es", ".nl", ".at", ".ch")

GENERIC_AGENCY_NOISE = frozenset({
    "credits", "credit", "web credits", "site credits", "powered by",
    "realizzato da", "web agency", "agency", "cookie", "privacy", "sitemap",
})

EXPANSION_NEW_SITE_RE = re.compile(
    r"\b(?:inaugura|inaugurazione|nuova\s+sede|nuovo\s+stabilimento|nuovo\s+polo|nuovo\s+impianto|"
    r"nuova\s+filiale|nuovo\s+magazzino|apre\s+una\s+nuova\s+(?:sede|filiale|stabilimento|struttura|area\s+produttiva|unit[aà])|"
    r"apertura\s+di\s+una\s+nuova\s+(?:sede|filiale|stabilimento|struttura|area\s+produttiva|unit[aà])|"
    r"espansione\s+in|raddoppia\s+lo\s+stabilimento|ampliamento\s+(?:dello|del|della)|"
    r"opens\s+new\s+(?:facility|plant|headquarters|office)|new\s+plant|new\s+headquarters)\b",
    re.I,
)

HISTORICAL_SITE_RE = re.compile(
    r"\b(?:dal\s+(?:19|20[01])\d{2}|fondat[ao]\s+nel|nat[ao]\s+nel|storia\s+dal|"
    r"trasferit[ao]\s+nel\s+(?:19|20[01])\d{2}|dal\s+19\d{2})\b",
    re.I,
)

TENDER_WIN_RE = re.compile(
    r"\b(?:si\s+aggiudica|aggiudicata\s+la\s+gara|aggiudicazione|nuova\s+commessa|maxicommessa|"
    r"maxi\s+commessa|commessa\s+da|appalto\s+da|vince\s+la\s+gara|vince\s+l'appalto|"
    r"contratto\s+da|ordine\s+da|wins?\s+contract|awarded\s+contract)\b",
    re.I,
)

NEW_PRODUCT_RE = re.compile(
    r"\b(?:nuovo\s+catalogo|lancio\s+del\s+nuovo|presenta\s+la\s+nuova|nuova\s+linea\s+di|"
    r"nuova\s+gamma\s+di|nuovo\s+e-?commerce|nuovo\s+portale\s+b2b|launches?\s+new)\b",
    re.I,
)

SECTOR_LABELS_IT: dict[str, str] = {
    "S1_HVAC_Service": "manutenzione e impianti HVAC industriali",
    "S1_HVAC_MEP": "impianti tecnologici, meccanici ed elettrici",
    "S2_Catalog_Wholesale": "distribuzione e fornitura B2B a catalogo",
    "S3_Machinery_Spec": "macchinari e sistemi industriali specializzati",
    "S3_Machinery_OEM": "costruzione di macchinari industriali OEM",
    "S4_Metal_Electrical": "lavorazioni metalmeccaniche e quadri elettrici",
    "S5_Tech_Engineering": "ingegneria e soluzioni tecniche industriali",
}


def sanitize_text(text: str, max_len: int = 0) -> str:
    s = unescape(str(text or ""))
    s = PEC_EMAIL_RE.sub("[redacted]", s)
    s = s.replace("\u2014", "-").replace("\u2013", "-")
    s = re.sub(r"\s+", " ", s).strip()
    if max_len > 0 and len(s) > max_len:
        cut = s[: max_len - 3].rsplit(" ", 1)[0].strip()
        s = (cut if cut else s[: max_len - 3]).rstrip(" ,.;:") + "..."
    return s


def sanitize_why_now(text: str, max_len: int = 350) -> str:
    s = sanitize_text(text)
    replacements = (
        (re.compile(r"\bdati\s+strutturati\b", re.I), "informazioni di offerta chiare"),
        (re.compile(r"\bjson-ld\b", re.I), "lettura automatica"),
        (re.compile(r"\bsku\b", re.I), "codici articolo"),
        (re.compile(r"\bschema\b", re.I), "struttura informativa"),
    )
    for pat, rep in replacements:
        s = pat.sub(rep, s)
    s = s.replace("\u2014", "-")
    s = sanitize_text(s, max_len=max_len)
    for tok in BANNED_WHY_NOW_TOKENS:
        if tok in s.lower():
            s = re.sub(re.escape(tok), "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def parse_date_to_iso(raw_text: str, *, reference_date: date | None = None) -> str:
    """Parse ISO, EU numeric, Italian/English month-name, or relative dates into YYYY-MM-DD."""
    s = fold_ascii(str(raw_text or "")).strip()
    if not s:
        return ""
    ref = reference_date or date.today()
    min_d = date(2018, 1, 1)
    max_d = ref + timedelta(days=2)

    def _valid(y: int, m: int, d: int) -> str:
        try:
            cand = date(y, m, d)
        except ValueError:
            return ""
        if cand < min_d or cand > max_d:
            return ""
        return cand.isoformat()

    m = ISO_DATE_RE.search(s)
    if m:
        out = _valid(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if out:
            return out

    m = EU_DATE_RE.search(s)
    if m:
        out = _valid(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        if out:
            return out

    m = DMY_NAME_RE.search(s)
    if m:
        mon = MONTH_MAP.get(m.group(2).lower())
        if mon:
            out = _valid(int(m.group(3)), mon, int(m.group(1)))
            if out:
                return out

    m = MDY_NAME_RE.search(s)
    if m:
        mon = MONTH_MAP.get(m.group(1).lower())
        if mon:
            out = _valid(int(m.group(3)), mon, int(m.group(2)))
            if out:
                return out

    low = s.lower()
    if re.search(r"\b(?:today|oggi)\b", low):
        return ref.isoformat()
    if re.search(r"\b(?:yesterday|ieri)\b", low):
        return (ref - timedelta(days=1)).isoformat()

    m_rel = REL_EN_RE.search(low)
    if m_rel:
        n = int(m_rel.group(1))
        unit = m_rel.group(2)
        if unit.startswith("hour"):
            return ref.isoformat()
        if unit.startswith("day"):
            cand = ref - timedelta(days=n)
        elif unit.startswith("week"):
            cand = ref - timedelta(days=n * 7)
        elif unit.startswith("month"):
            cand = ref - timedelta(days=n * 30)
        else:
            cand = ref - timedelta(days=n * 365)
        return cand.isoformat() if min_d <= cand <= max_d else ""

    m_it = REL_IT_RE.search(low)
    if m_it:
        n = int(m_it.group(1))
        unit = m_it.group(2)
        if unit.startswith("or"):
            return ref.isoformat()
        if unit.startswith("giorn"):
            cand = ref - timedelta(days=n)
        elif unit.startswith("settiman"):
            cand = ref - timedelta(days=n * 7)
        elif unit.startswith("mes"):
            cand = ref - timedelta(days=n * 30)
        else:
            cand = ref - timedelta(days=n * 365)
        return cand.isoformat() if min_d <= cand <= max_d else ""

    return ""


def is_within_12_months(iso_date: str, *, reference_date: date | None = None) -> bool:
    s = str(iso_date or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return False
    ref = reference_date or date.today()
    try:
        parsed = date.fromisoformat(s)
    except ValueError:
        return False
    cutoff = ref - timedelta(days=366)
    return cutoff <= parsed <= (ref + timedelta(days=2))


class _PageDigestParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chrome_depth = 0
        self._in_title = False
        self._in_heading = False
        self.title_parts: list[str] = []
        self.meta_desc: str = ""
        self.headings: list[str] = []
        self._heading_buf: list[str] = []
        self.body_parts: list[str] = []
        self.hrefs: list[tuple[str, str]] = []
        self._cur_href: str | None = None
        self._cur_anchor: list[str] = []
        self.time_values: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        ad = {k.lower(): (v or "") for k, v in attrs}
        if t in ("script", "style", "noscript", "svg", "select", "option"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in ("nav", "header", "footer"):
            self._chrome_depth += 1
        elif t == "title":
            self._in_title = True
        elif t == "meta":
            name = ad.get("name", "").lower()
            prop = ad.get("property", "").lower()
            content = ad.get("content", "").strip()
            if content and not self.meta_desc and name == "description":
                self.meta_desc = content
            elif content and not self.meta_desc and prop == "og:description":
                self.meta_desc = content
        elif t in ("h1", "h2") and self._chrome_depth == 0:
            self._in_heading = True
            self._heading_buf = []
        elif t == "a":
            href = ad.get("href", "").strip()
            if href:
                self._cur_href = href
                self._cur_anchor = []
        elif t == "time":
            dt = ad.get("datetime", "").strip()
            if dt:
                self.time_values.append(dt)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg", "select", "option"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t in ("nav", "header", "footer"):
            if self._chrome_depth > 0:
                self._chrome_depth -= 1
            return
        if t == "title":
            self._in_title = False
        elif t in ("h1", "h2") and self._in_heading:
            self._in_heading = False
            h_txt = re.sub(r"\s+", " ", "".join(self._heading_buf)).strip()
            if h_txt and len(h_txt) >= 3 and len(self.headings) < 6:
                self.headings.append(h_txt[:160])
        elif t == "a" and self._cur_href is not None:
            anc = re.sub(r"\s+", " ", "".join(self._cur_anchor)).strip()
            self.hrefs.append((self._cur_href, anc))
            self._cur_href = None
            self._cur_anchor = []

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        txt = re.sub(r"\s+", " ", data).strip()
        if not txt:
            return
        if self._in_title:
            self.title_parts.append(txt)
        if self._in_heading:
            self._heading_buf.append(data)
        if self._cur_href is not None:
            self._cur_anchor.append(data)
        if self._chrome_depth == 0:
            self.body_parts.append(txt)


def _norm_host(url: str) -> str:
    try:
        return urlparse(url).netloc.lower().removeprefix("www.").split(":")[0]
    except Exception:
        return ""


def extract_page_digest(html: str, base_url: str, *, reference_date: date | None = None) -> dict[str, Any]:
    """Parse HTML via stdlib HTMLParser into concise positioning digest + careers/news links."""
    parser = _PageDigestParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:
        pass

    base_host = _norm_host(base_url)
    careers_urls: list[str] = []
    news_urls: list[str] = []
    seen_urls: set[str] = set()

    for href, anchor in parser.hrefs:
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        try:
            abs_url = urljoin(base_url, href).split("#", 1)[0]
            if not abs_url.lower().startswith(("http://", "https://")):
                continue
            parsed_path = urlparse(abs_url).path
        except ValueError:
            continue
        if SKIP_EXT_RE.search(parsed_path):
            continue
        host = _norm_host(abs_url)
        if not base_host or host != base_host:
            continue
        norm_key = abs_url.rstrip("/").lower()
        if norm_key in seen_urls or norm_key == base_url.rstrip("/").lower():
            continue
        combo = f"{parsed_path} {anchor}"
        if CAREERS_HREF_RE.search(combo) and len(careers_urls) < 2:
            seen_urls.add(norm_key)
            careers_urls.append(abs_url)
        elif NEWS_HREF_RE.search(parsed_path) and len(news_urls) < 2:
            seen_urls.add(norm_key)
            news_urls.append(abs_url)

    dates_found: list[str] = []
    for raw_dt in parser.time_values + JSONLD_DATE_RE.findall(html or ""):
        iso = parse_date_to_iso(raw_dt, reference_date=reference_date)
        if iso and iso not in dates_found:
            dates_found.append(iso)

    body_text = sanitize_text(" ".join(parser.body_parts), max_len=6000)
    return {
        "title": sanitize_text(" ".join(parser.title_parts), max_len=200),
        "meta_description": sanitize_text(parser.meta_desc, max_len=320),
        "headings": [sanitize_text(h, max_len=140) for h in parser.headings[:6]],
        "body_excerpt": body_text[:1200],
        "body_text": body_text,
        "careers_urls": careers_urls,
        "news_urls": news_urls,
        "dates_found": sorted(dates_found, reverse=True),
    }


def _clean_agency_name(raw: str) -> str:
    s = sanitize_text(raw, max_len=50)
    low = re.sub(r"^[\-\s:;.,/]+|[\-\s:;.,/]+$", "", s).lower()
    if low in GENERIC_AGENCY_NOISE:
        return ""
    alnum = re.sub(r"[^a-z0-9]", "", low)
    if len(alnum) < 3 or alnum in {"credits", "credit", "agency", "web"}:
        return ""
    return s.strip(" -:;.,/")


def _strip_boilerplate_clauses(text: str) -> str:
    parts = re.split(r"(?<=[.!?;|\n])\s+", text)
    kept = [p for p in parts if not COOKIE_PRIVACY_CLAUSE_RE.search(p)]
    return " ".join(kept)


def _snippet_around(text: str, match: re.Match[str], radius: int = 85) -> str:
    start = max(0, match.start() - radius)
    end = min(len(text), match.end() + radius)
    return sanitize_text(text[start:end], max_len=200)


def classify_momentum_text(
    title: str,
    snippet: str,
    url: str = "",
    *,
    is_careers_page: bool = False,
) -> tuple[str, str]:
    """Return `(momentum_type, matched_evidence_excerpt)` or `('NONE', '')`."""
    raw_blob = sanitize_text(f"{title}. {snippet}")
    if not raw_blob:
        return "NONE", ""

    # Remove privacy/cookie/GDPR, job-board footer, and contact-CTA clauses before detection
    clean_blob = _strip_boilerplate_clauses(raw_blob)
    if not clean_blob:
        return "NONE", ""

    if is_careers_page:
        has_hiring_ctx = bool(CAREERS_OPEN_ROLE_RE.search(clean_blob))
    else:
        has_hiring_ctx = bool(HIRING_CONTEXT_RE.search(clean_blob))

    if has_hiring_ctx and "diventa uno dei primi candidati" not in clean_blob.lower():
        m_mkt = MARKETING_GROWTH_ROLE_RE.search(clean_blob)
        if m_mkt:
            return "HIRING_MARKETING_GROWTH", _snippet_around(clean_blob, m_mkt)
        m_sales = SALES_ROLE_RE.search(clean_blob)
        if m_sales:
            return "HIRING_SALES", _snippet_around(clean_blob, m_sales)

    is_history_page = bool(CORPORATE_HISTORY_RE.search(f"{title} {url}"))

    if not is_history_page:
        m_fund = FUNDING_MA_RE.search(clean_blob)
        if m_fund:
            ctx = _snippet_around(clean_blob, m_fund, radius=90)
            if not TECH_ACQUISITION_RE.search(ctx) and not NEGATIVE_OR_METAPHOR_RE.search(clean_blob):
                return "FUNDING_OR_MA", ctx

    if not is_history_page:
        m_exp = EXPANSION_NEW_SITE_RE.search(clean_blob)
        if m_exp:
            ctx = _snippet_around(clean_blob, m_exp, radius=100)
            if not HISTORICAL_SITE_RE.search(ctx):
                return "EXPANSION_NEW_SITE", ctx

    m_ten = TENDER_WIN_RE.search(clean_blob)
    if m_ten and not NEGATIVE_OR_METAPHOR_RE.search(clean_blob):
        return "MAJOR_TENDER_WIN", _snippet_around(clean_blob, m_ten)

    m_prod = NEW_PRODUCT_RE.search(clean_blob)
    if m_prod:
        return "NEW_PRODUCT_OR_CATALOG", _snippet_around(clean_blob, m_prod)

    return "NONE", ""


def verify_serper_company_match(item: dict[str, Any], company_name: str, domain: str) -> bool:
    """Ensure Serper result genuinely refers to the target Italian company."""
    link = str(item.get("link") or "").strip().lower()
    if not link.startswith(("http://", "https://")):
        return False
    host = _norm_host(link)
    if any(nd in host for nd in NOISE_DOMAINS):
        return False
    if BLOCKED_SERPER_PATH_RE.search(urlparse(link).path):
        return False

    dom_low = (domain or "").strip().lower().removeprefix("www.")
    title = str(item.get("title") or "")
    snippet = str(item.get("snippet") or "")
    title_hay = fold_ascii(title).lower()
    hay = fold_ascii(f"{link} {title} {snippet}").lower()

    is_own_domain = bool(dom_low and (host == dom_low or host.endswith(f".{dom_low}")))
    if is_own_domain:
        return True

    # Reject mismatched foreign corporate domains sharing a short Italian brand token
    if dom_low.endswith(".it") and any(host.endswith(tld) for tld in FOREIGN_TLDS):
        return False

    sld = _sld(dom_low)
    sld_core = re.sub(r"(?:srls|srl|spa|group|italia)$", "", sld)
    tokens = extract_clean_tokens(company_name)
    distinctive = [t for t in tokens if t not in GENERIC_STOPWORDS and len(t) >= 3]
    if not distinctive and len(sld_core) < 5:
        return False

    # Require distinctive company token (or sld_core) in the TITLE for all non-own-domain results
    # (blocks multi-article digests and google.com/goto unrelated hits)
    has_title_brand = any(
        len(t) >= 4 and re.search(rf"\b{re.escape(t)}\b", title_hay) for t in distinctive
    ) or (len(sld_core) >= 5 and sld_core in title_hay)
    if not has_title_brand:
        return False

    if "google.com/goto" in link:
        return True

    if not ITALIAN_CONTEXT_RE.search(hay) and ".it/" not in link:
        return False

    ts_hay = fold_ascii(f"{title} {snippet}").lower()
    if len(distinctive) == 1:
        tok = distinctive[0]
        if len(tok) >= 5 and re.search(rf"\b{re.escape(tok)}\b", ts_hay):
            return True
        return len(sld_core) >= 5 and sld_core in ts_hay
    hits = sum(1 for tok in distinctive if re.search(rf"\b{re.escape(tok)}\b", ts_hay))
    return hits >= max(2, int((len(distinctive) + 1) * 0.6))


def _format_eur_it(val: int) -> str:
    if val >= 1_000_000:
        return f"EUR {val / 1_000_000:.1f}M"
    if val >= 1_000:
        return f"EUR {val // 1_000}K"
    return ""


def synthesize_claygent_record(
    account: dict[str, Any],
    *,
    homepage_digest: dict[str, Any] | None,
    momentum: dict[str, Any],
    observed_at: str,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Build & strictly validate all 7 ClaySignalRecord fields + momentum metadata."""
    ref = reference_date or date.today()
    piva = str(account["piva"]).strip()
    cname = sanitize_text(str(account.get("company_name") or piva), max_len=90)
    domain = str(account.get("domain") or "").strip().lower().removeprefix("www.")
    region = sanitize_text(str(account.get("region") or ""), max_len=40)
    sector = str(account.get("sector_cluster") or "").strip()
    sector_it = SECTOR_LABELS_IT.get(sector, "soluzioni e forniture B2B industriali")
    est_eur = int(account.get("estimated_min_eur") or 0)
    emp_count = int(account.get("employee_count") or 0)
    li_industry = sanitize_text(str(account.get("industry") or ""), max_len=60)
    primary_code = str(account.get("primary_signal_code") or "AI_SEARCH_SCHEMA_GAP").strip()
    incumbent_agency = _clean_agency_name(str(account.get("incumbent_agency") or ""))
    running_google = bool(account.get("running_google_ads"))
    running_meta = bool(account.get("running_meta_ads"))
    has_schema = bool(account.get("has_schema_jsonld"))
    blocks_ai = bool(account.get("blocks_ai_crawlers"))

    if emp_count >= 500 or est_eur >= 100_000_000:
        icp_fit_flag = "ENTERPRISE_GROUP_CHECK"
    elif est_eur >= 1_500_000 or emp_count >= 20:
        icp_fit_flag = "MID_B2B_FIT"
    else:
        icp_fit_flag = "LOW_FIT"

    digest = homepage_digest or {}
    pos_raw = digest.get("meta_description") or digest.get("title") or ""
    if not pos_raw and digest.get("headings"):
        pos_raw = digest["headings"][0]
    pos_snippet = sanitize_text(pos_raw, max_len=140)

    fit_bits = [f"{cname} ({region})" if region else cname]
    scale_bits: list[str] = []
    if est_eur > 0:
        scale_bits.append(f"scala stimata >= {_format_eur_it(est_eur)}")
    if emp_count > 0:
        scale_bits.append(f"{emp_count} dipendenti su LinkedIn")
    desc_sector = li_industry or sector_it
    fit_reason = f"{fit_bits[0]} opera in {desc_sector}"
    if scale_bits:
        fit_reason += f", {', '.join(scale_bits)}"
    if pos_snippet:
        fit_reason += f". Dal sito: {pos_snippet}"
    else:
        fit_reason += "."
    fit_reason = sanitize_text(fit_reason, max_len=390)

    m_type = str(momentum.get("momentum_type") or "NONE").strip()
    m_summary = sanitize_text(str(momentum.get("momentum_summary") or ""), max_len=240)
    m_url = str(momentum.get("momentum_source_url") or "").strip()
    m_pub = str(momentum.get("published_at") or "").strip()
    is_fresh = bool(momentum.get("is_fresh_12m")) and m_type != "NONE"

    if is_fresh:
        signal_code = "COMMERCIAL_MOMENTUM"
        if m_pub and is_within_12_months(m_pub, reference_date=ref):
            evidence_date = m_pub
        else:
            evidence_date = observed_at[:10]
        signal_source_url = m_url if m_url.startswith(("http://", "https://")) else f"https://{domain}/"
        signal_summary = sanitize_text(f"{m_type}: {m_summary}", max_len=290)
        if m_type == "HIRING_MARKETING_GROWTH":
            why_now = (
                f"{cname} sta ampliando il team marketing o digitale ({m_summary[:100]}). "
                f"E il momento adatto per affiancare una mappa della domanda B2B italiana su Google e assistenti AI "
                f"legata a {sector_it}."
            )
        elif m_type == "HIRING_SALES":
            why_now = (
                f"{cname} cerca figure commerciali ({m_summary[:100]}). "
                f"Prima di potenziare la rete vendita conviene presidiare meglio le ricerche B2B su Google e AI "
                f"per generare richieste qualificate su {sector_it}."
            )
        elif m_type == "FUNDING_OR_MA":
            why_now = (
                f"{cname} mostra segnali di crescita societaria o investimento ({m_summary[:100]}). "
                f"Una diagnosi sulla domanda organica italiana aiuta a scalare acquisizione B2B su {sector_it}."
            )
        elif m_type == "EXPANSION_NEW_SITE":
            why_now = (
                f"{cname} sta espandendo sedi o capacita operativa ({m_summary[:100]}). "
                f"Rendere l'offerta facilmente trovabile su Google e assistenti AI sostiene i nuovi volumi in {sector_it}."
            )
        elif m_type == "MAJOR_TENDER_WIN":
            why_now = (
                f"{cname} registra nuove commesse o aggiudicazioni ({m_summary[:100]}). "
                f"Con questa trazione e utile rafforzare la visibilita organica B2B verso buyer e uffici acquisti."
            )
        else:
            why_now = (
                f"{cname} ha appena aggiornato offerta o canali digitali ({m_summary[:100]}). "
                f"Una verifica sulla visibilita su Google e assistenti AI aiuta a trasformare la novita in contatti B2B."
            )
    else:
        evidence_date = "EVERGREEN_SITE_STATE"
        if primary_code == "AI_CRAWLER_BLOCKED" or blocks_ai:
            signal_code = "AI_CRAWLER_BLOCKED"
            signal_source_url = f"https://{domain}/robots.txt"
            signal_summary = "Il file robots.txt blocca i crawler degli assistenti AI sulla vetrina aziendale."
            why_now = (
                f"Oggi il sito di {cname} limita l'accesso agli assistenti AI come ChatGPT e Perplexity. "
                f"Per chi cerca fornitori di {sector_it}, questo riduce la probabilita di essere considerati in shortlist."
            )
        elif primary_code == "PAID_ADS_ORGANIC_GAP" or ((running_google or running_meta) and not has_schema):
            signal_code = "PAID_ADS_ORGANIC_GAP"
            signal_source_url = f"https://{domain}/"
            ads_lbl = "Google e Meta Ads" if (running_google and running_meta) else ("Google Ads" if running_google else "Meta Ads")
            signal_summary = f"Campagne attive ({ads_lbl}) senza pieno presidio informativo organico sul sito."
            why_now = (
                f"{cname} investe gia in {ads_lbl} per acquisire domanda B2B. "
                f"Rafforzare chiarezza dei contenuti su Google e assistenti AI per {sector_it} aiuta a ridurre la dipendenza dal solo traffico a pagamento."
            )
        elif primary_code == "BROCHURE_AGENCY_SITE" and incumbent_agency:
            signal_code = "BROCHURE_AGENCY_SITE"
            signal_source_url = f"https://{domain}/"
            ag_lbl = f" ({incumbent_agency})"
            signal_summary = f"Sito istituzionale gestito da agenzia esterna{ag_lbl}, da verificare sulla domanda organica B2B."
            why_now = (
                f"Accanto al sito attuale di {cname}{ag_lbl}, una mappa mirata della domanda B2B mostra "
                f"dove i buyer di {sector_it} cercano oggi su Google e assistenti AI senza rifare il design."
            )
        else:
            signal_code = "AI_SEARCH_SCHEMA_GAP"
            signal_source_url = f"https://{domain}/"
            signal_summary = "Sito raggiungibile ma con informazioni di offerta poco strutturate per Google e assistenti AI."
            why_now = (
                f"Quando uffici acquisti e buyer tecnici cercano {sector_it} su Google o tramite assistenti AI, "
                f"rendere piu chiare le pagine di offerta di {cname} aiuta ad intercettare richieste qualificate."
            )

    why_now = sanitize_why_now(why_now, max_len=350)
    if len(fit_reason) < 15:
        fit_reason = f"{cname} azienda B2B verificata in {sector_it}."
    if len(signal_summary) < 10:
        signal_summary = f"Segnale digitale verificato su {domain}."
    if len(why_now) < 20:
        why_now = f"Rendere piu chiara l'offerta B2B di {cname} su Google e assistenti AI aiuta a generare contatti."

    validated = ClaySignalRecord(
        icp_fit_flag=icp_fit_flag,
        fit_reason=fit_reason,
        signal_code=signal_code,
        signal_summary=signal_summary,
        evidence_date=evidence_date,
        signal_source_url=signal_source_url,
        why_now=why_now,
    )

    return {
        "piva": piva,
        "domain": domain,
        "icp_fit_flag": validated.icp_fit_flag,
        "fit_reason": validated.fit_reason,
        "signal_code": validated.signal_code,
        "signal_summary": validated.signal_summary,
        "evidence_date": validated.evidence_date,
        "signal_source_url": validated.signal_source_url,
        "why_now": validated.why_now,
        "momentum_type": m_type if is_fresh else "NONE",
        "momentum_summary": m_summary if is_fresh else "",
        "momentum_source_url": m_url if is_fresh else "",
        "published_at": m_pub if is_fresh else "",
        "observed_at": observed_at,
        "is_fresh_12m": is_fresh,
        "intel_source": str(momentum.get("intel_source") or "WEBSITE_ONLY"),
        "enriched_at": observed_at,
    }


async def _fetch_html(client: httpx.AsyncClient, url: str) -> tuple[str, str]:
    try:
        r = await client.get(url, follow_redirects=True, timeout=10.0)
        if r.status_code != 200:
            return "", str(r.url)
        ctype = r.headers.get("content-type", "").lower()
        if "text/html" not in ctype and "application/xhtml" not in ctype:
            return "", str(r.url)
        return r.text[:250_000], str(r.url)
    except Exception:
        return "", url


async def _inspect_website_tier1(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    account: dict[str, Any],
    *,
    reference_date: date,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Tier 1 ($0 HTTP): homepage digest + up to 2 careers pages (or 1 fallback) + 1 news page."""
    domain = str(account.get("domain") or "").strip().lower().removeprefix("www.")
    if not domain:
        return {}, {"momentum_type": "NONE", "is_fresh_12m": False, "intel_source": "NO_DOMAIN"}, False

    async with sem:
        home_url = f"https://{domain}/"
        html, final_home = await _fetch_html(client, home_url)
        if not html:
            html, final_home = await _fetch_html(client, f"http://{domain}/")
        if not html:
            return {}, {"momentum_type": "NONE", "is_fresh_12m": False, "intel_source": "SITE_UNREACHABLE"}, False

        digest = extract_page_digest(html, final_home, reference_date=reference_date)
        momentum: dict[str, Any] = {
            "momentum_type": "NONE",
            "momentum_summary": "",
            "momentum_source_url": "",
            "published_at": "",
            "is_fresh_12m": False,
            "intel_source": "WEBSITE_ONLY",
        }

        careers_to_check = list(digest["careers_urls"][:2])
        if not careers_to_check:
            careers_to_check.append(urljoin(final_home, "/lavora-con-noi"))

        for c_url in careers_to_check:
            c_html, c_final = await _fetch_html(client, c_url)
            if not c_html:
                continue
            c_dig = extract_page_digest(c_html, c_final, reference_date=reference_date)
            m_type, excerpt = classify_momentum_text(
                c_dig["title"],
                c_dig["body_text"],
                c_final,
                is_careers_page=True,
            )
            if m_type in ("HIRING_MARKETING_GROWTH", "HIRING_SALES"):
                pub = next((d for d in c_dig["dates_found"] if is_within_12_months(d, reference_date=reference_date)), "")
                prefix = "" if pub else "Live careers page: "
                momentum = {
                    "momentum_type": m_type,
                    "momentum_summary": sanitize_text(f"{prefix}{excerpt}", max_len=240),
                    "momentum_source_url": c_final,
                    "published_at": pub,
                    "is_fresh_12m": True,
                    "intel_source": "WEBSITE_CAREERS",
                }
                return digest, momentum, True

        for n_url in digest["news_urls"][:1]:
            n_html, n_final = await _fetch_html(client, n_url)
            if not n_html:
                continue
            n_dig = extract_page_digest(n_html, n_final, reference_date=reference_date)
            pub = next((d for d in n_dig["dates_found"] if is_within_12_months(d, reference_date=reference_date)), "")
            if not pub:
                pub_inline = parse_date_to_iso(n_dig["body_excerpt"], reference_date=reference_date)
                pub = pub_inline if is_within_12_months(pub_inline, reference_date=reference_date) else ""
            if pub:
                m_type, excerpt = classify_momentum_text(
                    n_dig["title"],
                    n_dig["body_excerpt"],
                    n_final,
                    is_careers_page=False,
                )
                if m_type != "NONE":
                    momentum = {
                        "momentum_type": m_type,
                        "momentum_summary": excerpt,
                        "momentum_source_url": n_final,
                        "published_at": pub,
                        "is_fresh_12m": True,
                        "intel_source": "WEBSITE_NEWS",
                    }
                    return digest, momentum, True

        return digest, momentum, True


def build_serper_momentum_query(company_name: str) -> str:
    clean_name = clean_search_name(company_name)
    return (
        f'"{clean_name}" '
        '(assunzioni OR "lavora con noi" OR "marketing manager" OR "nuova sede" '
        'OR stabilimento OR acquisizione OR investimento OR commessa OR appalto)'
    )


async def _search_serper_momentum_one(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    budget: SerperBudget,
    stop_event: asyncio.Event,
    serper_key: str,
    account: dict[str, Any],
    *,
    reference_date: date,
) -> tuple[dict[str, Any] | None, int | None, bool]:
    if stop_event.is_set():
        return None, None, False
    if not await budget.acquire():
        return None, None, False

    query = build_serper_momentum_query(str(account.get("company_name") or ""))
    async with sem:
        if stop_event.is_set():
            return None, None, False
        try:
            r = await client.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": serper_key, "Content-Type": "application/json"},
                json={"q": query, "gl": "it", "hl": "it", "tbs": "qdr:y", "num": 5},
                timeout=12.0,
            )
            if r.status_code in (400, 401, 403, 429):
                stop_event.set()
                return None, r.status_code, True
            if r.status_code != 200:
                return None, r.status_code, True
            organic = r.json().get("organic", [])
            if not isinstance(organic, list):
                return None, 200, True
        except Exception:
            return None, 0, True

    best: dict[str, Any] | None = None
    priority = {
        "HIRING_MARKETING_GROWTH": 6,
        "HIRING_SALES": 5,
        "FUNDING_OR_MA": 4,
        "EXPANSION_NEW_SITE": 3,
        "MAJOR_TENDER_WIN": 2,
        "NEW_PRODUCT_OR_CATALOG": 1,
    }
    for item in organic:
        if not verify_serper_company_match(item, str(account.get("company_name") or ""), str(account.get("domain") or "")):
            continue
        title = str(item.get("title") or "")
        snippet = str(item.get("snippet") or "")
        link = str(item.get("link") or "")
        raw_date = str(item.get("date") or "")
        pub_iso = parse_date_to_iso(raw_date, reference_date=reference_date)
        if not pub_iso:
            pub_iso = parse_date_to_iso(snippet, reference_date=reference_date)
        if not is_within_12_months(pub_iso, reference_date=reference_date):
            continue
        m_type, excerpt = classify_momentum_text(title, snippet, link, is_careers_page=False)
        if m_type == "NONE":
            continue
        cand = {
            "momentum_type": m_type,
            "momentum_summary": sanitize_text(f"{title} - {excerpt}", max_len=240),
            "momentum_source_url": link,
            "published_at": pub_iso,
            "is_fresh_12m": True,
            "intel_source": "SERPER_FRESH_NEWS",
        }
        if best is None or priority.get(m_type, 0) > priority.get(best["momentum_type"], 0):
            best = cand
    return best, 200, True


async def run_momentum_and_intel_batch(
    accounts: list[dict[str, Any]],
    *,
    max_serper_calls: int = 100,
    concurrency: int = 10,
    reference_date: date | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    ref = reference_date or date.today()
    t0 = time.perf_counter()
    observed_at = utc_now_iso()
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency)

    digests: list[dict[str, Any]] = []
    momenta: list[dict[str, Any]] = []
    homepages_ok = 0

    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, limits=limits) as client:
        t1_results = await asyncio.gather(
            *(_inspect_website_tier1(client, sem, acc, reference_date=ref) for acc in accounts)
        )
        for dig, mom, ok in t1_results:
            digests.append(dig)
            momenta.append(mom)
            if ok:
                homepages_ok += 1

        serper_key = os.getenv("SERPER_API_KEY", "").strip()
        serper_used = 0
        serper_hits = 0
        serper_statuses: Counter[str] = Counter()
        serper_stopped_fatal = False

        if max_serper_calls > 0 and serper_key:
            missing_idx = [i for i, m in enumerate(momenta) if not m.get("is_fresh_12m")]
            budget = SerperBudget(max_serper_calls)
            stop_event = asyncio.Event()
            serper_sem = asyncio.Semaphore(min(6, max(1, int(concurrency))))
            t2_results = await asyncio.gather(
                *(
                    _search_serper_momentum_one(
                        client,
                        serper_sem,
                        budget,
                        stop_event,
                        serper_key,
                        accounts[i],
                        reference_date=ref,
                    )
                    for i in missing_idx
                )
            )
            serper_used = budget.used
            serper_stopped_fatal = stop_event.is_set()
            for idx, (cand, status_code, budget_ok) in zip(missing_idx, t2_results):
                if not budget_ok:
                    continue
                if status_code is not None:
                    serper_statuses[str(status_code)] += 1
                if cand is not None:
                    momenta[idx] = cand
                    serper_hits += 1

    records: list[dict[str, Any]] = []
    fit_counts: Counter[str] = Counter()
    sig_counts: Counter[str] = Counter()
    mom_counts: Counter[str] = Counter()
    src_counts: Counter[str] = Counter()
    validation_errors = 0

    for acc, dig, mom in zip(accounts, digests, momenta):
        try:
            rec = synthesize_claygent_record(
                acc,
                homepage_digest=dig,
                momentum=mom,
                observed_at=observed_at,
                reference_date=ref,
            )
        except Exception:
            validation_errors += 1
            continue
        records.append(rec)
        fit_counts[rec["icp_fit_flag"]] += 1
        sig_counts[rec["signal_code"]] += 1
        mom_counts[rec["momentum_type"]] += 1
        src_counts[rec["intel_source"]] += 1

    summary: dict[str, Any] = {
        "accounts_targeted": len(accounts),
        "homepages_digested": homepages_ok,
        "records_validated": len(records),
        "validation_errors": validation_errors,
        "fresh_momentum_hits": sum(1 for r in records if r["is_fresh_12m"]),
        "serper_calls_used": serper_used,
        "max_serper_calls": max_serper_calls,
        "serper_key_present": bool(serper_key),
        "serper_momentum_hits": serper_hits,
        "serper_stopped_fatal": serper_stopped_fatal,
        "serper_http_statuses": dict(serper_statuses),
        "by_icp_fit_flag": dict(fit_counts),
        "by_signal_code": dict(sig_counts),
        "by_momentum_type": dict(mom_counts),
        "by_intel_source": dict(src_counts),
        "observed_at": observed_at,
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
    }
    return records, summary


def load_checkpoint(path_str: str) -> set[str]:
    if not path_str:
        return set()
    p = Path(path_str)
    if not p.exists():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        vals = data.get("checked_pivas", []) if isinstance(data, dict) else []
        return {str(v).strip() for v in vals if str(v).strip()}
    except Exception:
        return set()


def save_checkpoint(path_str: str, checked: set[str]) -> None:
    if not path_str:
        return
    p = Path(path_str)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"checked_pivas": sorted(checked)}, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch E5 Fresh Momentum & Claygent 7-Field Sales Intelligence.")
    parser.add_argument("--db", required=True, help="Local SQLite DB path")
    parser.add_argument("--env-file", default="", help="Optional explicit .env file path")
    parser.add_argument("--readiness", default="READY_MULTI_CHANNEL", help="Filter account_scores.outreach_readiness")
    parser.add_argument("--limit", type=int, default=100, help="Max accounts to process")
    parser.add_argument("--max-serper-calls", type=int, default=100, help="Hard Serper API call cap (0 = Tier 1 only)")
    parser.add_argument("--concurrency", type=int, default=10, help="Concurrent HTTP requests")
    parser.add_argument("--checkpoint-file", default="", help="Optional JSON checkpoint file storing checked_pivas")
    parser.add_argument("--output-report", required=True, help="Aggregate JSON report path (zero PII)")
    args = parser.parse_args()

    load_local_env(env_file=args.env_file or None, override=bool(args.env_file))
    conn = init_db(Path(args.db))
    checked_set = load_checkpoint(args.checkpoint_file)
    st_sql = ", ".join(f"'{s}'" for s in VERIFIED_STATUSES)

    rows = conn.execute(
        f"""
        SELECT c.piva, c.company_name, c.domain, c.region, c.sector_cluster, c.estimated_min_eur,
               a.icp_tier, a.priority_score, a.signal_score, a.primary_signal_code, a.outreach_readiness,
               COALESCE(lp.employee_count, 0) AS employee_count,
               COALESCE(lp.industry, '') AS industry,
               COALESCE(s.has_schema_jsonld, 0) AS has_schema_jsonld,
               COALESCE(s.blocks_ai_crawlers, 0) AS blocks_ai_crawlers,
               COALESCE(s.running_google_ads, 0) AS running_google_ads,
               COALESCE(s.running_meta_ads, 0) AS running_meta_ads,
               COALESCE(s.incumbent_agency, '') AS incumbent_agency
        FROM account_scores a
        JOIN companies c ON c.piva = a.piva
        LEFT JOIN site_signals s ON s.domain = c.domain
        LEFT JOIN linkedin_company_profiles lp ON lp.domain = c.domain
        LEFT JOIN account_sales_intelligence i ON i.piva = c.piva
        WHERE c.website_resolution_status IN ({st_sql})
          AND a.outreach_readiness = ?
          AND i.piva IS NULL
        ORDER BY a.priority_score DESC, COALESCE(lp.employee_count, 0) DESC, COALESCE(c.estimated_min_eur, 0) DESC
        """,
        (args.readiness,),
    ).fetchall()

    col_names = [
        "piva", "company_name", "domain", "region", "sector_cluster", "estimated_min_eur",
        "icp_tier", "priority_score", "signal_score", "primary_signal_code", "outreach_readiness",
        "employee_count", "industry", "has_schema_jsonld", "blocks_ai_crawlers",
        "running_google_ads", "running_meta_ads", "incumbent_agency",
    ]
    accounts: list[dict[str, Any]] = []
    for r in rows:
        d = dict(zip(col_names, r))
        if str(d["piva"]).strip() in checked_set:
            continue
        accounts.append(d)
        if len(accounts) >= args.limit:
            break

    records, summary = asyncio.run(
        run_momentum_and_intel_batch(
            accounts,
            max_serper_calls=args.max_serper_calls,
            concurrency=args.concurrency,
        )
    )
    upserted = upsert_account_sales_intelligence(conn, records)
    conn.close()

    checked_set.update(str(r["piva"]) for r in records)
    save_checkpoint(args.checkpoint_file, checked_set)

    summary["intel_rows_upserted"] = upserted
    summary["checkpoint_total_checked"] = len(checked_set)
    out = Path(args.output_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
