-- Migration 004: Explainable GTM account scores, signal attribution & enrichment gaps
CREATE TABLE IF NOT EXISTS public.account_scores (
    piva TEXT PRIMARY KEY REFERENCES public.companies(piva) ON DELETE CASCADE,
    domain TEXT,
    icp_tier TEXT NOT NULL,
    icp_fit_reason TEXT NOT NULL,
    signal_score INTEGER NOT NULL DEFAULT 0,
    priority_score INTEGER NOT NULL DEFAULT 0,
    signal_tags TEXT NOT NULL DEFAULT '[]',
    signal_reasons TEXT NOT NULL,
    primary_signal_code TEXT NOT NULL,
    recommended_angle TEXT NOT NULL,
    outreach_readiness TEXT NOT NULL,
    missing_enrichment TEXT NOT NULL DEFAULT '[]',
    scored_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_account_scores_priority
    ON public.account_scores(priority_score DESC);
CREATE INDEX IF NOT EXISTS idx_account_scores_icp_tier
    ON public.account_scores(icp_tier);
CREATE INDEX IF NOT EXISTS idx_account_scores_readiness
    ON public.account_scores(outreach_readiness);
CREATE INDEX IF NOT EXISTS idx_account_scores_primary_signal
    ON public.account_scores(primary_signal_code);

ALTER TABLE public.account_scores ENABLE ROW LEVEL SECURITY;
