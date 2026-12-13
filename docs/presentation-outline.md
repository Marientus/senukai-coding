# Presentation outline (15–20 minutes)

1. **Task and result (2 min)** — B&Q, 3 categories, 2,509 products captured, 2,505 published,
   4 quarantined. Show `data/runs/<run-id>/report.md`.
2. **Capture (3 min)** — plain HTTP was refused (503); a polite visible browser with robots.txt,
   2 s pacing and stop-on-refusal. Raw pages archived in WARC so everything can be replayed.
3. **Parsing (2 min)** — Scrapling; JSON-LD first, then embedded app state, then CSS; each field
   records its source.
4. **Data model and history (3 min)** — product identity, versions, events (new, changed,
   not observed, returned). Demo on bathroom scales (132 products, ~8 min per cycle): the
   second cycle was rejected because one product page that 404'd in the first cycle made the
   baseline look corrupt. The gate failed closed; the bug was fixed with a regression test, and
   the next cycle passed all drift checks against the first.
5. **Data health (4 min)**
   - "Healthy" = fields needed for price comparison; brand optional because most marketplace
     listings have none (checked against the raw pages).
   - Per-record quarantine vs. whole-run checks; drift against the last run.
   - Price cross-check: the parsed price must match the price displayed on the same page. Works on
     the first run, with no baseline. Replaying the archive found 81 multi-seller pages (3.2%)
     where we reported the cheapest seller, not the featured seller shoppers see; switched to the
     featured seller (all sellers still stored) and the mismatch dropped to 0.
   - LLM audit: advisory. Show a title-derived size or model suggestion beside its source product;
     the quote can be verified without treating the suggestion as a fact. Mention the labelled
     check (unseen sample: 0 wrong, 1 missed with `gpt-6-luna`) and why code validates the output.
6. **Ops (2 min)** — Docker, daily job, monitoring, site-change detection, rough cost.
7. **Scale and matching (3 min)** — 1M+/day, second site adapter, barcode → model → title
   matching with review.
8. **What I would do next (1 min)** — containerised browser capture, scheduled daily run,
   matching prototype.
