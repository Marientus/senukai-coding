CREATE TABLE IF NOT EXISTS schema_migration (
    version integer PRIMARY KEY,
    name text NOT NULL,
    checksum char(64) NOT NULL,
    transactional boolean NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE retailer (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    code text NOT NULL UNIQUE CHECK (code ~ '^[a-z0-9_-]+$'),
    name text NOT NULL,
    base_url text NOT NULL CHECK (base_url ~ '^https://'),
    coordinator_generation bigint NOT NULL DEFAULT 0 CHECK (coordinator_generation >= 0),
    published_run_id uuid,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE category (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    retailer_id uuid NOT NULL REFERENCES retailer(id),
    url text NOT NULL,
    name text NOT NULL,
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (retailer_id, id),
    UNIQUE (retailer_id, url)
);

CREATE TABLE product (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    retailer_id uuid NOT NULL REFERENCES retailer(id),
    retailer_product_id text NOT NULL CHECK (retailer_product_id <> ''),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (retailer_id, id),
    UNIQUE (retailer_id, retailer_product_id)
);

CREATE TABLE scrape_run (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    retailer_id uuid NOT NULL REFERENCES retailer(id),
    run_date date NOT NULL DEFAULT ((now() AT TIME ZONE 'UTC')::date),
    kind text NOT NULL DEFAULT 'scheduled'
        CHECK (kind IN ('scheduled', 'manual', 'canary', 'reparse')),
    source_run_id uuid,
    status text NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'collected', 'accepted', 'rejected', 'published', 'aborted')),
    coordinator_generation bigint NOT NULL CHECK (coordinator_generation >= 0),
    config_hash text NOT NULL CHECK (config_hash ~ '^[0-9a-f]{64}$'),
    scope_hash text NOT NULL CHECK (scope_hash ~ '^[0-9a-f]{64}$'),
    scope jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(scope) = 'object'),
    context_key text NOT NULL DEFAULT 'default',
    parser_version text NOT NULL DEFAULT 'unknown',
    offer_policy_version integer NOT NULL DEFAULT 1 CHECK (offer_policy_version > 0),
    hash_schema_version integer NOT NULL DEFAULT 1 CHECK (hash_schema_version > 0),
    robots_hash text CHECK (robots_hash IS NULL OR robots_hash ~ '^[0-9a-f]{64}$'),
    baseline_run_id uuid,
    gate_check_execution_id uuid,
    started_at timestamptz NOT NULL DEFAULT now(),
    collected_at timestamptz,
    decided_at timestamptz,
    published_at timestamptz,
    abort_reason text,
    stats jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(stats) = 'object'),
    UNIQUE (retailer_id, run_date, id),
    UNIQUE (retailer_id, id),
    FOREIGN KEY (retailer_id, source_run_id) REFERENCES scrape_run (retailer_id, id),
    FOREIGN KEY (retailer_id, baseline_run_id) REFERENCES scrape_run (retailer_id, id),
    CHECK (source_run_id IS NULL OR source_run_id <> id),
    CHECK (baseline_run_id IS NULL OR baseline_run_id <> id),
    CHECK (status <> 'published' OR published_at IS NOT NULL)
);

ALTER TABLE retailer
    ADD CONSTRAINT retailer_published_run_fk
    FOREIGN KEY (id, published_run_id) REFERENCES scrape_run (retailer_id, id);

CREATE TABLE product_url (
    retailer_id uuid NOT NULL,
    product_id uuid NOT NULL,
    url text NOT NULL,
    first_seen_run_id uuid NOT NULL,
    last_seen_run_id uuid NOT NULL,
    PRIMARY KEY (retailer_id, product_id, url),
    FOREIGN KEY (retailer_id, product_id) REFERENCES product (retailer_id, id),
    FOREIGN KEY (retailer_id, first_seen_run_id) REFERENCES scrape_run (retailer_id, id),
    FOREIGN KEY (retailer_id, last_seen_run_id) REFERENCES scrape_run (retailer_id, id)
);

