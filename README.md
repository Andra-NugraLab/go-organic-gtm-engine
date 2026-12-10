# Go/Organic GTM Engine v2

An open-source, modular **Italian B2B GTM Engineering Engine** built to scale from a 369-account regional baseline to a **5,000-company All-Italy TAM** (`>= €1.5M` revenue) with ultra-low cost, deterministic guardrails, and zero vendor lock-in.

> **Privacy & Security Notice:** This public repository contains **zero real PII, zero prospect lists, and zero secrets**. All unit tests and examples use synthetic `.invalid` fixtures in `fixtures/`.

## Architecture

```mermaid
flowchart TD
    A["Layer 1: Official Italian Discovery<br/>ANAC Attestazioni SOA v2 (Open Data) + ATECO 2025"] --> B["Layer 2: Async Italian Crawler (sellbird v2)<br/>Emails, Phones, P.IVA Footer, SEO/AI Signals, SOA/ISO PDFs"]
    B --> C["Layer 3: Reverse-Engineered Claygent & Scoring<br/>Pydantic 7-Field Validator + Weighted 0-100 Signal Score"]
    C --> D["Layer 4: Deliverability Guardrails<br/>PEC Hard Block, DNS DoH Audit, Suppression Gate"]
    D --> E["Layer 5: Relational Storage (SQLite / Postgres)<br/>ACID Deduplication by 11-Digit P.IVA"]
```

## Quickstart

```bash
uv sync --dev
uv run pytest -q
```

## Modules

- `src/go_organic_gtm/config.py` — Official **ATECO 2025** 5-cluster taxonomy (with ATECO 2007 legacy mapping), ANAC SOA categories/classifiche (`OG1 >= IV`, `OG6`, `OS19`, `OG11`, `OS28`, `OS30`, etc.), and Italian PEC blocklist.
- `src/go_organic_gtm/ingest/anac_soa.py` — Streaming ingester for official Italian government **ANAC `Attestazioni SOA v2`** CSVs (`dati.anticorruzione.it`), deduplicating active companies by 11-digit `P.IVA`.
- `src/go_organic_gtm/ingest/legacy_crm.py` — Audits and merges legacy CRM accounts + recoverable backlog into SQLite with strict `P.IVA` deduplication and insolvency/multinational filtering.
- `src/go_organic_gtm/ingest/pmi_innovative.py` — Official Italian `PMI Innovative` open-data ZIP/CSV parser (`startup.registroimprese.it`).
- `src/go_organic_gtm/enrich/website_resolver.py` — Resumable, checkpointed Italian website resolver (Tier 1 zero-cost async DNS + deterministic slug probing + Art. 2250 c.c. `P.IVA` footer verification; optional Tier 2 `SERPER_API_KEY` / `BRAVE_API_KEY` hook).
- `src/go_organic_gtm/enrich/async_crawler.py` — `asyncio` + `httpx` crawler with Cloudflare XOR email decoding, JSON-LD extraction, Italian mobile/landline phone parsing, Art. 2250 c.c. footer `P.IVA` verification, governance PDF discovery, and SEO/AI Search signal detection.
- `src/go_organic_gtm/enrich/signal_scorer.py` — Pydantic v2 validator replicating Claygent's 7-field output contract (12-month freshness gate + banned jargon filter) and deterministic 0–100 weighted opportunity scoring.
- `src/go_organic_gtm/guardrails/deliverability.py` — Italian PEC hard blocker, pre-send suppression gate, and Google DoH DNS (`MX`/`SPF`/`DMARC`/`DKIM`) auditor.

## Resumable Batch CLI (Codex / Worker Friendly)

```bash
# Resolve next 500 pending websites in Lombardia (zero-cost Tier 1; auto-checkpoints to SQLite)
uv run python -m go_organic_gtm.enrich.website_resolver \
  --db ../data/gtm_tam_v2.db --region Lombardia --limit 500 --concurrency 20 \
  --output-report ../data/reports/website_resolver_batch.json

# Sync local SQLite master pool to Supabase PostgreSQL (PostgREST upsert, zero extra DB drivers)
SUPABASE_URL="https://<project-ref>.supabase.co" \
SUPABASE_SERVICE_ROLE_KEY="<service-role-key>" \
uv run python -m go_organic_gtm.sync.supabase_sync --db ../data/gtm_tam_v2.db --via-rest
```

## Benchmarks (Aggregate · Zero PII)

### 1. Zero-Cost Official Italian Open-Data Ingestion (All-Italy)
- **ANAC `Attestazioni SOA v2` (`dati.anticorruzione.it`):** `482,087` attestations + `1,809,044` category rows streamed → **`11,657`** unique active B2B companies (`OG1 >= IV`, all other target categories `>= III-BIS`, consortia excluded, deduplicated by 11-digit `P.IVA`).
- **InfoCamere `PMI Innovative` (`startup.registroimprese.it`):** `3,317` innovative SMEs parsed → **`134`** high-fit B2B SMEs (`>= €1M` `classe val.prod. D–H`, **97.0% with official websites**), adding `S3_Machinery_OEM` (`64`) and `S5_Tech_Engineering` (`38`).
- **Combined deduplicated master SQLite pool (incl. legacy CRM & recovered backlog):** **`12,506` unique active Italian B2B companies** (`€0` data cost).

### 2. Tier 1 Website Resolver Pilot (`50` Lombardia Companies · `€0`, No Search API)
- **Speed:** `50` companies in **`32.38s`** (`1.54 companies/sec`, ~5.4 min per 500-company batch)
- **Hit rate (Tier 1 slug + DNS + Art. 2250 c.c. P.IVA check):** **`58.0%`** (`10` `PIVA_VERIFIED` + `19` `CANDIDATE_NAME_MATCH`, `21` queued for optional Tier 2 search API)

### 3. Async Italian Site Crawler (`sellbird v2`, `concurrency=15`)
- **100 real Italian B2B domains crawled in `63.14s`** (`1.58 domains/sec`, projected **~52.7 min** for 5,000 domains at `€0` cost)
- **Reachability:** `92.0%` (`92/100` HTTP 200)
- **Extraction yield (of reachable):** `76.1%` non-PEC email (`70/92`), `69.6%` Italian phone (`64/92`), `55.4%` Art. 2250 c.c. footer `P.IVA` (`51/92`), `34.8%` governance/SOA/ISO PDFs (`32/92`), `53.3%` missing JSON-LD schema (`49/92`)

