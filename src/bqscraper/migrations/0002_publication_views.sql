CREATE VIEW v_published_run AS
SELECT
    id,
    retailer_id,
    run_date,
    kind,
    scope_hash,
    context_key,
    parser_version,
    published_at
FROM scrape_run
WHERE status = 'published';

CREATE VIEW v_product_state AS
SELECT
    current.product_id,
    current.retailer_id,
    current.version_run_date,
    current.version_run_id,
    current.content_hash,
    current.published_run_id,
    current.last_changed_at,
    current.last_successful_check_at,
    current.last_checked_run_id,
    version.name,
    version.description,
    version.brand,
    version.ean,
    version.price,
    version.currency,
    version.was_price,
    version.promo_state,
    version.promo_label,
    version.category_path,
    version.seller_name,
    version.seller_type,
    version.offers,
    version.is_available,
    version.product_url,
    version.image_url,
    version.attributes,
    version.field_sources
FROM product_current AS current
JOIN product_version AS version
  ON version.run_date = current.version_run_date
 AND version.run_id = current.version_run_id
 AND version.product_id = current.product_id
JOIN scrape_run AS published_run ON published_run.id = current.published_run_id
WHERE published_run.status = 'published';

CREATE VIEW v_product_history AS
SELECT version.*, run.published_at, run.kind AS run_kind
FROM product_version AS version
JOIN scrape_run AS run ON run.id = version.run_id
WHERE run.status = 'published';

CREATE VIEW v_check_history AS
SELECT ledger.*, run.status AS run_status, run.published_at
FROM run_product AS ledger
JOIN scrape_run AS run ON run.id = ledger.run_id;

CREATE VIEW v_product_events AS
SELECT event.*, run.published_at, run.kind AS run_kind
FROM product_event AS event
JOIN scrape_run AS run ON run.id = event.run_id
WHERE run.status = 'published';
