CREATE TABLE quarantined_product (
    retailer_id uuid NOT NULL,
    run_date date NOT NULL,
    run_id uuid NOT NULL,
    product_id uuid NOT NULL,
    reasons jsonb NOT NULL CHECK (
        jsonb_typeof(reasons) = 'array' AND jsonb_array_length(reasons) > 0
    ),
    quarantined_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at timestamptz,
    resolved_run_id uuid REFERENCES scrape_run (id),
    PRIMARY KEY (run_date, run_id, product_id),
    FOREIGN KEY (retailer_id, run_date, run_id)
        REFERENCES scrape_run (retailer_id, run_date, id),
    FOREIGN KEY (run_date, run_id, product_id)
        REFERENCES run_product (run_date, run_id, product_id) ON DELETE CASCADE,
    FOREIGN KEY (retailer_id, product_id) REFERENCES product (retailer_id, id),
    CHECK ((resolved_at IS NULL) = (resolved_run_id IS NULL))
);

CREATE INDEX quarantined_product_unresolved
    ON quarantined_product (retailer_id, product_id) WHERE resolved_at IS NULL;
