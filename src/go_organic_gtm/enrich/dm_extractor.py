"""Deterministic Italian B2B Decision Maker Extractor (Governance PDFs & Corporate HTML).

Extracts Amministratore Unico, Amministratore Delegato, Presidente del CdA,
Legale Rappresentante, Direttore Generale/Commerciale/Tecnico from:
  1. Official ANAC Attestato SOA PDFs (`Titolo nome e cognome Codice Fiscale` blocks)
     with strict exclusion of the SOA certifying agency's bottom `timbro della SOA` footer.
  2. Italian governance PDFs (ISO 9001, Modello 231, Codice Etico, Parita di Genere)
     with case-sensitive person-name guards, certifying-body blocklist, and cross-company dedup.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import re
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import httpx
from pypdf import PdfReader

from go_organic_gtm.db import init_db, upsert_decision_makers
from go_organic_gtm.enrich.async_crawler import UA
from go_organic_gtm.env import load_local_env

logging.getLogger("pypdf").setLevel(logging.ERROR)

ROLE_PATTERN = (
    r"Amministratore\s+Delegato|"
    r"Amministratore\s+Unico|"
    r"Presidente\s+del\s+C\.?d\.?A\.?|"
    r"Presidente|"
    r"Legale\s+Rappresentante|"
    r"Direttore\s+Generale|"
    r"Direttore\s+Commerciale|"
    r"Responsabile\s+Commerciale|"
    r"Direttore\s+Tecnico|"
    r"Managing\s+Director|"
    r"Chief\s+Executive\s+Officer|"
    r"CEO|"
    r"Titolare|"
    r"Fondatore"
)

HONORIFIC_PATTERN = r"(?i:(?:Ing|Dott(?:\.?ssa)?|Geom|Arch|Avv|Prof|Rag|Sig(?:\.?ra)?|Per\.?\s*Ind)\.?\s+)"

NAME_TOKEN = r"[A-ZÀÈÉÌÒÙ][A-Za-zÀ-ÖØ-öø-ÿ'’\-]{1,22}"
NAME_SEQ = rf"{NAME_TOKEN}(?:[ \t]+(?:(?:d'|D'|di|Di|DI|de|De|DE|del|Del|DEL|della|Della|DELLA|da|Da|DA|la|La|LA|lo|Lo|LO)[ \t]+)?{NAME_TOKEN}){{1,3}}"

# Case-sensitive on NAME_SEQ so lowercase Italian prose words NEVER match!
ROLE_BEFORE_NAME_RE = re.compile(
    rf"(?i:(?:L['’]?\s*|Il\s+)?(?P<role>{ROLE_PATTERN}))(?:[ \t]*[:\-–,][ \t]*|[ \t]*\n[ \t]*){HONORIFIC_PATTERN}?(?!(?i:{ROLE_PATTERN}))(?P<name>{NAME_SEQ})"
)

NAME_BEFORE_ROLE_RE = re.compile(
    rf"{HONORIFIC_PATTERN}?(?P<name>[A-ZÀÈÉÌÒÙ][a-zà-öø-ÿ'’\-]{{1,20}}(?:[ \t]+(?:(?:d'|di|de|del|della|da|la|lo)[ \t]+)?[A-ZÀÈÉÌÒÙ][a-zà-öø-ÿ'’\-]{{1,20}}){{1,3}})[ \t]*(?:[,–\-|][ \t]*|\n[ \t]*)(?i:(?:L['’]?\s*|Il\s+)?(?P<role>{ROLE_PATTERN}))\b"
)

SOA_TABLE_HEADER_RE = re.compile(r"(?i)Titolo\s+nome\s+e\s+cognome\s+Codice\s+Fiscale")
SOA_PERSON_CF_LINE_RE = re.compile(
    rf"^\s*{HONORIFIC_PATTERN}?(?P<name>{NAME_SEQ})[ \t]+[A-Z]{{6}}\d{{2}}[A-Z]\d{{2}}[A-Z]\d{{3}}[A-Z]\b",
    re.M,
)

CERTIFIER_CONTEXT_RE = re.compile(
    r"timbro\s+della\s+soa|apave|icmq|intertek|perry\s+johnson|\bpjr\b|business\s+assurance|"
    r"\bdnv\b|bureau\s+veritas|\bt[uü]v\b|\brina\b|\bsgs\b|dekra|lrqa|kiwa|certiquality|"
    r"accredia|lead\s+auditor|anac\s+guidelines|chairman\s+and\s+general\s+manager|"
    r"general\s+manager|sorveglianza\s+1",
    re.I,
)

NAME_PARTICLES = frozenset({"di", "de", "del", "della", "delle", "dei", "degli", "da", "la", "lo"})

NON_PERSON_WORDS = frozenset({
    "srl", "spa", "srls", "snc", "sas", "scarl", "societa", "azienda", "impresa", "gruppo",
    "politica", "qualita", "sistema", "gestione", "codice", "etico", "modello", "organismo",
    "vigilanza", "certificato", "attestato", "direzione", "generale", "legale", "rappresentante",
    "amministratore", "unico", "delegato", "presidente", "sede", "italia", "italiana", "milano",
    "roma", "torino", "brescia", "bergamo", "veneto", "lombardia", "data", "firma", "rev",
    "revisione", "pagina", "allegato", "decreto", "legge", "norma", "privacy", "trattamento",
    "dati", "personali", "titolare", "responsabile", "cliente", "clienti", "fornitore", "lavoro",
    "sicurezza", "ambiente", "parita", "genere", "consiglio", "amministrazione", "consorzio",
    "via", "piazza", "viale", "corso", "impianti", "costruzioni", "servizi", "edilizia",
    "engineering", "tecnologie", "sistemi", "progetti", "lavori", "generali", "industriale",
    "industriali", "tecnico", "commerciale", "ufficio", "direttore", "fondatore", "socio",
    "unipersonale", "liquidazione", "statuto", "bilancio", "organigramma", "documento",
    "emissione", "validita", "scadenza", "regolamento", "europeo", "gdpr", "iso", "soa",
    "per", "informazioni", "puntuali", "anche", "proposta", "organo", "pone", "come",
    "obiettivo", "sovrintende", "alla", "produzione", "gli", "amministratori", "delegati",
    "chairman", "general", "manager", "business", "assurance", "registrars", "and", "the",
    "for", "with",
})


def _ascii_lower(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


def role_priority(role_title: str) -> int:
    low = _ascii_lower(role_title)
    if "amministratore delegato" in low or low == "ceo" or "chief executive" in low or "managing director" in low:
        return 100
    if "amministratore unico" in low or "titolare" in low or "fondatore" in low:
        return 95
    if "presidente" in low:
        return 90
    if "legale rappresentante" in low:
        return 90
    if "direttore generale" in low:
        return 80
    if "commerciale" in low:
        return 75
    if "direttore tecnico" in low:
        return 65
    return 50


def normalize_role_title(raw: str) -> str:
    clean = re.sub(r"\s+", " ", (raw or "").strip())
    low = _ascii_lower(clean)
    mapping = {
        "amministratore delegato": "Amministratore Delegato",
        "amministratore unico": "Amministratore Unico",
        "legale rappresentante": "Legale Rappresentante",
        "direttore generale": "Direttore Generale",
        "direttore commerciale": "Direttore Commerciale",
        "responsabile commerciale": "Responsabile Commerciale",
        "direttore tecnico": "Direttore Tecnico",
        "managing director": "Managing Director",
        "chief executive officer": "CEO",
        "ceo": "CEO",
        "titolare": "Titolare",
        "fondatore": "Fondatore",
    }
    if low in mapping:
        return mapping[low]
    if "presidente" in low and "cda" in low.replace(".", ""):
        return "Presidente del CdA"
    if low == "presidente":
        return "Presidente"
    return clean.title()


def normalize_person_name(raw: str) -> str:
    clean = re.sub(r"\s+", " ", (raw or "").strip(" .,:;-–|/()[]\t\r\n"))
    parts = clean.split()
    out: list[str] = []
    for i, p in enumerate(parts):
        low = p.lower()
        if i > 0 and low in NAME_PARTICLES:
            out.append(low.capitalize())
        elif "'" in p or "’" in p:
            sep = "'" if "'" in p else "’"
            left, right = p.split(sep, 1)
            out.append(f"{left.capitalize()}'{right.capitalize()}")
        else:
            out.append(p.capitalize())
    return " ".join(out)


def is_valid_person_name(name: str) -> bool:
    if not name or any(ch.isdigit() for ch in name):
        return False
    tokens = name.split()
    if not (2 <= len(tokens) <= 4):
        return False
    alpha_tokens = 0
    for tok in tokens:
        clean_tok = _ascii_lower(tok).replace("'", "").replace("-", "")
        if len(clean_tok) < 2 or not clean_tok.isalpha():
            return False
        if clean_tok in NON_PERSON_WORDS:
            return False
        if clean_tok not in NAME_PARTICLES:
            alpha_tokens += 1
    return alpha_tokens >= 2


def extract_text_from_pdf_bytes(
    data: bytes,
    max_head_pages: int = 6,
    max_tail_pages: int = 2,
) -> str:
    if not data:
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return ""
        total = len(reader.pages)
        if total == 0:
            return ""
        page_indices = list(range(min(total, max_head_pages)))
        if total > max_head_pages:
            tail_start = max(max_head_pages, total - max_tail_pages)
            page_indices.extend(range(tail_start, total))
        chunks: list[str] = []
        for idx in page_indices:
            try:
                txt = reader.pages[idx].extract_text() or ""
                if txt.strip():
                    chunks.append(txt)
            except Exception:
                continue
        return "\n".join(chunks)
    except Exception:
        return ""


def extract_soa_attestato_dms(
    text: str,
    *,
    piva: str,
    domain: str,
    source_url: str,
) -> list[dict[str, object]]:
    """Extract official Legale Rappresentante & Direttore Tecnico from ANAC Attestato SOA PDFs.

    Never stores the 16-char Italian Codice Fiscale and strictly ignores the SOA agency's
    bottom `timbro della SOA` signature footer.
    """
    if not text or not piva or not SOA_TABLE_HEADER_RE.search(text):
        return []

    # Truncate before categories & SOA agency footer
    cut = text
    for stop_pat in (r"(?i)Categorie\s+e\s+classifiche", r"(?i)timbro\s+della\s+SOA"):
        m_stop = re.search(stop_pat, cut)
        if m_stop:
            cut = cut[: m_stop.start()]

    parts = SOA_TABLE_HEADER_RE.split(cut)
    if len(parts) < 2:
        return []

    best_by_key: dict[str, dict[str, object]] = {}
    # Block 1 = Rappresentanti legali; Block 2 = Direttori tecnici
    block_roles = [
        ("Legale Rappresentante", 90, "SOA Rappresentanti legali"),
        ("Direttore Tecnico", 65, "SOA Direttori tecnici"),
    ]
    for idx, block in enumerate(parts[1:3]):
        role_title, prio, label = block_roles[idx]
        for m in SOA_PERSON_CF_LINE_RE.finditer(block):
            full_name = normalize_person_name(m.group("name"))
            if not is_valid_person_name(full_name):
                continue
            dm_key = f"{piva}::{_ascii_lower(full_name)}"
            prev = best_by_key.get(dm_key)
            if prev is None or prio > int(prev["role_priority"]):
                best_by_key[dm_key] = {
                    "dm_key": dm_key,
                    "piva": piva,
                    "domain": domain,
                    "full_name": full_name,
                    "role_title": role_title,
                    "role_priority": prio,
                    "source_type": "SOA_ATTESTATO_PDF",
                    "source_url": source_url,
                    "evidence_snippet": f"{label}: {full_name}",
                }

    return sorted(best_by_key.values(), key=lambda r: (-int(r["role_priority"]), str(r["full_name"])))


def extract_dms_from_text(
    text: str,
    *,
    piva: str,
    domain: str,
    source_type: str,
    source_url: str,
) -> list[dict[str, object]]:
    if not text or not piva:
        return []

    # 1. Official ANAC Attestato SOA structured block parser (highest precision)
    soa_dms = extract_soa_attestato_dms(text, piva=piva, domain=domain, source_url=source_url)
    if soa_dms:
        return soa_dms

    # If this is an SOA certificate without parseable top table, never parse its bottom SOA agency footer
    if re.search(r"(?i)timbro\s+della\s+SOA", text):
        return []

    # 2. Generic governance PDF / corporate HTML signature extraction
    norm_text = re.sub(r"[ \t]+", " ", text)
    best_by_key: dict[str, dict[str, object]] = {}

    for rx in (ROLE_BEFORE_NAME_RE, NAME_BEFORE_ROLE_RE):
        for m in rx.finditer(norm_text):
            ctx_start = max(0, m.start() - 180)
            ctx_end = min(len(norm_text), m.end() + 180)
            if CERTIFIER_CONTEXT_RE.search(norm_text[ctx_start:ctx_end]):
                continue
            raw_name = m.group("name")
            raw_role = m.group("role")
            full_name = normalize_person_name(raw_name)
            if not is_valid_person_name(full_name):
                continue
            role_title = normalize_role_title(raw_role)
            prio = role_priority(role_title)
            dm_key = f"{piva}::{_ascii_lower(full_name)}"
            start = max(0, m.start() - 25)
            end = min(len(norm_text), m.end() + 25)
            snippet = re.sub(r"\s+", " ", norm_text[start:end]).strip()[:160]

            prev = best_by_key.get(dm_key)
            if prev is None or prio > int(prev["role_priority"]):
                best_by_key[dm_key] = {
                    "dm_key": dm_key,
                    "piva": piva,
                    "domain": domain,
                    "full_name": full_name,
                    "role_title": role_title,
                    "role_priority": prio,
                    "source_type": source_type,
                    "source_url": source_url,
                    "evidence_snippet": snippet,
                }

    return sorted(best_by_key.values(), key=lambda r: (-int(r["role_priority"]), str(r["full_name"])))


async def fetch_pdf_bytes_capped(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int,
) -> bytes:
    buf = bytearray()
    try:
        async with client.stream("GET", url) as resp:
            if resp.status_code >= 400:
                return b""
            ctype = (resp.headers.get("content-type") or "").lower()
            if "pdf" not in ctype and not url.lower().split("?")[0].endswith(".pdf"):
                return b""
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    return b""
        return bytes(buf)
    except Exception:
        return b""


async def extract_for_company(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    rec: dict[str, object],
    max_pdf_bytes: int,
) -> tuple[list[dict[str, object]], int]:
    piva = str(rec["piva"])
    domain = str(rec.get("domain", "") or "")
    pdf_urls: list[str] = list(rec.get("pdf_urls", []) or [])[:3]
    found: dict[str, dict[str, object]] = {}
    pdfs_parsed = 0

    async with sem:
        for url in pdf_urls:
            data = await fetch_pdf_bytes_capped(client, url, max_pdf_bytes)
            if not data:
                continue
            text = extract_text_from_pdf_bytes(data)
            if not text:
                continue
            pdfs_parsed += 1
            for dm in extract_dms_from_text(
                text,
                piva=piva,
                domain=domain,
                source_type="GOVERNANCE_PDF",
                source_url=url,
            ):
                k = str(dm["dm_key"])
                if k not in found or int(dm["role_priority"]) > int(found[k]["role_priority"]):
                    found[k] = dm
    return list(found.values()), pdfs_parsed


async def run_extraction_batch(
    targets: list[dict[str, object]],
    concurrency: int = 10,
    max_pdf_mb: int = 6,
    timeout: float = 12.0,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    t0 = time.perf_counter()
    sem = asyncio.Semaphore(concurrency)
    max_pdf_bytes = max(1, int(max_pdf_mb)) * 1024 * 1024
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(
        headers={"User-Agent": UA},
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
        limits=limits,
    ) as client:
        outcomes = await asyncio.gather(
            *(extract_for_company(client, sem, rec, max_pdf_bytes) for rec in targets)
        )

    raw_dms: list[dict[str, object]] = []
    total_pdfs_parsed = 0
    for dms, parsed in outcomes:
        total_pdfs_parsed += parsed
        raw_dms.extend(dms)

    # Cross-company certifier signatory filter: drop non-SOA GOVERNANCE_PDF names appearing in >= 2 distinct P.IVAs
    name_pivas: dict[str, set[str]] = defaultdict(set)
    for d in raw_dms:
        if d.get("source_type") == "GOVERNANCE_PDF":
            name_pivas[_ascii_lower(str(d["full_name"]))].add(str(d["piva"]))
    repeated_certifiers = {nm for nm, pivas in name_pivas.items() if len(pivas) >= 2}

    all_dms = [
        d for d in raw_dms
        if not (d.get("source_type") == "GOVERNANCE_PDF" and _ascii_lower(str(d["full_name"])) in repeated_certifiers)
    ]

    companies_with_dm = len({str(d["piva"]) for d in all_dms})
    elapsed = round(time.perf_counter() - t0, 2)
    role_counts = Counter(str(d["role_title"]) for d in all_dms)
    source_counts = Counter(str(d["source_type"]) for d in all_dms)
    n = len(targets)
    summary = {
        "companies_scanned": n,
        "pdfs_parsed": total_pdfs_parsed,
        "companies_with_dm": companies_with_dm,
        "company_dm_hit_rate_pct": round(100.0 * companies_with_dm / n, 1) if n else 0.0,
        "total_dms_extracted": len(all_dms),
        "certifier_signatories_filtered": len(raw_dms) - len(all_dms),
        "by_source_type": dict(source_counts),
        "top_roles": dict(role_counts.most_common(8)),
        "elapsed_seconds": elapsed,
    }
    return all_dms, summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Deterministic Italian B2B Decision Maker PDF Extractor.")
    parser.add_argument("--db", required=True, help="SQLite DB path")
    parser.add_argument("--env-file", default="", help="Optional explicit .env file path")
    parser.add_argument("--limit", type=int, default=100, help="Max companies with governance PDFs to scan")
    parser.add_argument("--concurrency", type=int, default=10, help="Async concurrency")
    parser.add_argument("--max-pdf-mb", type=int, default=6, help="Max PDF download size in MB")
    parser.add_argument("--reextract", action="store_true", help="Re-scan companies already in decision_makers")
    parser.add_argument("--output-report", required=True, help="Aggregate JSON report path (zero raw PII)")
    args = parser.parse_args()

    load_local_env(env_file=args.env_file or None, override=bool(args.env_file))
    conn = init_db(Path(args.db))
    where = [
        "governance_pdf_urls IS NOT NULL",
        "governance_pdf_urls <> ''",
        "governance_pdf_urls <> '[]'",
        "piva IS NOT NULL",
        "piva <> ''",
    ]
    if not args.reextract:
        where.append("piva NOT IN (SELECT DISTINCT piva FROM decision_makers)")
    sql = f"""
    SELECT piva, domain, governance_pdf_urls
    FROM site_signals
    WHERE {' AND '.join(where)}
    ORDER BY signal_score DESC, domain ASC
    LIMIT ?
    """
    rows = conn.execute(sql, (args.limit,)).fetchall()
    targets: list[dict[str, object]] = []
    for piva, domain, raw_pdfs in rows:
        try:
            pdfs = json.loads(raw_pdfs)
        except Exception:
            pdfs = []
        if isinstance(pdfs, list) and pdfs:
            targets.append({"piva": piva, "domain": domain or "", "pdf_urls": pdfs})

    dms, summary = asyncio.run(
        run_extraction_batch(targets, concurrency=args.concurrency, max_pdf_mb=args.max_pdf_mb)
    )
    upserted = upsert_decision_makers(conn, dms)
    conn.close()
    summary["decision_makers_upserted"] = upserted

    out = Path(args.output_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
