# Decisions

Each choice is the simplest one that meets the brief. The alternatives below were rejected for
a stated reason.

## Libraries (7 runtime dependencies)

| Library | Why it is needed | Rejected alternative |
| --- | --- | --- |
| `scrapling` | Required by the brief. Its `Selector` parses every page, and `FetcherSession` is the honest HTTP fetcher. | BeautifulSoup/lxml directly: the brief asks for Scrapling. |
| `playwright` | Plain HTTP probes received 503; unmodified Chrome captured the delivered pages. | Scrapling 0.5.x removed its plain Playwright backend; its browser backend uses Patchright stealth patches, which we avoid. |
| `warcio` | WARC (ISO 28500) is the web-archiving standard for raw responses; any run can be replayed. | Loose HTML files: no status, headers or capture time. |
| `protego` | robots.txt parser used by Scrapy, incl. wildcards and `Crawl-delay`. | `urllib.robotparser`: no wildcard support. |
| `psycopg` | The standard PostgreSQL driver for Python; plain parameterised SQL. | An ORM: more code and concepts than seven tables need. |
| `pydantic` | Validates parsed products and defines the LLM's structured-output schema. | Hand-written validation: more code, weaker guarantees. |
| `openai` | Official SDK; `responses.parse` returns schema-validated output. | Raw HTTP: re-implementing retries, typing and parsing. |

Dev only: `pytest`, `ruff` (lint and format), `mypy`.

The [Scrapling 0.5 migration guide](https://github.com/D4Vinci/Scrapling/blob/main/docs/migrating-to-v0.5.md)
documents the removal of `DynamicFetcher` and `DynamicSession`; neither exists in the pinned
0.5.3 version. Scrapling still parses the pages and provides the optional HTTP fetcher.
Using a browser or observing robots.txt does not itself establish permission to scrape.

## Design

- **PostgreSQL, one schema file.** Atomic publication, constraints, JSONB for variable offers.
  Every statement in [schema.sql](../src/bqscraper/schema.sql) is idempotent, so `migrate` is
  safe to rerun. A migration tool (Alembic) becomes worth it once the schema changes in
  production.
- **One observation row per product per run.** The same table is both staging and history. A
  run becomes visible only when its status is `published`, so readers never see half a run.
- **Write → Audit → Publish.** Raw pages are written first, the rule gate decides, and
  publishing is one transaction. This is the Write-Audit-Publish pattern used for data
  pipelines.
- **Sequential crawler.** At about 2,500 pages and a polite ≥1 s delay, concurrency buys
  nothing; the site's tolerance is the limit. [scale.md](scale.md) describes the queue-based
  design for 1M+ pages. That design was built in `v1-full` and removed here as unnecessary at
  this size.
- **Stop on the first refusal.** We don't retry, rotate or use stealth. If the site says no, the
  run fails and a person decides.
- **Rules block, the LLM assists.** Rules are cheap, deterministic and testable, so they decide
  publication. The LLM compares parsed values with short excerpts from saved pages and reads
  attributes from titles in the same request. Code checks that evidence quotes exist, not that
  the model interpreted them correctly. Unlike the parsed-values-only audit in `v1-full`, this
  can surface a discrepancy between the extraction and the archived page.
- **Thresholds are project policy.** 99% completeness, ±10 pp fill drift and ±20% volume drift
  were chosen for this site, not taken from a standard. A person can publish over a blocking
  failure with `--accept`, which is recorded; this is how the was-price parser fix shipped.
- **No adaptive selectors.** Scrapling can relocate a moved element automatically. It is not
  used: a silently relocated selector is exactly the failure the gate should see. Fields fall
  back between JSON-LD, app state and CSS instead, each records its source, and `source_drift`
  warns when the mix shifts.
