# Product page profile — diy.com, December 2026

**Sample:** 100 product-page URLs drawn at random (seed `20261212`) from the 5,775 unique
diy.com product URLs in the Common Crawl index `CC-MAIN-2026-47`; fetched on 2026-12-12 with
`scripts/live_profile.py` (headed Chrome, HTML document only, robots.txt obeyed; the script
is kept in the `v1-full` tag, not in the simplified tree).
**Result:** 99 `ok`, 1 `not_found` (delisted). Raw responses: `data/raw/live-profile/pages.warc.gz`
(not in git). Ten representative pages are frozen as test fixtures (`tests/fixtures/manifest.json`,
source `live_profile`). Sample size gives roughly ±10 percentage points on the shares below.

## 1. Two structured sources on every page

| Source | Where | Coverage |
|---|---|---|
| schema.org JSON-LD | `<script type="application/ld+json">` blocks: `Product`, `BreadcrumbList`, `Organization`, `WebSite` | Product on 99/99; JSON always valid |
| React Router state | `window.__reactRouterContext.streamController.enqueue("…")` — **turbo-stream v2** serialisation (flat array, objects as `{"_<keyIndex>": <valueIndex>}`, negative sentinels, typed arrays such as `["D", iso]`) | 99/99, single chunk; product data at `loaderData["routes/pdp"].product.attributes` |

The turbo-stream payload must be decoded according to its specification (React Router vendors it
as `vendor/turbo-stream-v2/unflatten.ts`); reading neighbouring tokens with regular expressions is
wrong because keys and values are stored by index, not side by side.

## 2. JSON-LD Product

| Field | Present | Note |
|---|---|---|
| `name`, `description`, `url`, `image`, `category`, `additionalProperty` | 99 | |
| `gtin13` | 99 | **6 fail the GS1 check digit**; 1 is an 8-digit GTIN in the `gtin13` field |
| `brand` | 81 | |
| `sku` / `@id` | 5 | |
| `aggregateRating` | 1 | |

**Product identity:** the URL id (`…/<id>_BQ.prd`) equals `gtin13` on most pages but not all
(`1725375` → GTIN `3663602992271`; `34149` → GTIN-8 `03889978`). The product key is therefore the
URL id; GTIN is an attribute, and an invalid GTIN is a data-health finding, never a rejection.

**Offers** — three shapes: a list of `Offer` (84), a single `Offer` (7), `AggregateOffer` wrapping
an `offers` list (8). Each `Offer` is one **seller × channel**:

| `description` (channel) | `availableDeliveryMethod` | Count |
|---|---|---|
| Click and Collect | OnSitePickup | 104 |
| In-Store Purchase | OnSitePickup | 104 |
| Home Delivery | ParcelService | 104 |
| (none) | (none) | 7 — the `SoldOut` single offers |

* Availability values: `InStock` 133, `OutOfStock` 179, `SoldOut` 7.
* `price` is a string (`"26"`, `"17.98"`); currency always GBP; condition always New.
* The 7 `SoldOut` offers carry **no price and no seller**.
* Sellers per product: 1 (93), 2 (3), 3 (2), 4 (1). `AggregateOffer.lowPrice` belongs to one
  seller only and `offerCount` counts sellers, not offers.
* First-party pages show the seller either as `B&Q` or **omit `seller`** entirely.

## 3. React Router state (`product.attributes`)

* `offers` lists **marketplace offers only** (0 offers on 16 pages: 9 available first-party B&Q,
  1 discontinued, 6 `NotForSale`). First-party price is in `pricing.currentPrice.amountIncTax`
  (with ex-VAT amount and VAT rate).
* Marketplace offer pricing fields (95 offers): `price` 95, `originPrice` 94, `discountPrice` 28,
  `discountStartDate` 19, `discountEndDate` 21, `wasPrice` 1, `wasWasPrice` 1.

| Marketplace discount state | Offers | Meaning |
|---|---|---|
| no `discountPrice` | 67 | regular price |
| `discountPrice` with an **expired** window | 18 | `price == originPrice`; not on sale |
| `discountPrice` with an active window, `originPrice > price` | 10 | `originPrice` is not shown as a was-price (see the correction below) |

  A discount is current only if the observation time is inside
  `[discountStartDate, discountEndDate]` (missing bound = open).
* First-party pricing: `pricing.wasPrice` and `pricing.saving` appear on 2/93 pages.
* Promotion labels: `promotion` (basket-level text, e.g. "Spend more, save more…", 4 pages),
  `merchandisingTag(s)` (e.g. "New", "Free Next Day Delivery", 33 pages); `promotions` is `[]`
  or `null` everywhere in the sample.
* Also present: `productStatus` (`Available`, `NotForSale`, `Discontinued`), `purchasable`,
  `sellerName`/`sellerId`, `categoryIds`/`categoryNames`/`breadcrumbList`, `ean`.