CREATE TABLE crawl_task (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    retailer_id uuid NOT NULL,
    run_date date NOT NULL,
    run_id uuid NOT NULL,
    stage text NOT NULL CHECK (stage IN ('robots', 'category', 'product')),
    canonical_key text NOT NULL CHECK (canonical_key <> ''),
    url text NOT NULL,
    original_url text NOT NULL,
    category_id uuid,
    priority smallint NOT NULL DEFAULT 100,
    state text NOT NULL DEFAULT 'pending'
        CHECK (
            state IN (
                'pending',
                'leased',
                'done',
                'retry_wait',
                'failed_terminal',
                'skipped_robots'
            )
        ),
    attempts smallint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts smallint NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_token uuid,
    lease_expires_at timestamptz,
    last_error jsonb,
    UNIQUE (run_id, stage, canonical_key),
    FOREIGN KEY (retailer_id, run_date, run_id)
        REFERENCES scrape_run (retailer_id, run_date, id),
    FOREIGN KEY (retailer_id, category_id) REFERENCES category (retailer_id, id),
    CHECK (attempts <= max_attempts),
    CHECK (
        (state = 'leased' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
        OR
        (state <> 'leased' AND lease_token IS NULL AND lease_expires_at IS NULL)
    ),
    CHECK (last_error IS NULL OR jsonb_typeof(last_error) = 'object')
);

CREATE TABLE origin_state (
    origin text PRIMARY KEY,
    next_request_at timestamptz NOT NULL DEFAULT now(),
    cooldown_until timestamptz,
    refusal_state boolean NOT NULL DEFAULT false,
    refusal_reason text,
    refusal_at timestamptz,
    cleared_by text,
    cleared_at timestamptz,
    CHECK (NOT refusal_state OR refusal_at IS NOT NULL)
);

CREATE TABLE origin_permit (
    origin text NOT NULL REFERENCES origin_state(origin),
    slot smallint NOT NULL CHECK (slot >= 0),
    lease_token uuid NOT NULL,
    lease_expires_at timestamptz NOT NULL,
    PRIMARY KEY (origin, slot)
);

CREATE TABLE staged_observation (
    retailer_id uuid NOT NULL,
    run_date date NOT NULL,
    run_id uuid NOT NULL,
    product_id uuid NOT NULL,
    name text,
    description text,
    brand text,
    ean text CHECK (ean IS NULL OR ean ~ '^[0-9]+$'),
    price numeric(12, 2),
    currency text CHECK (currency IS NULL OR currency ~ '^[A-Z]{3}$'),
    was_price numeric(12, 2),
    promo_state text NOT NULL DEFAULT 'unknown'
        CHECK (promo_state IN ('shown', 'no_promo', 'unknown')),
    promo_label text,
    category_path text[] NOT NULL DEFAULT '{}',
    seller_name text,
    seller_type text NOT NULL DEFAULT 'unknown'
        CHECK (seller_type IN ('first_party', 'marketplace', 'unknown')),
    offers jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(offers) = 'array'),
    is_available boolean,
    product_url text NOT NULL,
    image_url text,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(attributes) = 'object'),
    field_sources jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(field_sources) = 'object'),
    content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    raw_object_ref text,
    PRIMARY KEY (run_date, run_id, product_id),
    FOREIGN KEY (retailer_id, run_date, run_id)
        REFERENCES scrape_run (retailer_id, run_date, id),
    FOREIGN KEY (retailer_id, product_id) REFERENCES product (retailer_id, id),
    CHECK (
        price IS NULL
        OR (
            price >= 0
            AND price <> 'NaN'::numeric
            AND price < 'Infinity'::numeric
        )
    ),
    CHECK (
        was_price IS NULL
        OR (
            was_price >= 0
            AND was_price <> 'NaN'::numeric
            AND was_price < 'Infinity'::numeric
        )
    )
);

CREATE TABLE run_product (
    retailer_id uuid NOT NULL,
    run_date date NOT NULL,
    run_id uuid NOT NULL,
    product_id uuid NOT NULL,
    outcome text NOT NULL
        CHECK (
            outcome IN (
                'ok',
                'refused',
                'transient',
                'not_found',
                'parse_failed',
                'validation_rejected',
                'skipped_robots'
            )
        ),
    checked_at timestamptz NOT NULL DEFAULT now(),
    attempts smallint NOT NULL DEFAULT 1 CHECK (attempts >= 0),
    http_status smallint CHECK (http_status IS NULL OR http_status BETWEEN 100 AND 599),
    content_hash text CHECK (content_hash IS NULL OR content_hash ~ '^[0-9a-f]{64}$'),
    raw_object_ref text,
    version_run_date date,
    version_run_id uuid,
    error jsonb CHECK (error IS NULL OR jsonb_typeof(error) = 'object'),
    PRIMARY KEY (run_date, run_id, product_id),
    FOREIGN KEY (retailer_id, run_date, run_id)
        REFERENCES scrape_run (retailer_id, run_date, id),
    FOREIGN KEY (retailer_id, product_id) REFERENCES product (retailer_id, id),
    CHECK ((version_run_date IS NULL) = (version_run_id IS NULL))
);

