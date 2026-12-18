-- Migration 003: LinkedIn company headcount & firmographic profiles (from Monid litescrape)
CREATE TABLE IF NOT EXISTS public.linkedin_company_profiles (
    domain TEXT PRIMARY KEY,
    piva TEXT REFERENCES public.companies(piva) ON DELETE SET NULL,
    slug TEXT NOT NULL,
    company_name TEXT,
    linkedin_url TEXT,
    employee_count INTEGER,
    company_size TEXT,
    followers INTEGER,
    industry TEXT,
    headquarters TEXT,
    founded INTEGER,
    specialties TEXT,
    enriched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_linkedin_company_profiles_piva
    ON public.linkedin_company_profiles(piva);
CREATE INDEX IF NOT EXISTS idx_linkedin_company_profiles_emp
    ON public.linkedin_company_profiles(employee_count DESC NULLS LAST);

ALTER TABLE public.linkedin_company_profiles ENABLE ROW LEVEL SECURITY;
