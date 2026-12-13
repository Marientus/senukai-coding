# B&Q product scraper

A small Python 3.12 + PostgreSQL pipeline that collects product data from diy.com (B&Q UK),
keeps a history of what changed between runs, and checks each run's health with deterministic
rules before publishing it. An optional LLM compares sampled extractions with saved pages, reads
attributes from titles, and helps repair the parser after a site change.

```
crawl (browser | http | replay)  →  observation rows  →  rule gate  →  publish + change events
        │                                                   │
        └── every page saved to a WARC file                 └── optional LLM review
```

The delivered data covers three security categories: **2,509 products**, all three categories
paged to the end. Discovery is 2,509 of 2,518 advertised (99.64%): the listing served 22 tiles
twice on later pages (the `Repeated tiles` column), and 9 advertised products were never shown on
any page. All three runs in [data/runs](data/runs) replay the same saved pages, so together they
show the history mechanism:

| Run | Parser | Result |
| --- | --- | --- |
| [c318a518](data/runs/c318a518-8e8f-4bfe-838f-a95e9bd671b2/report.md) | 0.1.0 | first run of the scope: 2,509 `new` |
| [d619dbbd](data/runs/d619dbbd-c478-4a9c-9ec3-759fcb0068dc/report.md) | 0.1.0 | same input again: 0 changes (publishing is deterministic) |
| [ed977a46](data/runs/ed977a46-b51f-4ae2-98f1-c70613aeafd1/report.md) | 0.2.0 | parser fix for was-price: 380 `changed`, `fill_drift` accepted at publish, LLM check run |

**Use ed977a46.** Parser 0.1.0 took a marketplace was-price from `originPrice` during a discount
window. The page never shows that amount, so 315 products in the first two exports have a wrong
was-price: 309 have one where the page shows none, and 6 have the wrong amount. 0.2.0 stores the
amount the page shows; on all 2,509 saved pages the stored was-price now matches the page.

## Quick start

The saved pages (`data/raw/live-2500/pages.warc.gz`, 320 MB) are not in git. On a fresh clone,
read the exports above and run the test suite, including the PostgreSQL tests:

```powershell
Copy-Item .env.example .env          # then set a private password in .env
docker compose up -d db
uv sync
uv run --env-file .env pytest        # TEST_DATABASE_URL comes from .env
```

With the WARC in place, the delivered run is rebuilt offline (no network):

```powershell
uv run --env-file .env bqscraper migrate
uv run --env-file .env bqscraper crawl --replay data\raw\live-2500\pages.warc.gz
$run = '<run_id printed above>'
uv run --env-file .env bqscraper report --run $run --output data\runs
```

A replay into a database that already holds a published run is compared with that run and
may need `publish --accept` (see below).

A live crawl uses a visible Chrome window by default (`uv run playwright install chrome` once):

```powershell
uv run --env-file .env bqscraper crawl --category https://www.diy.com/electrical-security/security-safety/alarms.cat
```

## Commands

| Command | What it does |
| --- | --- |
| `migrate` | Apply [schema.sql](src/bqscraper/schema.sql) (idempotent). |
| `crawl` | robots.txt → category pages → product pages → rule gate → publish. `--fetcher browser\|http`, `--replay WARC`, `--delay`, `--llm-model`, `--no-publish`. |
| `health --run` | Re-run the rule checks on a collected run. |
| `publish --run [--accept CHECK]` | Publish a run that passes the gate and record its changes. `--accept` names a reviewed blocking failure (repeatable); the acceptance is stored on the check and shown in the report. |
| `llm-check --run --model` | Compare 20 parsed products with their saved pages and extract title attributes in the same request. Up to 10 are products the parser flagged; the rest are random. `extract-titles` is an alias. |
| `repair-parser --run --field --model` | Ask an LLM for a replacement CSS selector and test it on saved pages. |
| `report --run` | Write `products.jsonl`, `health.json` and `report.md`. |

## How it works

**Fetching** ([fetch.py](src/bqscraper/fetch.py)). B&Q refuses plain HTTP clients (CloudFront
503), so the default fetcher is a visible Playwright Chrome window. It loads only the HTML
document, keeps the browser's own identity, and waits at least one second between requests. An
honest Scrapling HTTP session is available too, with no stealth and no impersonation. Every
response is appended to a WARC file, so `--replay` can rebuild any run offline.

**Crawling** ([crawl.py](src/bqscraper/crawl.py)) is a plain sequential loop:

1. Read robots.txt. Without it, the run doesn't start.
2. Page through each category, recording the advertised total, pages walked and why paging stopped.
3. Fetch and parse each product.