CREATE TABLE run_product_membership (
    retailer_id uuid NOT NULL,
    run_date date NOT NULL,
    run_id uuid NOT NULL,
    category_id uuid NOT NULL,
    product_id uuid NOT NULL,
    PRIMARY KEY (run_date, run_id, category_id, product_id),
    FOREIGN KEY (retailer_id, run_date, run_id)
        REFERENCES scrape_run (retailer_id, run_date, id),
    FOREIGN KEY (retailer_id, category_id) REFERENCES category (retailer_id, id),
    FOREIGN KEY (retailer_id, product_id) REFERENCES product (retailer_id, id)
);

CREATE TABLE run_category_coverage (
    retailer_id uuid NOT NULL,
    run_date date NOT NULL,
    run_id uuid NOT NULL,
    category_id uuid NOT NULL,
    advertised_total integer CHECK (advertised_total IS NULL OR advertised_total >= 0),
    discovered integer NOT NULL DEFAULT 0 CHECK (discovered >= 0),
    fetched integer NOT NULL DEFAULT 0 CHECK (fetched >= 0),
    parsed integer NOT NULL DEFAULT 0 CHECK (parsed >= 0),
    valid integer NOT NULL DEFAULT 0 CHECK (valid >= 0),
    persisted integer NOT NULL DEFAULT 0 CHECK (persisted >= 0),
    fetch_failed integer NOT NULL DEFAULT 0 CHECK (fetch_failed >= 0),
    parse_failed integer NOT NULL DEFAULT 0 CHECK (parse_failed >= 0),
    rejected integer NOT NULL DEFAULT 0 CHECK (rejected >= 0),
    pages integer NOT NULL DEFAULT 0 CHECK (pages >= 0),
    last_page integer CHECK (last_page IS NULL OR last_page > 0),
    discovery_complete boolean NOT NULL DEFAULT false,
    stop_reason text,
    evidence jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(evidence) = 'object'),
    PRIMARY KEY (run_date, run_id, category_id),
    FOREIGN KEY (retailer_id, run_date, run_id)
        REFERENCES scrape_run (retailer_id, run_date, id),
    FOREIGN KEY (retailer_id, category_id) REFERENCES category (retailer_id, id)
);

CREATE TABLE product_version (
    retailer_id uuid NOT NULL,
    run_date date NOT NULL,
    run_id uuid NOT NULL,
    product_id uuid NOT NULL,
    name text,
    description text,
    brand text,
    ean text CHECK (ean IS NULL OR ean ~ '^[0-9]+$'),
    price numeric(12, 2),
    currency text CHECK (currency IS NULL OR currency ~ '^[A-Z]{3}$'),
    was_price numeric(12, 2),
    promo_state text NOT NULL DEFAULT 'unknown'
        CHECK (promo_state IN ('shown', 'no_promo', 'unknown')),
    promo_label text,
    category_path text[] NOT NULL DEFAULT '{}',
    seller_name text,
    seller_type text NOT NULL DEFAULT 'unknown'
        CHECK (seller_type IN ('first_party', 'marketplace', 'unknown')),
    offers jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(offers) = 'array'),
    is_available boolean,
    product_url text NOT NULL,
    image_url text,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(attributes) = 'object'),
    field_sources jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(field_sources) = 'object'),
    content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (run_date, run_id, product_id),
    FOREIGN KEY (retailer_id, run_date, run_id)
        REFERENCES scrape_run (retailer_id, run_date, id),
    FOREIGN KEY (retailer_id, product_id) REFERENCES product (retailer_id, id),
    CHECK (
        price IS NULL
        OR (
            price >= 0
            AND price <> 'NaN'::numeric
            AND price < 'Infinity'::numeric
        )
    ),
    CHECK (
        was_price IS NULL
        OR (
            was_price >= 0
            AND was_price <> 'NaN'::numeric
            AND was_price < 'Infinity'::numeric
        )
    )
);

ALTER TABLE run_product
    ADD CONSTRAINT run_product_version_fk
    FOREIGN KEY (version_run_date, version_run_id, product_id)
    REFERENCES product_version (run_date, run_id, product_id);

CREATE TABLE product_event (
    retailer_id uuid NOT NULL,
    run_date date NOT NULL,
    run_id uuid NOT NULL,
    product_id uuid NOT NULL,
    event text NOT NULL
        CHECK (event IN ('new', 'changed', 'returned', 'not_observed', 'rebaselined')),
    changed_fields text[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_date, run_id, product_id, event),
    FOREIGN KEY (retailer_id, run_date, run_id)
        REFERENCES scrape_run (retailer_id, run_date, id),
    FOREIGN KEY (retailer_id, product_id) REFERENCES product (retailer_id, id)
);

