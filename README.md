# B&Q product data pipeline

A Python 3.12 and PostgreSQL exercise for parsing product observations, recording run history,
checking data quality, and publishing accepted snapshots. The code is designed for fixture-backed,
offline development and a deliberately controlled data source.

## Plain-HTTP crawler (scalable worker design, not used for the delivered data)

`bqscraper run` crawls a category with Scrapling's HTTP fetcher, the robots policy, a
PostgreSQL task queue and a shared per-origin rate limiter. This is the stateless-worker design
that [docs/scale.md](docs/scale.md) builds on. Supply bare category URLs ending in `.cat`:

```sh
docker compose run --rm scraper run \
  --category "https://www.diy.com/electrical-security/security-safety/security-cameras.cat"
```

The default minimum delay is one second and can be increased with `--request-delay`. A refusal
(403, 429, 503, or a challenge) is recorded and stops that run; there is no automatic retry,
stealth, or proxy fallback. B&Q answered these plain HTTP requests with 503, so the delivered
data was captured with the separate browser-based loop below. This command evaluates the rule
gate but does not publish automatically.

## Continuous Write-Audit-Publish loop

`scripts/wap_loop.py` cycles through the categories in `scripts/wap_categories.txt`. Each cycle
takes the category at the front of the queue and runs one pipeline with separate stages:

1. **Write**: walk every listing page and capture every product page into a new WARC under
   `data/raw/wap/<category>/<timestamp>/`. This uses a visible, paced browser that honours
   robots.txt. The capture is then replayed offline into PostgreSQL staging.
2. **Audit**: run the deterministic rule gate, then the optional advisory LLM audit.
3. **Publish**: publish only if the gate passed. Rejected runs stay staged.

After the cycle, the category moves to the back of the queue.

```powershell
uv run python scripts\wap_loop.py                            # runs until Ctrl+C
uv run python scripts\wap_loop.py --audit-model gpt-6-luna   # with the advisory LLM audit
uv run python scripts\wap_loop.py --once                     # a single cycle
```

- **Scope:** each category is its own run scope. Its next visit compares against its last
  published run for drift, history, and "no longer observed" events.
- **Revisits and stopping:** a category is not revisited within `--min-revisit-hours`
  (default 24); when every category is fresh, the loop sleeps. Any refusal stops the loop.
- **Logs and state:** progress is logged live to the console and `data/raw/wap/wap.log`. Stage
  checkpoints live in `data/raw/wap/state.json`, so a restart resumes the interrupted stage.
- **Disk:** raw WARC captures accumulate under `data/raw/wap/` and are not pruned
  automatically.

### Record quality and quarantine

The live-profile importer and WAP loop normalize source data before hashing and staging:
only identical JSON-LD offers are deduplicated, and invalid EAN/GTIN values become null rather
than being guessed or corrected. Raw HTML stays archived; normalization reasons and original
invalid barcode values are stored in `run_product.error.extraction_issues`.

Records still failing completeness, format, plausibility, price-display agreement, or offer-key
uniqueness checks are stored in `quarantined_product` with reasons. Parse/validation failures are
quarantined too.
Publishing excludes these records, preserves their previous good version and freshness, and
does not treat a quarantined product as absent from its category. A later successful publication
in the same scope resolves its older quarantine entries.

Brand, barcode, model/MPN, and pack quantity are optional. The parser checks GTIN against both
JSON-LD and embedded product data when available. It exports labelled model, manufacturer part
number (MPN), and pack quantity under product `attributes`, preserving suffixes such as `-UK`
without inferring a region. Conflicting identifiers are left unset; `source_consistency` reports
disagreements without blocking otherwise usable offers.

Whole-run checks still operate on the capture, and healthy products must cover at least the existing **97%
observation-coverage minimum**; this is a project policy, not an industry-standard quarantine
percentage. A rejected run stays staged even if individual records are healthy.

Re-import a saved capture offline after changing the parser (this creates a new run and applies
pending migrations; the old rejected run is not rewritten):

```powershell
.\scripts\import_and_audit.ps1 -ProfileDir data\raw\live-2500
```

The lower-level `health` command retains its original strict behavior unless
`--quarantine-records` is supplied. It only evaluates collected runs, not frozen rejected runs.

The offline replay of `data/raw/live-2500` stored 2,509 products. The revised gate accepted the
run; 2,505 products were published and four were quarantined for completeness. Invalid source
barcodes were preserved as audit issues, exact duplicate offers were removed, and format and
offer-uniqueness checks passed. Promotion quality reported a non-blocking warning. Brand fill is
no longer a blocking health requirement.

The committed export is a historical snapshot from before confirmed sold-out offers were accepted
as availability-only observations. Its four quarantined products had explicit sold-out offers but
no price or seller, so their unavailability was not published. The current gate accepts that
specific, evidenced state without inventing a price or seller; earlier published exports remain
unchanged.

## Local setup

Install Docker Desktop and start its Linux container engine. Copy `.env.example` to `.env`, replace
the example password, and ensure the local `DATABASE_URL` / `TEST_DATABASE_URL` and container
`CONTAINER_DATABASE_URL` use the same credentials and database. Do not commit `.env`.

```sh
docker compose up -d db
docker compose run --rm scraper migrate
docker compose run --rm scraper --help
```

