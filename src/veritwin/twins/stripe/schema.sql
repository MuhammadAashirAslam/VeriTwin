-- Stateful Stripe twin schema (idempotent DDL, foreign keys enabled).

CREATE TABLE IF NOT EXISTS stripe_customers (
    id TEXT PRIMARY KEY,
    email TEXT,
    name TEXT,
    description TEXT,
    currency TEXT,
    balance INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created INTEGER NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_stripe_customers_email
    ON stripe_customers (email);

CREATE TABLE IF NOT EXISTS stripe_payment_intents (
    id TEXT PRIMARY KEY,
    customer_id TEXT REFERENCES stripe_customers (id),
    amount INTEGER NOT NULL,
    amount_received INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    payment_method TEXT,
    description TEXT,
    latest_charge_id TEXT,
    cancellation_reason TEXT,
    canceled_at INTEGER,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stripe_payment_intents_customer
    ON stripe_payment_intents (customer_id);

CREATE TABLE IF NOT EXISTS stripe_charges (
    id TEXT PRIMARY KEY,
    customer_id TEXT REFERENCES stripe_customers (id),
    payment_intent_id TEXT REFERENCES stripe_payment_intents (id),
    amount INTEGER NOT NULL,
    amount_refunded INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    paid INTEGER NOT NULL DEFAULT 1,
    refunded INTEGER NOT NULL DEFAULT 0,
    description TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stripe_charges_customer
    ON stripe_charges (customer_id);
CREATE INDEX IF NOT EXISTS idx_stripe_charges_payment_intent
    ON stripe_charges (payment_intent_id);

CREATE TABLE IF NOT EXISTS stripe_refunds (
    id TEXT PRIMARY KEY,
    charge_id TEXT NOT NULL REFERENCES stripe_charges (id),
    payment_intent_id TEXT REFERENCES stripe_payment_intents (id),
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stripe_refunds_charge
    ON stripe_refunds (charge_id);

CREATE TABLE IF NOT EXISTS stripe_subscriptions (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES stripe_customers (id),
    status TEXT NOT NULL,
    price_id TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 1,
    currency TEXT NOT NULL DEFAULT 'usd',
    unit_amount INTEGER NOT NULL DEFAULT 0,
    cancel_at_period_end INTEGER NOT NULL DEFAULT 0,
    current_period_start INTEGER NOT NULL,
    current_period_end INTEGER NOT NULL,
    canceled_at INTEGER,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stripe_subscriptions_customer
    ON stripe_subscriptions (customer_id);

CREATE TABLE IF NOT EXISTS stripe_events (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    api_version TEXT NOT NULL,
    data_json TEXT NOT NULL,
    created INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stripe_events_type
    ON stripe_events (type);

CREATE TABLE IF NOT EXISTS stripe_idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS stripe_products (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS stripe_prices (
    id TEXT PRIMARY KEY,
    product_id TEXT NOT NULL REFERENCES stripe_products (id),
    currency TEXT NOT NULL,
    unit_amount INTEGER NOT NULL,
    type TEXT NOT NULL DEFAULT 'one_time',
    recurring_interval TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stripe_prices_product
    ON stripe_prices (product_id);

CREATE TABLE IF NOT EXISTS stripe_payment_methods (
    id TEXT PRIMARY KEY,
    customer_id TEXT REFERENCES stripe_customers (id),
    type TEXT NOT NULL DEFAULT 'card',
    card_brand TEXT NOT NULL DEFAULT 'visa',
    card_last4 TEXT NOT NULL DEFAULT '4242',
    card_exp_month INTEGER NOT NULL DEFAULT 12,
    card_exp_year INTEGER NOT NULL DEFAULT 2030,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stripe_payment_methods_customer
    ON stripe_payment_methods (customer_id);

CREATE TABLE IF NOT EXISTS stripe_checkout_sessions (
    id TEXT PRIMARY KEY,
    customer_id TEXT REFERENCES stripe_customers (id),
    payment_intent_id TEXT REFERENCES stripe_payment_intents (id),
    mode TEXT NOT NULL DEFAULT 'payment',
    status TEXT NOT NULL DEFAULT 'open',
    payment_status TEXT NOT NULL DEFAULT 'unpaid',
    currency TEXT NOT NULL DEFAULT 'usd',
    amount_total INTEGER NOT NULL DEFAULT 0,
    success_url TEXT NOT NULL,
    cancel_url TEXT,
    url TEXT NOT NULL,
    line_items_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stripe_checkout_sessions_customer
    ON stripe_checkout_sessions (customer_id);
