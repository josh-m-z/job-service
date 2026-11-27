CREATE TABLE IF NOT EXISTS jobs (
    id UUID PRIMARY KEY,
    worker_id UUID,
    job_type TEXT NOT NULL,
    payload JSONB NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    result JSONB,
    last_error TEXT,
    lease_expires_at TIMESTAMPTZ,
    idempotency_key TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS job_attempts (
    id UUID PRIMARY KEY,
    job_id UUID NOT NULL REFERENCES jobs(id),
    attempt_number INTEGER DEFAULT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ DEFAULT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    error TEXT DEFAULT NULL,
    UNIQUE (job_id, attempt_number)
);

CREATE TABLE IF NOT EXISTS outbox_events (
    id UUID PRIMARY KEY,
    job_id UUID NOT NULL REFERENCES jobs(id),
    published BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    published_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_created_at ON jobs(status, created_at DESC);

-- Also upgrades the previous generic schema without touching legacy product tables.
ALTER TABLE outbox_events ADD COLUMN IF NOT EXISTS available_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE INDEX IF NOT EXISTS idx_outbox_unpublished
ON outbox_events(created_at)
WHERE published = FALSE;

CREATE INDEX IF NOT EXISTS idx_jobs_running_lease
ON jobs(lease_expires_at) WHERE status = 'running';

-- Crawler product schema: additive initialization, no deletion of existing data.
CREATE TABLE IF NOT EXISTS crawls (
    id UUID PRIMARY KEY,
    seed_url TEXT NOT NULL,
    origin TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status = 'active'),
    max_pages INTEGER NOT NULL CHECK (max_pages BETWEEN 1 AND 100),
    max_depth INTEGER NOT NULL CHECK (max_depth BETWEEN 0 AND 10),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS crawl_pages (
    id UUID PRIMARY KEY,
    crawl_id UUID NOT NULL REFERENCES crawls(id),
    job_id UUID NOT NULL UNIQUE REFERENCES jobs(id),
    url TEXT NOT NULL CHECK (octet_length(url) <= 2048),
    depth INTEGER NOT NULL CHECK (depth >= 0),
    outcome TEXT,
    final_url TEXT,
    http_status INTEGER,
    title TEXT,
    meta_description TEXT,
    canonical_url TEXT,
    error_kind TEXT,
    error TEXT,
    processed_attempt_id UUID REFERENCES job_attempts(id),
    processed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (crawl_id, url)
);

CREATE TABLE IF NOT EXISTS crawl_links (
    source_page_id UUID NOT NULL REFERENCES crawl_pages(id),
    target_url TEXT NOT NULL CHECK (octet_length(target_url) <= 2048),
    PRIMARY KEY (source_page_id, target_url)
);