## 4. Decisions taken from this profile

1. Product key = URL id; GTIN stored with a validity flag (data-health rule, not a parser error).
2. JSON-LD is the primary source for identity, offers (seller × channel) and availability.
3. Turbo-stream state is decoded with a spec-faithful decoder and is the source for: first-party
   price and was-price, marketplace discount windows, promotion labels and product status.
4. Was-price rule: first party → `pricing.wasPrice`; marketplace → `originPrice` only when a
   discount window is active at observation time and `originPrice > price`.
   **Corrected 2026-12-13 (parser 0.2.0):** checked against the 2,509 archived pages, this rule
   produced a was-price on 309 pages that show none and the wrong amount on 6 more. The page does
   not show `originPrice` as a was-price. The parser now takes marketplace was-price from the
   offer's `wasPrice`, and the displayed `was-price` element wins over structured data. After a replay,
   the stored was-price matches the page on all 2,509 pages (run ed977a46).
5. A missing price is allowed (sold-out / not-for-sale); it is recorded, never defaulted to zero.
6. Cookie banner, scripts and API calls are not needed: all of the above is in the server HTML.

## 5. Normalized offer policy (F05)

* Keep each JSON-LD seller × channel row. Hydration enriches a matching seller's ID, offer ID and
  marketplace pricing; it does not collapse channel rows. A missing store is recorded as `none`,
  separate from a known branch code. Aggregate `lowPrice` is never assigned to an offer.
* Primary-offer policy v2 first narrows offers to the page's featured seller (hydration
  `sellerName`), because that is the price a shopper sees; other sellers remain in `offers`. It then
  selects a home-delivery offer when present; otherwise an available offer, then the full stable
  offer ordering. Within the selected set, prefer known available status, then the lowest priced
  offer, then its stable offer key. v1 skipped the featured-seller step; replaying the
  2,509-page archive showed 81 multi-seller pages (3.2%) where v1's cheapest seller differed from
  the displayed price, and 0 under v2.
* The parser cross-checks the structured price against the displayed `product-price` element and
  records `price_display_mismatch`; the blocking `price_display` gate check fails above 1%.
* Product availability is `true` when any offer is in stock/limited/preorder, `false` only when all
  offer states are known negative, and `null` when the evidence is incomplete. A missing price on a
  sold-out offer remains `null`, not zero.
* First-party prices come from JSON-LD, falling back to `pricing.currentPrice.amountIncTax` only
  when absent. First-party was-price comes from `pricing.wasPrice.amountIncTax`. Marketplace
  was-price comes from the offer's `wasPrice` (see the correction to rule 4; the earlier
  `originPrice`-in-window rule was wrong).
* `promotion` and merchandising tag text are preserved as labels. No visible label is `no_promo`
  only when the relevant hydration keys were present; otherwise the state remains `unknown`.

## 6. Canonical content hash (F06)

* Hash normalized product fields and sorted normalized offers as UTF-8 canonical JSON with
  SHA-256. Decimal values are rendered exactly as strings with insignificant trailing zeroes
  removed; floats are never used.
* Include the schema version in the hashed payload and record the same version with persisted
  observations. A schema change deliberately changes hashes and is not a product-content change.
* Exclude the page URL, extraction issues and field-source metadata: product identity is the
  retailer product ID, while URLs and provenance can change without product content changing.
  `ProductRecord` has no observation timestamp; scrape-time metadata stays outside this function.
* Include promotion state and verified labels. `unknown` is distinct from confirmed `no_promo`,
  so missing evidence is never represented as a confirmed promotion end.

## 7. Product-page assembly (F07)

* Keep JSON-LD as the source for product identity, descriptions, brand, EAN, categories, images,
  attributes and seller-by-channel offers. Merge hydration pricing, availability and promotions
  through the F05 offer normalizer.
* The request URL supplies the product ID first (`/<digits>_BQ.prd`); the JSON-LD product URL is a
  fallback. Both use the same URL policy as crawl discovery.
* CSS is a scoped fallback only: `h1[data-testid="product-name"]` for name,
  `[data-testid="product-price"]` for current price and `[data-testid="was-price"]` for a visible
  comparison price. The selectors are verified against saved PDP fixtures; no other field is
  inferred from page layout. Record each selected source and retain missing-field issues.

## 8. Crawl URL policy (F08)

* Accept only HTTPS URLs on `www.diy.com` for product or category pages. Products deduplicate
  by numeric URL ID across slugs; categories deduplicate by canonical URL, including pagination.
* Strip fragments and known tracking parameters only. Preserve other query parameters in their
  original order. URL scope is not crawl permission: check robots rules separately against the
  original URL and the URL actually requested.
