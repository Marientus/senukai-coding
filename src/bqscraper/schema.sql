-- One schema file, applied idempotently by `bqscraper migrate`.

CREATE TABLE IF NOT EXISTS retailer (
    id serial PRIMARY KEY,
    code text NOT NULL UNIQUE,
    name text NOT NULL,
    base_url text NOT NULL
);

-- One crawl of a fixed set of categories. Runs with the same scope are comparable.
CREATE TABLE IF NOT EXISTS scrape_run (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    retailer_id integer NOT NULL REFERENCES retailer (id),
    scope text[] NOT NULL,
    source text NOT NULL CHECK (source IN ('browser', 'http', 'replay')),
    warc_path text NOT NULL,
    parser_version text NOT NULL,
    status text NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'failed', 'collected', 'rejected', 'published')),
    baseline_run_id uuid REFERENCES scrape_run (id),
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    published_at timestamptz,
    error text,
    CHECK (status <> 'published' OR published_at IS NOT NULL)
);

-- Discovery evidence per category: how many products the site advertised vs. what we found.
CREATE TABLE IF NOT EXISTS run_category (
    run_id uuid NOT NULL REFERENCES scrape_run (id),
    url text NOT NULL,
    name text NOT NULL,
    advertised_total integer,
    discovered integer NOT NULL DEFAULT 0,
    repeated integer NOT NULL DEFAULT 0, -- listing tiles already seen on an earlier page
    pages integer NOT NULL DEFAULT 0,
    complete boolean NOT NULL DEFAULT false,
    stop_reason text,
    PRIMARY KEY (run_id, url)
);
ALTER TABLE run_category ADD COLUMN IF NOT EXISTS repeated integer NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS product (
    id bigserial PRIMARY KEY,
    retailer_id integer NOT NULL REFERENCES retailer (id),
    retailer_product_id text NOT NULL,
    first_seen_run_id uuid NOT NULL REFERENCES scrape_run (id),
    UNIQUE (retailer_id, retailer_product_id)
);

-- One row per discovered product per run. A run's rows are its staging area; once the run is
-- published they become history.
CREATE TABLE IF NOT EXISTS observation (
    run_id uuid NOT NULL REFERENCES scrape_run (id),
    product_id bigint NOT NULL REFERENCES product (id),
    categories text[] NOT NULL,
    outcome text NOT NULL
        CHECK (outcome IN ('ok', 'not_found', 'fetch_failed', 'parse_failed', 'skipped_robots')),
    http_status smallint,
    checked_at timestamptz NOT NULL,
    warc_offset bigint,
    name text,
    brand text,
    ean text CHECK (ean ~ '^[0-9]+$'),
    price numeric(12, 2) CHECK (price >= 0),
    currency text CHECK (currency ~ '^[A-Z]{3}$'),
    was_price numeric(12, 2) CHECK (was_price >= 0),
    promo_state text CHECK (promo_state IN ('shown', 'no_promo', 'unknown')),
    promo_label text,
    category_path text[],
    seller_name text,
    seller_type text CHECK (seller_type IN ('first_party', 'marketplace', 'unknown')),
    is_available boolean,
    product_url text,
    image_url text,
    offers jsonb,
    attributes jsonb,
    field_sources jsonb,
    issues jsonb,
    PRIMARY KEY (run_id, product_id),
    CHECK (outcome <> 'ok' OR name IS NOT NULL)
);

-- What changed for each product when a run was published, compared with the previous one.
CREATE TABLE IF NOT EXISTS product_change (
    run_id uuid NOT NULL REFERENCES scrape_run (id),
    product_id bigint NOT NULL REFERENCES product (id),
    change text NOT NULL CHECK (change IN ('new', 'changed', 'gone', 'returned')),
    changed_fields text[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_id, product_id)
);

-- Rule and LLM health-check results for a run.
CREATE TABLE IF NOT EXISTS health_check (
    run_id uuid NOT NULL REFERENCES scrape_run (id),
    layer text NOT NULL CHECK (layer IN ('rule', 'llm')),
    name text NOT NULL,
    blocking boolean NOT NULL,
    status text NOT NULL CHECK (status IN ('passed', 'failed', 'warning', 'skipped', 'error')),
    metric numeric,
    threshold numeric,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    checked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, layer, name)
);

CREATE INDEX IF NOT EXISTS observation_product_idx ON observation (product_id);

-- Latest published observation of every product.
CREATE OR REPLACE VIEW product_current AS
SELECT DISTINCT ON (o.product_id)
    p.retailer_product_id, r.published_at, o.*
FROM observation AS o
JOIN scrape_run AS r ON r.id = o.run_id AND r.status = 'published'
JOIN product AS p ON p.id = o.product_id
WHERE o.outcome = 'ok'
ORDER BY o.product_id, r.published_at DESC;
