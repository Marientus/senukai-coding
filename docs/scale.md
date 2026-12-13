# Scale and next steps (design only)

## 1M+ listings daily

- **Load:** 1M pages/day ≈ 12 pages/second around the clock. At the measured ~125 KB per
  compressed page that is ~125 GB of raw pages per day.
- **Measured throughput:** one visible browser fetched 2,618 pages in 150 minutes (≈3.4 s per
  page including the 1 s delay), so ≈25k pages/day. A PDP for every product daily would need
  ~40 browsers in parallel; that is a load the site has to agree to.
- **Fetch less:** each category page already carries a JSON-LD price for each of its 48 tiles
  (3,582 priced tiles on the 75 saved listing pages). A daily price refresh of 1M products is
  ~21k listing pages (one browser-day). PDPs are fetched only for new products, price changes
  and a rotating slice for full attributes.
- **Runners:** replace the sequential loop with a task table that many stateless worker
  containers claim from (`SELECT … FOR UPDATE SKIP LOCKED`). A shared per-site limiter in the
  database controls the request rate, not the number of workers. This design was built and
  tested in the `v1-full` tag; it was removed here because one polite loop is enough for a few
  thousand pages.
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
Observations, the gate, publishing and history can be shared and keyed by retailer. The LLM
review can share the same prompt and output format, with page excerpts scoped to each retailer.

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
