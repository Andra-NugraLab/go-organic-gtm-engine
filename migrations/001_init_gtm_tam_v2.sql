-- Go/Organic GTM Engine v2 — Supabase PostgreSQL Schema
-- Follows Supabase Postgres Best Practices & Security Checklist (RLS + zero anon exposure)

CREATE TABLE IF NOT EXISTS public.companies (
    piva TEXT PRIMARY KEY,
    company_name TEXT NOT NULL,
    legal_form TEXT,
    is_consortium BOOLEAN NOT NULL DEFAULT FALSE,
    province_code TEXT,
    province_name TEXT,
    region TEXT,
    sector_cluster TEXT,
    ateco_2025 TEXT,
    soa_categories TEXT,
    max_soa_classifica TEXT,
    estimated_min_eur BIGINT NOT NULL DEFAULT 0,
    website_url TEXT,
    domain TEXT,
    company_email TEXT,
    company_phone TEXT,
    phone_type TEXT,
    website_resolution_status TEXT NOT NULL DEFAULT 'PENDING',
    website_match_confidence TEXT DEFAULT '',
    source TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.site_signals (
    domain TEXT PRIMARY KEY,
    piva TEXT REFERENCES public.companies(piva) ON DELETE SET NULL,
    reachable BOOLEAN NOT NULL DEFAULT FALSE,
    http_status INTEGER,
    piva_footer_match BOOLEAN NOT NULL DEFAULT FALSE,
    has_schema_jsonld BOOLEAN NOT NULL DEFAULT FALSE,
    blocks_ai_crawlers BOOLEAN NOT NULL DEFAULT FALSE,
    running_google_ads BOOLEAN NOT NULL DEFAULT FALSE,
    running_meta_ads BOOLEAN NOT NULL DEFAULT FALSE,
    incumbent_agency TEXT,
    governance_pdf_urls TEXT,
    linkedin_urls TEXT,
    emails_found TEXT,
    phones_found TEXT,
    signal_score SMALLINT NOT NULL DEFAULT 0,
    crawled_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.suppressions (
    email TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Indexes for fast Table Editor filtering, n8n/Railway lookups & wave slicing
CREATE INDEX IF NOT EXISTS idx_companies_region_cluster
    ON public.companies (region, sector_cluster);
CREATE INDEX IF NOT EXISTS idx_companies_resolution_status
    ON public.companies (website_resolution_status);
CREATE INDEX IF NOT EXISTS idx_companies_source
    ON public.companies (source);
CREATE INDEX IF NOT EXISTS idx_companies_estimated_eur
    ON public.companies (estimated_min_eur DESC);
CREATE INDEX IF NOT EXISTS idx_companies_domain
    ON public.companies (domain)
    WHERE domain IS NOT NULL AND domain <> '';

CREATE INDEX IF NOT EXISTS idx_site_signals_piva
    ON public.site_signals (piva);
CREATE INDEX IF NOT EXISTS idx_site_signals_score
    ON public.site_signals (signal_score DESC);

-- Security: Enable RLS on all exposed public tables and revoke public anon/authenticated access
ALTER TABLE public.companies ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.site_signals ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.suppressions ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.companies, public.site_signals, public.suppressions
    FROM anon, authenticated;

-- Convenience dashboard view (security_invoker = true per Supabase security checklist)
CREATE OR REPLACE VIEW public.v_companies_with_website
WITH (security_invoker = true) AS
SELECT
    piva,
    company_name,
    region,
    sector_cluster,
    ateco_2025,
    soa_categories,
    max_soa_classifica,
    estimated_min_eur,
    website_url,
    domain,
    company_email,
    company_phone,
    website_resolution_status,
    source
FROM public.companies
WHERE website_url IS NOT NULL AND website_url <> ''
ORDER BY estimated_min_eur DESC;

REVOKE ALL ON public.v_companies_with_website FROM anon, authenticated;
