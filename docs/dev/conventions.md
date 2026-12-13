# Development conventions

Every contributor (human or agent) follows these rules. A feature brief may add rules, never relax them.

## Code
* Python 3.12, `src/` layout, package `bqscraper`.
* Type hints on all functions; mypy (strict on untyped defs) must pass.
* Small, pure functions where possible; no global mutable state.
* Money is `decimal.Decimal`, never `float`. Parse JSON with `json.loads(..., parse_float=Decimal)`.
* Times are timezone-aware UTC: `datetime.now(UTC)`.
* Library code logs with `logging`; never `print` (the CLI may print results).
* Workers check robots policy before fetching and commit parsed response data, discovered
  tasks, and lease outcomes in one fenced transaction.
* Coordinators hold a per-retailer advisory lock and advance its generation; worker writes must
  match the retailer's current generation as well as their lease token.
* Health gates evaluate only a current, collected run in a repeatable-read transaction; check
  results and the accepted/rejected run transition commit atomically. Missing required checks and
  blocking failures reject the run. Baseline-dependent checks record first-run applicability
  explicitly, and default thresholds are provisional rather than universal standards.
* LLM audits run only on frozen runs, send bounded samples and aggregate summaries, and require
  cited evidence to match supplied fields. LLM findings are always non-blocking; skipped,
  refused, incomplete, and failed audits remain explicit and never replace the rule gate.
* Published-run exports read one repeatable-read snapshot. Money is serialized as decimal strings,
  and missing or incomplete LLM audits are labeled `NOT AUDITED`.
* Publication serializes on the retailer row and atomically writes versions, current state,
  membership/events, ledger version pointers, and the published-run pointer. Only a passing gate
  can publish; an accepted frozen run may be adopted by a newer coordinator generation for crash
  recovery. Failed observations resolve to existing versions without advancing freshness.
* SQL lives in `.sql` files or module-level constants and is always parameterised. No ORM.

## Tests
* `tests/unit` — pure, fast, no I/O beyond reading fixtures.
* `tests/db` — marked `@pytest.mark.db`, need the Docker Postgres (`docker compose up -d db`).
* `tests/pipeline` — marked `@pytest.mark.pipeline`, end-to-end against fixtures.
* No network access in any test. Saved pages live in `tests/fixtures/`.
* PostgreSQL tests use `TEST_DATABASE_URL`; they skip when it is unset and clone a fresh
  database from a migrated template for each test.
* Test-driven: write the tests from the brief first, run them and confirm they fail for the right
  reason, then implement.

## Commands
```
uv run pytest                 # all tests
uv run pytest tests/unit      # one layer
uv run ruff check .
uv run ruff format --check .
uv run python -m mypy         # module form: works where app-control policies block mypy.exe
docker compose up -d db       # local Postgres on 127.0.0.1:54329
```

For the one-shot container, create `.env` from `.env.example` if needed, set a private database
password, and set `CONTAINER_DATABASE_URL` to a URL using the Compose service host `db`. The
container receives only the database URL, not every variable in `.env`. Then run
`docker compose run --rm scraper --help`; the `scraper` service is in the `job` profile and does not
start during a normal `docker compose up`.

The CLI reads `DATABASE_URL` from the process environment or accepts `--database-url` after a
subcommand. `bqscraper llm-audit --run <uuid> --model <model-id>` additionally requires
`OPENAI_API_KEY`; it sends at most 20 selected product observations and an aggregate summary to
OpenAI. Operational commands include `bqscraper migrate`, `bqscraper health --run <uuid>`,
`bqscraper publish --run <uuid>`, `bqscraper report --run <uuid>`, and
`bqscraper origin clear --origin <origin> --cleared-by <operator>`. Run `bqscraper retention` as a
scheduled job to prune bounded batches of expired evidence and unreferenced archive files.
`bqscraper reparse --source-run <uuid>` creates and gates a new run from that published run's
retained product captures; it makes no network requests and fails closed if required captures are
missing or represent access refusals. Crawling is exercised with fixture fetchers in tests; no
command bypasses an origin refusal.

## Workflow per feature
1. Read only the files listed in the feature brief.
2. Tests first (red), then implement (green), then refactor with ruff and mypy clean.
3. Stay inside the brief's scope; note anything else as a follow-up instead of doing it.
4. One commit per feature: `feat(Fxx): <summary>`.
