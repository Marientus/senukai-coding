# Scale and next steps (design only)

## 1M+ listings daily

- **Load:** 1M pages/day ≈ 12 pages/second around the clock. At the measured ~125 KB per
  compressed page that is ~125 GB of raw pages per day.
- **Runners:** many stateless worker containers pulling tasks from the PostgreSQL queue
  (`SELECT … FOR UPDATE SKIP LOCKED`). The request rate is controlled by a shared per-site
  limiter in the database, not by the number of workers.
- **Freshness tiers:** not every page needs a daily visit. Re-fetch high-traffic or recently
  changed products daily and the long tail less often, with an explicit freshness target per tier.
- **Access:** at this volume, get an agreed rate or a data feed from the site; never scale by
  getting around refusals.

## Database at scale

- **Partition** the large per-run tables by date, so old data is dropped by detaching a
  partition rather than deleting rows.
- **Raw pages** move from local disk to object storage (Azure Blob / S3) with lifecycle rules.
- **Publishing** in batches behind a "current snapshot" pointer, so readers keep seeing the old
  snapshot until the new one is complete.
- A **read replica** for reporting if queries start slowing the crawl down.

Each of these is added only when a measurement shows it is needed.

## A second competitor

Each site gets its own adapter: category discovery, product parser and its access settings.
Everything after parsing (staging, gate, quarantine, publish, history, LLM audit) is shared and
keyed by retailer.

## Matching competitor products to our assortment

1. **Barcode (GTIN/EAN)** — normalise to 14 digits, validate the check digit, match exactly.
   Most reliable, but regional versions (UK vs. Lithuania: plug, packaging, bundle) can have
   different barcodes.
2. **Brand + manufacturer model number (MPN)** — for products without a shared barcode.
   Keep manufacturer suffixes and compare explicit variant evidence; a UK storefront is not
   evidence that a product is the UK model.
3. **Title and attributes** (size, pack quantity, power…) — fuzzy or embedding similarity to
   propose candidates, confirmed by a person.

Every match is sanity-checked (pack size, price ratio) and stored with its method and
confidence, so a price comparison can be traced back to why two products were matched.