CREATE TABLE scope_product (
    retailer_id uuid NOT NULL,
    scope_hash text NOT NULL CHECK (scope_hash ~ '^[0-9a-f]{64}$'),
    product_id uuid NOT NULL,
    first_member_run_id uuid NOT NULL,
    last_member_run_id uuid NOT NULL,
    last_success_run_id uuid,
    PRIMARY KEY (retailer_id, scope_hash, product_id),
    FOREIGN KEY (retailer_id, product_id) REFERENCES product (retailer_id, id),
    FOREIGN KEY (retailer_id, first_member_run_id) REFERENCES scrape_run (retailer_id, id),
    FOREIGN KEY (retailer_id, last_member_run_id) REFERENCES scrape_run (retailer_id, id),
    FOREIGN KEY (retailer_id, last_success_run_id) REFERENCES scrape_run (retailer_id, id)
);

CREATE TABLE product_current (
    product_id uuid PRIMARY KEY,
    retailer_id uuid NOT NULL,
    version_run_date date NOT NULL,
    version_run_id uuid NOT NULL,
    content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    published_run_id uuid NOT NULL,
    last_changed_at timestamptz NOT NULL,
    last_successful_check_at timestamptz NOT NULL,
    last_checked_run_id uuid NOT NULL,
    FOREIGN KEY (retailer_id, product_id) REFERENCES product (retailer_id, id),
    FOREIGN KEY (version_run_date, version_run_id, product_id)
        REFERENCES product_version (run_date, run_id, product_id),
    FOREIGN KEY (retailer_id, published_run_id) REFERENCES scrape_run (retailer_id, id),
    FOREIGN KEY (retailer_id, last_checked_run_id) REFERENCES scrape_run (retailer_id, id)
) WITH (fillfactor = 80);

CREATE TABLE check_execution (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    retailer_id uuid NOT NULL,
    run_date date NOT NULL,
    run_id uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('gate', 'diagnostic')),
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    status text NOT NULL CHECK (status IN ('running', 'passed', 'failed', 'error', 'skipped')),
    required_checks text[] NOT NULL DEFAULT '{}',
    UNIQUE (retailer_id, run_date, run_id, id),
    FOREIGN KEY (retailer_id, run_date, run_id)
        REFERENCES scrape_run (retailer_id, run_date, id),
    CHECK (finished_at IS NULL OR finished_at >= started_at)
);

ALTER TABLE scrape_run
    ADD CONSTRAINT scrape_run_gate_check_fk
    FOREIGN KEY (retailer_id, run_date, id, gate_check_execution_id)
    REFERENCES check_execution (retailer_id, run_date, run_id, id);

CREATE TABLE check_result (
    execution_id uuid NOT NULL REFERENCES check_execution(id),
    layer text NOT NULL CHECK (layer IN ('rule', 'llm')),
    check_name text NOT NULL,
    blocking boolean NOT NULL DEFAULT true,
    status text NOT NULL CHECK (status IN ('passed', 'failed', 'warning', 'skipped', 'error')),
    metric numeric,
    threshold numeric,
    details jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(details) = 'object'),
    UNIQUE (execution_id, layer, check_name)
);

CREATE TABLE llm_audit (
    execution_id uuid PRIMARY KEY REFERENCES check_execution(id),
    status text NOT NULL CHECK (status IN ('complete', 'incomplete', 'refused', 'error', 'skipped')),
    model text,
    prompt_version text,
    items integer NOT NULL DEFAULT 0 CHECK (items >= 0),
    batches integer NOT NULL DEFAULT 0 CHECK (batches >= 0),
    refusals integer NOT NULL DEFAULT 0 CHECK (refusals >= 0),
    input_tokens bigint CHECK (input_tokens IS NULL OR input_tokens >= 0),
    output_tokens bigint CHECK (output_tokens IS NULL OR output_tokens >= 0),
    request_ids text[] NOT NULL DEFAULT '{}',
    reason text
);

CREATE INDEX crawl_task_pending_idx
    ON crawl_task (run_id, priority, next_attempt_at)
    WHERE state IN ('pending', 'retry_wait');
CREATE INDEX crawl_task_lease_expiry_idx
    ON crawl_task (lease_expires_at)
    WHERE state = 'leased';
CREATE INDEX run_product_product_date_idx
    ON run_product (product_id, run_date);
CREATE INDEX product_version_product_date_idx
    ON product_version (product_id, run_date);
CREATE INDEX run_product_membership_product_idx
    ON run_product_membership (run_date, run_id, product_id);
CREATE INDEX product_event_run_idx
    ON product_event (run_date, run_id);