The `scraper` container is a one-shot job in the `job` profile. The CLI provides live collection,
migrations, health evaluation, a bounded advisory OpenAI audit, publication, exports, origin
refusal management, retention, and offline reparse.

An LLM audit requires a frozen run and sends at most 20 selected product observations plus one
aggregate summary to OpenAI. The Responses API request disables response storage, but the selected
fields are still sent to OpenAI. Set `OPENAI_API_KEY` in the host process environment and
explicitly forward it for this one container command:

```sh
docker compose run --rm -e OPENAI_API_KEY scraper llm-audit --run <accepted-run-uuid> --model <model-id>
```

The same request extracts **title-derived suggestions** for the sampled products: brand, model
number, size and pack quantity. For example, `Acme MX-2 brackets, 25 mm (Pack of 4)` can yield
`{"brand":"Acme","model_number":"MX-2","size":"25 mm","pack_quantity":"Pack of 4"}`.
The model should abstain when a title is ambiguous (e.g. "compatible with Acme" does not name
the maker). An accepted value must be a whole-word span of that product's title (case-insensitive;
the title's own text is exported). A size also needs a number and a unit, and a pack quantity
needs a count. Anything else is stored as `rejected_title_suggestions`:
`{field: {value, reason}}`, with reason `not_verbatim_title_span`, `size_without_unit` or
`pack_without_count`. These checks verify wording and type, **not** that the model classified the
value correctly. The scraped brand is sent as `listing_brand` because on marketplace listings it
can name the seller; the model reads the maker from the title.

Recommended model: `gpt-6-luna`. OpenAI lists `gpt-4o-mini` and `gpt-4.1-mini` as deprecated
(shutdown 14 Jan 2027). Its reasoning tokens count toward `max_output_tokens`, hence the 25k cap
(OpenAI's suggested starting reserve). A small hand-labelled check (one labeller, 20 products per
sample, prompt `llm-audit-v7`):

| Sample | Model | Wrong | Missed |
|---|---|---|---|
| Unseen gripper-rods run | `gpt-6-luna` | 0 | 1 |
| Unseen gripper-rods run | `gpt-4.1-mini` | 1 | 0 |
| Security/cables (used for prompt tuning) | `gpt-6-luna` | 0 | 0 |
| Security/cables, first prompt (`v3`) | `gpt-4o-mini` | 0 | 16 |

This is demo evidence, not a benchmark. Known limits: a count × length (`5 x 50m`) looks the
same as a dimension (`100 x 150cm`), and suggestions are exported only when the whole audit
completed.

After publication, run `bqscraper report --run <run-uuid> --output <directory>`. If the latest
audit completed, sampled published records in `products.jsonl` carry `llm_title_suggestions`
alongside the source `product`, not inside it. An empty object means no suggestion was accepted;
an absent key means no enrichment is exported for that record. `health.json` records the model,
prompt version and any rejected fields. No extra API call, change to product history or automatic
match is involved. The committed historical export predates this feature.

If a finished run shows a missing product name or price, ask the LLM for a CSS selector using
the saved pages. For a demo on the published historical run, use `--check-known` to compare
the selector's results against saved prices:

```powershell
$run = 'd80f00a2-110b-470d-908d-c885372d3293'
uv run --env-file .env bqscraper repair-parser --run $run --field price --model gpt-6-luna --archive-root data\raw\profile-run --check-known
```

Omit `--check-known` to look for possible extraction failures instead; a sold-out product
with no price does not count. Use the archive root from the original import or crawl. The command
sends selected page snippets to OpenAI and tests the suggestion locally on up to five archived
pages. It never edits parser code or publishes. Review the matches and add a regression fixture
before adopting a selector.

The audit is advisory and never changes the rule gate. A model suspicion that rests only on a
was-price the rules already validate (shown promotion, was-price above price, discount within the
90% plausibility limit, no rule warning) is recorded as `passed` with
`rule_override: rule_validated_discount`; the model's original verdict stays in the details.
Summary findings carry their own `ok`/`suspect` verdict, and a first-run "all products are new"
suspicion is likewise overridden. The committed run contains one real-provider smoke audit
(prompt `llm-audit-v1`, before these overrides) that produced a false-positive discount warning.
This is not a labelled accuracy evaluation, so do not treat the findings as validated detection
quality.
The command returns a nonzero exit code unless the audit completes. Do not put credentials in
tracked files or paste them into chat.

## Development checks

With Python 3.12 and the development dependencies installed:

```sh
uv run ruff check .
uv run ruff format --check .
uv run python -m mypy
uv run pytest
```

PostgreSQL integration tests use `TEST_DATABASE_URL` and require the local Compose database. Tests
use fixtures and do not make network requests.

## Documentation

- [Architecture](docs/architecture.md) — components, data flow, and transaction boundaries.
- [Operations](docs/ops.md) — local commands, failure response, and recovery guidance.
- [Schema](docs/schema.md) — principal PostgreSQL entities and published read views.
- [Scale](docs/scale.md) — capacity assumptions and measured upgrade path.
- [Presentation outline](docs/presentation-outline.md) — short exercise walkthrough.
- [Development conventions](docs/dev/conventions.md) — coding, test, and workflow rules.

The delivered run covers three categories and 2,509 captured products, but its advertised-total
reconciliation is 99.64%; it does not prove complete catalogue coverage. Full-catalogue collection,
restore verification, and a labelled LLM accuracy evaluation remain future work.
