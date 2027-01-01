-- Stateful Resend twin schema (idempotent DDL, foreign keys enabled).

CREATE TABLE IF NOT EXISTS resend_domains (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'not_started',
    region TEXT NOT NULL DEFAULT 'us-east-1',
    created_at TEXT NOT NULL,
    verified_at TEXT
);

CREATE TABLE IF NOT EXISTS resend_api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    permission TEXT NOT NULL DEFAULT 'full_access',
    domain_id TEXT REFERENCES resend_domains (id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_resend_api_keys_domain
    ON resend_api_keys (domain_id);

CREATE TABLE IF NOT EXISTS resend_audiences (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resend_contacts (
    id TEXT PRIMARY KEY,
    audience_id TEXT NOT NULL REFERENCES resend_audiences (id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    first_name TEXT,
    last_name TEXT,
    unsubscribed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (audience_id, email)
);

CREATE INDEX IF NOT EXISTS idx_resend_contacts_audience
    ON resend_contacts (audience_id);

CREATE INDEX IF NOT EXISTS idx_resend_contacts_email
    ON resend_contacts (email);

CREATE TABLE IF NOT EXISTS resend_emails (
    id TEXT PRIMARY KEY,
    from_email TEXT NOT NULL,
    to_json TEXT NOT NULL,
    cc_json TEXT NOT NULL DEFAULT '[]',
    bcc_json TEXT NOT NULL DEFAULT '[]',
    reply_to_json TEXT NOT NULL DEFAULT '[]',
    subject TEXT NOT NULL,
    html TEXT,
    text TEXT,
    tags_json TEXT NOT NULL DEFAULT '[]',
    headers_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'sent',
    domain_id TEXT REFERENCES resend_domains (id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    last_event TEXT NOT NULL DEFAULT 'sent',
    scheduled_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_resend_emails_domain
    ON resend_emails (domain_id);

CREATE TABLE IF NOT EXISTS resend_idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
