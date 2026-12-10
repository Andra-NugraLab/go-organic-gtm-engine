-- Go/Organic GTM Engine v2 — Decision Makers Table (Governance PDF & Corporate HTML)
-- Follows Supabase Postgres Best Practices & Security Checklist (RLS + zero anon exposure)

CREATE TABLE IF NOT EXISTS public.decision_makers (
    dm_key TEXT PRIMARY KEY,
    piva TEXT NOT NULL REFERENCES public.companies(piva) ON DELETE CASCADE,
    domain TEXT,
    full_name TEXT NOT NULL,
    role_title TEXT NOT NULL,
    role_priority SMALLINT NOT NULL DEFAULT 0,
    source_type TEXT NOT NULL,
    source_url TEXT NOT NULL,
    evidence_snippet TEXT,
    extracted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_decision_makers_piva
    ON public.decision_makers (piva);
CREATE INDEX IF NOT EXISTS idx_decision_makers_priority
    ON public.decision_makers (role_priority DESC);

ALTER TABLE public.decision_makers ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.decision_makers
    FROM anon, authenticated;