The first refusal (403/429/503 or a challenge page), or three failures in a row, stops the run
as `failed`. Nothing is retried around a refusal.

**Parsing** ([parse/](src/bqscraper/parse)) uses Scrapling's selector to read each field from
JSON-LD, then the page's embedded app state, then visible CSS. Each field records which source
it came from. The parsed price is checked against the price printed on the page, and barcodes
are check-digit validated. The was-price is the amount the page shows; if structured data
disagrees, the displayed amount wins and the disagreement is recorded. Marketplace sellers and
all their offers are kept.

**History** ([schema.sql](src/bqscraper/schema.sql), [publish.py](src/bqscraper/publish.py)).
There is one `observation` row per product per run. Publishing compares a run with the last
published run of the same categories, in a single transaction. It records each product as
`new`, `changed` (with the fields), `gone` or `returned`. A failed fetch is never reported as `gone`.

```sql
-- Current state of every product (latest published observation)
SELECT retailer_product_id, name, price, was_price, published_at FROM product_current;

-- One product's history, with what changed in each run
SELECT r.published_at, c.change, c.changed_fields, o.price, o.was_price
FROM product_change c
JOIN product p ON p.id = c.product_id
JOIN scrape_run r ON r.id = c.run_id
LEFT JOIN observation o ON o.run_id = c.run_id AND o.product_id = c.product_id
WHERE p.retailer_product_id = '8904381514663'
ORDER BY r.published_at;
```

**Health** ([rules.py](src/bqscraper/health/rules.py)). Blocking checks:

- completeness
- image and category fill
- fill-rate drift against the last run
- type/format
- parsed price equals the displayed price
- unique offers
- discovery reconciliation against advertised totals
- observation coverage
- volume drift

Warnings (they never block): plausibility, unusual price-change or gone share, disagreement
between page sources, and source drift (values moving between JSON-LD, app state and CSS
compared with the last run).

A blocking failure can be expected, e.g. `fill_drift` after a parser fix corrects a field. Then
a person publishes with `publish --accept fill_drift`; the acceptance is recorded on the check.

**LLM** ([llm.py](src/bqscraper/health/llm.py), [parser_repair.py](src/bqscraper/parser_repair.py)).
- **Saved-page check.** One request compares parsed values and their source types with short
  excerpts from the saved product section and specifications table. The model reports one
  `match`, `mismatch` or `unclear` per sampled product. Code checks the quoted evidence against
  the excerpt. A match supports one field, not the whole product; missing evidence is unclear.
- **Title extraction.** The same request suggests brand, model number, size and pack quantity
  from the parsed title. Code checks the spans, requires a unit for size and a count for pack
  quantity, and flags a pack count that contradicts the specification table. Suggestions do
  not overwrite the parsed data.
- **Parser repair.** When a field breaks after a site change, `repair-parser` shows the model
  candidate DOM nodes from saved pages. It accepts only a safe selector that extracts exactly
  one valid value on every sampled page, and leaves it for human review.

Only the deterministic rules decide publication. LLM findings and their evidence are in
`health.json`, with a summary in `report.md`.

On the delivered run (gpt-6-luna, 20 products, 7,445 input / 3,519 output tokens), 17 page
checks matched. The 3 mismatches were all titles stating something the specification table
does not: "3 Pack" against pack quantity 1, "3 Pack" with no pack quantity, and a model code
with no model number. No price or name mismatch was found. Twenty products is a spot check, not
an accuracy measurement.

To check a saved run, set `OPENAI_API_KEY` in `.env` and use the run ID from the crawl:

```powershell
uv run --env-file .env bqscraper llm-check --run $run --model gpt-6-luna
uv run --env-file .env bqscraper report --run $run
```

## Development

```powershell
uv run ruff check . ; uv run ruff format --check . ; uv run python -m mypy ; uv run pytest
```

Tests make no network requests. Database tests need `TEST_DATABASE_URL` pointing at the local
Compose database and are skipped without it. Each test clones a fresh database from a migrated
template.

## Documentation

- [Operations](docs/ops.md): deployment, scheduling, monitoring, site-change detection, cost.
- [Scale and next steps](docs/scale.md): 1M+ listings, a second retailer, product matching.
- [Decisions](docs/decisions.md): why each library and design choice was made.
- [PDP research](docs/research/pdp-profile-2026-12.md): what the product pages contain.

The fuller first version (database task queue, per-origin rate limiter, record quarantine,
retention jobs) is preserved under the git tag `v1-full`. This version keeps the
crawl → gate → publish → history pipeline in about a third of the code (3,300 vs 9,000 lines) and
drops the parts that only pay off at scale; [scale.md](docs/scale.md) says when they come back.
