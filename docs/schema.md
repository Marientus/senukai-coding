# Database schema

PostgreSQL migrations in `src/bqscraper/migrations/` are the source of truth. This diagram
summarizes the principal ownership and history relationships; it omits some composite-key columns,
checks, and secondary indexes for readability.

```mermaid
erDiagram
    RETAILER ||--o{ CATEGORY : owns
    RETAILER ||--o{ PRODUCT : owns
    RETAILER ||--o{ SCRAPE_RUN : records
    RETAILER o|--o| SCRAPE_RUN : "published pointer"
    SCRAPE_RUN o|--o{ SCRAPE_RUN : "source / baseline"
    SCRAPE_RUN ||--o{ CRAWL_TASK : queues
    SCRAPE_RUN ||--o{ RUN_CATEGORY_COVERAGE : measures
    SCRAPE_RUN ||--o{ RUN_PRODUCT_MEMBERSHIP : discovers
    SCRAPE_RUN ||--o{ RUN_PRODUCT : observes
    SCRAPE_RUN ||--o{ STAGED_OBSERVATION : stages
    SCRAPE_RUN ||--o{ QUARANTINED_PRODUCT : quarantines
    SCRAPE_RUN ||--o{ PRODUCT_VERSION : publishes
    SCRAPE_RUN ||--o{ PRODUCT_EVENT : emits
    SCRAPE_RUN ||--o{ CHECK_EXECUTION : checks
    SCRAPE_RUN ||--o| CHECK_EXECUTION : "gate execution"
    SCRAPE_RUN ||--o{ SCOPE_PRODUCT : tracks
    SCRAPE_RUN ||--o{ SCOPE_PRODUCT : "membership runs"
    CATEGORY ||--o{ RUN_CATEGORY_COVERAGE : has
    CATEGORY ||--o{ RUN_PRODUCT_MEMBERSHIP : contains
    PRODUCT ||--o{ RUN_PRODUCT_MEMBERSHIP : appears
    PRODUCT ||--o{ STAGED_OBSERVATION : parsed
    PRODUCT ||--o{ RUN_PRODUCT : outcome
    PRODUCT ||--o{ QUARANTINED_PRODUCT : reviewed
    PRODUCT ||--o{ PRODUCT_VERSION : versioned
    PRODUCT ||--o{ PRODUCT_EVENT : event
    PRODUCT ||--o{ PRODUCT_URL : addressed_by
    PRODUCT ||--o{ SCOPE_PRODUCT : scoped
    PRODUCT ||--o| PRODUCT_CURRENT : current
    PRODUCT_VERSION ||--o| PRODUCT_CURRENT : selected
    PRODUCT_VERSION ||--o{ RUN_PRODUCT : "resolved version"
    CHECK_EXECUTION ||--o{ CHECK_RESULT : contains
    CHECK_EXECUTION ||--o| LLM_AUDIT : advisory
    ORIGIN_STATE ||--o{ ORIGIN_PERMIT : leases

    RETAILER {
        uuid id PK
        text code UK
        text name
        text base_url
        bigint coordinator_generation
        uuid published_run_id FK
    }
    CATEGORY {
        uuid id PK
        uuid retailer_id FK
        text url
        text name
        boolean active
    }
    PRODUCT {
        uuid id PK
        uuid retailer_id FK
        text retailer_product_id
    }
    SCRAPE_RUN {
        uuid id PK
        uuid retailer_id FK
        date run_date
        text kind
        text status
        uuid source_run_id FK
        uuid baseline_run_id FK
        uuid gate_check_execution_id FK
        jsonb scope
    }
    CRAWL_TASK {
        uuid id PK
        uuid run_id FK
        text stage
        text canonical_key
        text state
        uuid lease_token
        timestamptz lease_expires_at
    }
    RUN_CATEGORY_COVERAGE {
        uuid run_id FK
        uuid category_id FK
        integer discovered
        boolean discovery_complete
        jsonb evidence
    }
    RUN_PRODUCT_MEMBERSHIP {
        uuid run_id FK
        uuid category_id FK
        uuid product_id FK
    }
    STAGED_OBSERVATION {
        uuid run_id FK
        uuid product_id FK
        numeric price
        jsonb offers
        text content_hash
        text raw_object_ref
    }
    RUN_PRODUCT {
        uuid run_id FK
        uuid product_id FK
        text outcome
        timestamptz checked_at
        uuid version_run_id FK
        text raw_object_ref
    }
    QUARANTINED_PRODUCT {
        uuid run_id FK
        uuid product_id FK
        jsonb reasons
        timestamptz quarantined_at
        timestamptz resolved_at
        uuid resolved_run_id FK
    }
    PRODUCT_VERSION {
        uuid run_id FK
        uuid product_id FK
        numeric price
        jsonb offers
        text content_hash
    }
    PRODUCT_EVENT {
        uuid run_id FK
        uuid product_id FK
        text event
        text[] changed_fields
    }
    PRODUCT_URL {
        uuid product_id FK
        text url
        uuid first_seen_run_id FK
        uuid last_seen_run_id FK
    }
    PRODUCT_CURRENT {
        uuid product_id PK
        uuid version_run_id FK
        uuid published_run_id FK
        timestamptz last_successful_check_at
    }
    SCOPE_PRODUCT {
        uuid retailer_id FK
        text scope_hash
        uuid product_id FK
        uuid first_member_run_id FK
        uuid last_member_run_id FK
        uuid last_success_run_id FK
    }
    CHECK_EXECUTION {
        uuid id PK
        uuid run_id FK
        text kind
        text status
        text[] required_checks
    }
    CHECK_RESULT {
        uuid execution_id FK
        text layer
        text check_name
        text status
        boolean blocking
    }
    LLM_AUDIT {
        uuid execution_id PK, FK
        text status
        integer items
        integer batches
    }
    ORIGIN_STATE {
        text origin PK
        timestamptz cooldown_until
        boolean refusal_state
    }
    ORIGIN_PERMIT {
        text origin PK, FK
        smallint slot PK
        uuid lease_token
        timestamptz lease_expires_at
    }
```

## Table groups

- **Stable identity/configuration:** `retailer`, `category`, `product`, and `product_url`.
- **Scope membership:** `scope_product` tracks product membership and successful observations for a
  retailer/scope pair.
- **Run-scoped work/evidence:** `scrape_run`, `crawl_task`, `run_category_coverage`,
  `run_product_membership`, `staged_observation`, and `run_product`.
- **Published history/state:** `product_version`, `product_event`, `scope_product`, and
  `product_current`. Failed observations do not advance product freshness. Publication updates
  these structures and the retailer's published-run pointer atomically.
- **Quality evidence:** `check_execution`, `check_result`, `quarantined_product`, and `llm_audit`.
  Quarantine reasons link to the run's staged record and archived response via `run_product`;
  entries follow the outcome ledger's retention period (currently 13 months). Rule results can block
  the gate; LLM results remain advisory.
- **Shared request coordination:** `origin_state` and expiring `origin_permit` slots.

Run-scoped references include composite retailer/date/run relationships to prevent attaching
evidence to a mismatched run. `product_current` points to a specific immutable version; the
published views filter out unpublished runs. See migration SQL for exact keys and constraints.

## Read interfaces

`v_published_run`, `v_product_state`, `v_product_history`, `v_check_history`, and
`v_product_events` expose published data and history. Consumers should use these views or the
published-run export rather than infer public state from staging tables.
