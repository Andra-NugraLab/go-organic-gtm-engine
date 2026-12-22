-- Migration 006: Direct DM contact fields, email verification status, strict constraints & partial indexes

ALTER TABLE public.decision_makers
    ADD COLUMN IF NOT EXISTS dm_email TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS dm_phone TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS dm_linkedin_url TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS email_verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
    ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS contact_source TEXT NOT NULL DEFAULT '';

ALTER TABLE public.companies
    ADD COLUMN IF NOT EXISTS email_verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
    ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMPTZ;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'chk_decision_makers_email_verification_status'
          AND conrelid = 'public.decision_makers'::regclass
    ) THEN
        ALTER TABLE public.decision_makers
            ADD CONSTRAINT chk_decision_makers_email_verification_status
            CHECK (email_verification_status IN ('UNVERIFIED', 'VALID', 'CATCH_ALL', 'INVALID', 'SUPPRESSED'));
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'chk_companies_email_verification_status'
          AND conrelid = 'public.companies'::regclass
    ) THEN
        ALTER TABLE public.companies
            ADD CONSTRAINT chk_companies_email_verification_status
            CHECK (email_verification_status IN ('UNVERIFIED', 'VALID', 'CATCH_ALL', 'INVALID', 'SUPPRESSED'));
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_decision_makers_dm_email
    ON public.decision_makers (dm_email)
    WHERE dm_email <> '';

CREATE INDEX IF NOT EXISTS idx_decision_makers_dm_linkedin_url
    ON public.decision_makers (dm_linkedin_url)
    WHERE dm_linkedin_url <> '';

CREATE INDEX IF NOT EXISTS idx_decision_makers_email_ver_status
    ON public.decision_makers (email_verification_status)
    WHERE email_verification_status <> 'UNVERIFIED';

CREATE INDEX IF NOT EXISTS idx_companies_email_ver_status
    ON public.companies (email_verification_status)
    WHERE email_verification_status <> 'UNVERIFIED';

ALTER TABLE public.decision_makers ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.companies ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.decision_makers FROM anon, authenticated;
REVOKE ALL ON TABLE public.companies FROM anon, authenticated;

NOTIFY pgrst, 'reload schema';
