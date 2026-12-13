# Run ed977a46-b51f-4ae2-98f1-c70613aeafd1

- Status: **published** (source: replay, parser: bqscraper-0.2.0)
- Started 2026-12-13 20:19:49.152711+00:00, finished 2026-12-13 20:25:08.453462+00:00
- Baseline run: d619dbbd-c478-4a9c-9ec3-759fcb0068dc
- Product outcomes: ok 2509
- Changes: changed 380

## Discovery

| Category | Pages | Discovered | Repeated tiles | Advertised | Complete |
| --- | ---: | ---: | ---: | ---: | --- |
| alarms | 11 | 515 | 4 | 516 | yes |
| security-camera-accessories | 25 | 1192 | 15 | 1200 | yes |
| security-cameras | 17 | 802 | 3 | 802 | yes |

## Rule checks

| Check | Blocking | Status | Metric | Threshold |
| --- | --- | --- | ---: | ---: |
| change_sanity | no | passed | 0 | 30 |
| completeness | yes | passed | 100 | 99 |
| discovery | yes | passed | 99.64 | 98 |
| field_fill | yes | passed |  |  |
| fill_drift | yes | failed (accepted at publish) | 12.31 | 10 |
| observation_coverage | yes | passed | 100 | 97 |
| offer_uniqueness | yes | passed | 0 | 0 |
| plausibility | no | passed | 0 | 1 |
| price_display | yes | passed | 0 | 1 |
| source_consistency | no | passed | 0 |  |
| source_drift | no | warning | 12.31 | 5 |
| type_format | yes | passed | 0 | 1 |
| volume_drift | yes | passed | 0 | 20 |

## LLM review (advisory)

- warning: 20 products sampled (10 flagged by the parser, the rest random) with gpt-6-luna (llm-page-check-v1), 7445 input / 3519 output tokens, 0 title suggestions rejected, 1 title/spec pack conflicts
- Saved-page comparison: 17 match, 3 mismatch, 0 unclear. Values and quotes are in health.json.
- 0646414343769: brand=Reolink
- 0722831539470: size=30m/100ft, brand=Swann, model_number=SWNHD-30MCAT5E-GL
- 14340167: suspected pack_quantity mismatch
- 14340167: brand=eufy, model_number=C220, pack_quantity=3 Pack
- 14340341: brand=Insta360, model_number=X5
- 14345612: brand=Swann
- 5016211425964: brand=Deta, model_number=1166
- 5055538126352: size=3m
- 5055538133367: size=1m
- 5055538140730: size=3m
- 5055538150562: size=2m
- 5055538185762: size=0.16m
- 5056479046747: size=80m
- 5060704190983: brand=HEY
- 5060974078134: suspected model_number mismatch
- 5060974078134: brand=Amalock, model_number=CAM300-AT
- 6976391038271: brand=Imou
- 79246962: suspected pack_quantity mismatch
- 79246962: title says '3 Pack', spec table says pack quantity '1'
- 79246962: brand=Ring, pack_quantity=3 Pack
- 79248508: brand=Kidde
