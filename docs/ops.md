# Operations

The brief asks for: what to deploy and how, monitoring, detecting a broken scraper, and a rough
monthly cost. PostgreSQL and the replay/CLI runtime are containerised; live browser capture
runs locally. The browser image and scheduled deployment remain to be built.

## Deploy

- **PostgreSQL** container with a persistent volume (or a managed PostgreSQL service).
- **Scraper** image, run as a one-shot job once a day by a scheduler: a systemd timer or cron on
  a single VM, or Azure Container Apps Jobs / Kubernetes CronJob in a cloud.
- The browser capture needs a headed Chromium; in a container that means Xvfb (a virtual
  display). This is the one part not yet containerised.
- Secrets (`DATABASE_URL`, `OPENAI_API_KEY`) come from the environment / a secret store, never
  from the image.

Local run, as used for the delivered data:

```powershell
docker compose up -d db
uv run --env-file .env bqscraper migrate
uv run --env-file .env bqscraper crawl --replay data\raw\live-2500\pages.warc.gz
uv run --env-file .env bqscraper report --run $run --output data\runs
```

The delivered export was produced by replaying the saved `live-2500` WARC, which was captured
with the same visible-browser approach. A replay never contacts diy.com. A daily job is the same
`crawl` command without `--replay`.

## Schedule and monitor (design, not built)

- **Schedule:** the scheduler starts the job at a fixed time (e.g. daily 02:00). The job runs every
  category that is due, then exits. One instance at a time. A crashed run is never published;
  the next scheduled run starts fresh.
- **Signals (already recorded):** run status and error, every check with metric and threshold
  (`health_check`), per-category discovery evidence (`run_category`), the LLM review result,
  and the log.
- **Check:** a later scheduled step (e.g. 08:00) queries these and exits non-zero if anything is
  wrong. The non-zero exit is the alert hook for any scheduler or monitoring tool.
- **Alert on:** job failed or no publish in 24 h (dead-man's switch), gate rejected, site
  refused. LLM errors are a warning only.
- **Dashboard:** Grafana or Azure Monitor on the same queries: freshness, products per run,
  drift metrics over time.

## Detect that the site changed

A site redesign shows up as data, not as a crash:

- **Field fill drift:** fill of name, brand, EAN, price, was-price, image and category compared
  with the last published run (±10 pp).
- **Volume drift:** total successfully parsed products compared with the last published run
  of the same category scope (±20 %).
- **Discovery:** require terminal pagination and reconcile each category's unique discovered IDs
  against its advertised total (98–102%). The report shows the ratio and how many tiles the
  listing repeated across pages, because reaching the final page alone does not prove every
  advertised product was found.
- **Parser fallbacks (`source_drift`, warning):** each field records where it came from (JSON-LD,
  app state, CSS). A share moving more than 5 pp from the last run means the page structure
  moved, even when fill rates stay flat because a fallback caught it.
- **Completeness / format** checks reject the run outright.

Because raw pages are archived, a parser fix is applied by replaying the saved WARC
(`crawl --replay`) into a new run instead of re-crawling. A fix that changes a field's fill rate
by more than 10 pp fails `fill_drift`. After checking the diff, publish with
`publish --run $run --accept fill_drift`; the acceptance is stored on the check and shown in the
report. The was-price fix (run ed977a46) went through this path: 315 was-prices corrected,
drift 12.31 pp.

`repair-parser` proposes a CSS selector for a suspected extraction failure. It reads the run's
pages from its WARC by offset. On a healthy run, `--check-known` compares the selector's
matches with the values already stored. Review the output before changing the parser and
replaying.

`llm-check --run $run --model gpt-6-luna` compares 20 products with the saved pages (up to 10
the parser flagged, the rest random); run `report` again to export the findings. To include the
check in a crawl, pass `--llm-model gpt-6-luna`. Review suspected mismatches before changing the
parser. One check used about 7.4k input and 3.5k output tokens.

## Rough monthly cost (daily run, ~2,500 products)

Measured: a crawl of 2,618 pages took about 150 minutes (≈3.4 s per page with the 1 s delay), and
the WARC is 305 MB per run.

| Item | Basis | Rough cost |
|---|---|---|
| Scraper on Azure Container Apps Jobs | 2 vCPU / 4 GiB × 150 min/day at $0.000034 per vCPU-s and $0.000004 per GiB-s | ~€20 (less after the monthly free grant) |
| Azure Database for PostgreSQL Flexible, B1MS | €0.0181/h × 730 h, plus 32 GB storage at €0.1248/GB-month | ~€17 |
| Raw pages in Blob Storage (cool tier) | ~10 GB/month added | < €1 |
| LLM check | 30 checks: 223,350 input / 105,570 output tokens at the measured usage | model-dependent |
| **Total** | | **~€40 + LLM usage** |

For model rates per million tokens, monthly LLM cost is
`0.22335 × input rate + 0.10557 × output rate`, in the rates' currency.
This excludes extra reviews and parser-repair requests.

On a single VM running Docker the scraper and database share one machine (~€20–70). These are
budget estimates, not measured cloud bills; check the Azure calculator and model pricing before
committing. Raw storage grows with retained history.

## When something goes wrong

| Event | What happens |
|---|---|
| Site refuses (403/429/503) | Run stops, refusal recorded, nothing retried automatically |
| Gate fails | Run stays staged; last published data stays current. A reviewed, expected failure can be published with `--accept` |
| Crash mid-run | Run is never published; the next run starts fresh |
| Parser bug | Fix and replay the saved WARC into a new run; history is never edited |
| LLM unavailable | Review recorded as `error`; publishing is unaffected |
