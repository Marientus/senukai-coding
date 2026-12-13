# Architecture

One Python package, one PostgreSQL database, run as Docker containers. Each stage is a plain
function; PostgreSQL holds the queue, the evidence and the published history.

PostgreSQL is the single persistence choice because the prototype needs atomic publication,
relational constraints, historical queries, and JSONB for variable seller offers. Reusing it for
the task queue avoids introducing and operating a separate broker; the trade-off is that crawl
throughput and database capacity are coupled.

```mermaid
flowchart LR
    Cat["Category URLs"] --> Cap["Capture<br/>(browser, paced, robots.txt)"]
    Cap --> WARC["Raw pages<br/>(WARC archive)"]
    WARC --> Parse["Parse<br/>(Scrapling: JSON-LD → app state → CSS)"]
    Parse --> Stage["Staging tables"]
    Stage --> Gate["Rule gate<br/>(blocking)"]
    Gate --> LLM["LLM audit<br/>(advisory)"]
    Gate -->|passed| Pub["Publish<br/>(one transaction)"]
    Gate -->|record fails| Q["Quarantine"]
    Pub --> Hist["History: versions + events"]
```

## Write → Audit → Publish

1. **Write.** Walk every listing page of a category, then capture every product page. Raw HTML
   is saved to a WARC file before anything is parsed, so any run can be re-parsed later without
   touching the site.
2. **Audit.** Deterministic rules decide what can publish.
   - Per product: required fields, formats, plausible values, unique offers, and agreement
     between the parsed price and the price displayed on the page. Quarantine mode can hold
     back individual failures rather than rejecting the whole run.
   - Per run: discovery complete, coverage, field fill, drift against the last published run.
     The price-display check needs no baseline. Without quarantine mode, more than 1% of
     products disagreeing with their displayed price blocks publication. With quarantine mode,
     mismatched records are excluded and the healthy-coverage threshold applies.
   - When comparable page sources are present, `source_consistency` reports disagreements in
     title, brand, barcode, labelled model/MPN, pack quantity, and displayed was-price. It warns
     rather than blocking; the retailer can legitimately format titles or show discounts
     differently across page sources.
   - LLM: reviews a sample of 20 products and run statistics; every finding must quote the data.
     Suspicions the rules already disprove (a valid discount, "all new" on a first run) are
     recorded as passed with the override reason, not as warnings.
     The same product response suggests brand, model number, size and pack quantity from the
     title. Code accepts a value only if it is a whole-word span of the title and has the right
     shape (a size has a unit, a pack has a count); rejected values are kept with the reason.
     Suggestions live in the audit details, never in the scraped product version.
   - On parser drift, `repair-parser` asks the LLM for a CSS selector and tests it on archived
     pages. It returns candidate values for human review; it never edits parser code or publishes
     model output.
3. **Publish.** Only a run that passed the gate is published, in one transaction. Readers never
   see a half-written run; a rejected run stays staged for inspection.

## Why the capture uses a browser

Plain HTTP requests (Scrapling `FetcherSession`) to diy.com got HTTP 503. Capture therefore uses
a visible Playwright browser with its normal user agent, a 2-second delay, robots.txt checks and
a hard stop on the first refusal in the WAP loop. The standalone `live_profile.py crawl` command
defaults to three refusal cooldowns; pass `--max-cooldowns 0` for immediate stop. No proxies,
stealth or identity rotation. Parsing is the same Scrapling code either way.

Listing pagination reaching its terminal page is not proof that the advertised total was fully
discovered. The rule gate separately reconciles unique discovered IDs against each advertised
total and currently accepts a 98–102% range; the run export shows both counts and the ratio.

## Healthy data

A priceable product is healthy when it has the fields needed to compare prices: name, product ID,
price and currency, availability, seller, URL; and its values are valid (GBP, valid GTIN if
present, diy.com URLs, unique offers). A confirmed sold-out product is also a complete availability
observation when all captured offers are explicitly out of stock; its missing price and seller
remain unknown. Brand, GTIN, and labelled model/MPN and pack quantity are optional. GTIN check
digits and agreement within a B&Q page do not prove a cross-retailer match. Conflicting GTIN,
model, MPN, or pack values are not exposed as normalized matching attributes.

## History

Products have a stable identity; each content change creates a new version. Events record
`new`, `changed` (with the changed fields), `not_observed` (gone) and `returned`. A failed
fetch or quarantined record never counts as "gone".
