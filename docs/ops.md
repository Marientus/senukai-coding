# Operations

The brief asks for: what to deploy and how, monitoring, detecting a broken scraper, and a rough
monthly cost. No cloud access was available, so everything runs in Docker and the same images
would move to any cloud.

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
.\scripts\import_and_audit.ps1 -ProfileDir data\raw\live-2500 -AuditModel gpt-6-luna
uv run bqscraper publish --run <accepted-run-uuid>
uv run bqscraper report --run <published-run-uuid> --output data\runs
```

The delivered export was produced by replaying the saved `live-2500` WARC, not by the WAP
scheduled-category loop. The offline import/audit step never contacts diy.com; publication is a
separate command after the rule gate accepts the run.

## Schedule and monitor (design, not built)

- **Schedule:** the scheduler starts the job at a fixed time (e.g. daily 02:00). The job runs every
  category that is due, then exits. One instance at a time; a crashed run resumes next time.
- **Signals (already recorded):** run status, every gate check with metric and threshold,
  quarantine reasons, LLM audit result, site refusals, and the live log.
- **Check:** a later scheduled step (e.g. 08:00) queries these and exits non-zero if anything is
  wrong. The non-zero exit is the alert hook for any scheduler or monitoring tool.
- **Alert on:** job failed or no publish in 24 h (dead-man's switch), gate rejected, site
  refused, quarantine share rising. LLM audit incomplete is a warning only.
- **Dashboard:** Grafana or Azure Monitor on the same queries: freshness, products per run,
  quarantine %, drift metrics over time.

## Detect that the site changed

A site redesign shows up as data, not as a crash:

- **Field fill drift:** image/category fill compared with the last published run (±10 pp).
- **Volume drift:** product count per category compared with the last run (±20 %).
- **Discovery:** require terminal pagination and reconcile each category's unique discovered IDs
  against its advertised total. The current gate accepts 98–102%; show the actual ratios because
  reaching the final page alone does not prove every advertised product was found.
- **Parser fallbacks:** each field records where it came from (JSON-LD, app state, CSS); a jump
  in fallback use means the page structure moved.
- **Completeness / format** checks reject the run outright.

Because raw pages are archived, a parser fix is re-run on saved pages (`import_and_audit.ps1`)
instead of re-crawling.

`repair-parser` proposes a CSS selector for a suspected extraction failure. For a healthy run,
`--check-known` compares its matches with retained staging values. Pass the same `--archive-root`
as the import or crawl (`--object-root` for the WAP loop). Review the output before changing
and replaying the parser.

## Rough monthly cost (daily run, ~2,500 products)

| Item | Basis | Rough cost |
|---|---|---|
| One small VM (2 vCPU, 8 GB) running Docker | list price, varies by provider | ~€20–70 |
| Disk for raw pages | measured 305 MB per 2,509 pages → ~10 GB/month | < €1 |
| LLM audit | measured ~3.6k input + ~4k output tokens per audit, gpt-6-luna ($0.10 / $0.50 per 1M) | < €0.10 |
| **Total** | | **~€25–75** |

The VM dominates. Managed PostgreSQL would add roughly the same again. Prices are indicative;
check the provider's calculator before committing.

## When something goes wrong

| Event | What happens |
|---|---|
| Site refuses (403/429/503) | Run stops, refusal recorded, nothing retried automatically |
| Gate fails | Run stays staged; last published data stays current |
| Some records bad | Those records are quarantined, the rest publishes |
| Crash mid-run | Restart resumes from the saved stage |
| Parser bug | Fix and replay the saved WARC into a new run; history is never edited |
| LLM unavailable | Audit marked incomplete; publishing is unaffected |
