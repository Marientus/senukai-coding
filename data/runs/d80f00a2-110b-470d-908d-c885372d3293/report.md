# Run report - 2026-12-13

- Run ID: `d80f00a2-110b-470d-908d-c885372d3293`
- Retailer: B&Q UK
- Status: **published**
- Kind: manual

## Crawl

- Categories: 3
- Products discovered / fetched / parsed / persisted: 2509 / 2509 / 2509 / 2509 (observations, before quarantine)
- Listing pagination terminal reached: True

| Category | Advertised | Discovered | Reconciled | Fetched | Parsed | Valid | Persisted | Pagination terminal | Stop reason |
|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|
| Alarms | 516 | 515 | 99.81% | 515 | 515 | 515 | 515 | True | advertised_total_reached |
| Security Camera Accessories | 1200 | 1192 | 99.33% | 1192 | 1192 | 1192 | 1192 | True | advertised_total_reached |
| Security Cameras | 802 | 802 | 100.00% | 802 | 802 | 802 | 802 | True | advertised_total_reached |

- Advertised-total reconciliation range: 98%–102%. Reaching the last page does not prove that every advertised product was discovered.
- Record quality: 2505/2509 healthy (99.84%), 4 quarantined.
- Required-field completeness: 2505/2505 non-quarantined observations; quarantined products are excluded (see record quality).

## Rule gate

- Rule gate: **passed**
- Execution: `81d811ab-dcf0-4c0f-9ff3-bb76de4a106f`

| Check | Blocking | Status | Metric | Threshold |
|---|:---:|---|---:|---:|
| baseline_integrity | True | not applicable (no_comparable_baseline) | — | — |
| canary_integrity | True | not applicable (not_a_canary_run) | — | — |
| change_sanity | True | not applicable (no_comparable_baseline) | — | 30 |
| completeness | True | passed | 100.00 | 99 |
| discovery_complete | True | passed | 3 | 3 |
| discovery_reconciliation | True | passed | 0 | 0 |
| field_fill | True | passed | 0 | 0 |
| fill_rate_drift | True | not applicable (no_comparable_baseline) | — | 10 |
| observation_coverage | True | passed | 100.00 | 97 |
| offer_uniqueness | True | passed | 0 | 0 |
| plausibility | False | passed | 0 | 1 |
| promotion_quality | False | warning | 66.43 | 95 |
| record_quality | True | passed | 99.84 | 97 |
| scraper_health | False | passed | 0 | 5 |
| type_format | True | passed | 0 | 1 |
| volume_drift | True | not applicable (no_comparable_baseline) | — | 20 |

## LLM audit

- Status: **AUDITED (complete)**

| Finding | Status | Confidence |
|---|---|---:|
| product:001e1052-d431-4623-bf39-b54a3e4e1ccb | passed | 1.0 |
| product:005bd99c-5f95-420c-b519-0bf30592a846 | passed | 1.0 |
| product:006877ee-8c08-41fc-a3df-6744e0d38d80 | passed | 1.0 |
| product:006b7507-85b9-4520-8b6a-989d38d8336c | passed | 1.0 |
| product:009507d7-8609-41ba-aa70-de32391dbacf | passed | 1.0 |
| product:00a18b00-5305-45f0-bbf4-f8d43ab2eb5b | passed | 1.0 |
| product:00a76b81-3a7f-4307-b090-93934627ddcd | passed | 1.0 |
| product:00eccfa5-5125-4f4f-9fa2-d85fc3fd4c50 | passed | 1.0 |
| product:0102c432-3618-4417-93ab-4a2a050ca61b | passed | 1.0 |
| product:0109f8ea-36ea-4858-a8fb-23e9cc97d1dc | passed | 1.0 |
| product:011d0e3e-3f0d-4284-8471-5f77389d84b8 | passed | 1.0 |
| product:015caca7-a88e-423d-971f-b5a34549331c | passed | 1.0 |
| product:016f3d72-21c9-4d9a-9151-b3aa5ee8b782 | passed | 1.0 |
| product:0178facd-5b00-4ebb-9bfd-35ddfafb5e79 | warning | 0.8 |
| product:01a3f8ff-494f-4b22-a904-160d6c7c8417 | passed | 1.0 |
| product:01c286f3-74fd-4103-9039-91b24ea37871 | passed | 1.0 |
| product:01d5aac0-4462-4004-b766-721917f60bb3 | passed | 1.0 |
| product:023beaf8-5b0d-4a1d-8511-10a36084b743 | passed | 1.0 |
| product:0251f83d-88a1-4c1b-9def-860e92661683 | passed | 1.0 |
| product:02a74717-362c-4e9d-8e34-017560839507 | passed | 1.0 |
| summary:1 | warning | 0.75 |
| summary:2 | warning | 0.7 |
| summary:3 | warning | 0.65 |
