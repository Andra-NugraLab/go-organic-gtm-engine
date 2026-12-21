-- Migration 005: Fresh Momentum & Claygent 7-Field Sales Intelligence (Batch E5)
CREATE TABLE IF NOT EXISTS public.account_sales_intelligence (
    piva TEXT PRIMARY KEY REFERENCES public.companies(piva) ON DELETE CASCADE,
    domain TEXT,
    icp_fit_flag TEXT NOT NULL,
    fit_reason TEXT NOT NULL,
    signal_code TEXT NOT NULL,
    signal_summary TEXT NOT NULL,
    evidence_date TEXT NOT NULL,
    signal_source_url TEXT NOT NULL,
    why_now TEXT NOT NULL,
    momentum_type TEXT NOT NULL DEFAULT 'NONE',
    momentum_summary TEXT NOT NULL DEFAULT '',
    momentum_source_url TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    is_fresh_12m BOOLEAN NOT NULL DEFAULT FALSE,
    intel_source TEXT NOT NULL DEFAULT 'BATCH_E5_HYBRID',
    enriched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_account_intel_icp_fit_flag
    ON public.account_sales_intelligence(icp_fit_flag);
CREATE INDEX IF NOT EXISTS idx_account_intel_signal_code
    ON public.account_sales_intelligence(signal_code);
CREATE INDEX IF NOT EXISTS idx_account_intel_momentum_type
    ON public.account_sales_intelligence(momentum_type);
CREATE INDEX IF NOT EXISTS idx_account_intel_is_fresh_12m
    ON public.account_sales_intelligence(is_fresh_12m);

ALTER TABLE public.account_sales_intelligence ENABLE ROW LEVEL SECURITY;
