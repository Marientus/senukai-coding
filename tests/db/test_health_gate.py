from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from bqscraper.archive import archive_body
from bqscraper.coordinator import CategorySeed, Coordinator, RunSpec
from bqscraper.health.llm import (
    AuditConfig,
    Evidence,
    LlmAuditResult,
    LlmBatchOutput,
    LlmFinding,
    LlmSummaryFinding,
    LlmSummaryOutput,
    TitleSuggestions,
    run_llm_audit,
)
from bqscraper.health.rules import REQUIRED_RULE_CHECKS, _load_baseline, run_gate
from bqscraper.parser_repair import ParserRepairError, propose_parser_repair
from bqscraper.publish import publish_run
from bqscraper.report import export_published_run

pytestmark = pytest.mark.db

_CATEGORY_URL = "https://www.diy.com/category/widgets.cat"
_PRODUCT_URL = "https://www.diy.com/departments/widget/12345_BQ.prd"


def _collected_run(
    connection: psycopg.Connection,
    *,
    name: str = "Widget",
    price: Decimal = Decimal("12.50"),
    was_price: Decimal | None = None,
    promo_state: str = "no_promo",
    error: dict[str, object] | None = None,
) -> UUID:
    retailer_id = uuid4()
    connection.execute(
        "INSERT INTO retailer (id, code, name, base_url) VALUES (%s, 'bq', 'B&Q UK', %s)",
        (retailer_id, "https://www.diy.com"),
    )
    connection.commit()
    spec = RunSpec(
        retailer_id=retailer_id,
        run_date=date(2026, 12, 12),
        kind="manual",
        categories=(CategorySeed(_CATEGORY_URL, "Widgets"),),
        scope={"country": "UK"},
        robots_hash="c" * 64,
    )
    with Coordinator(connection, retailer_id) as coordinator:
        run = coordinator.create_or_resume(spec)
        category_id = connection.execute(
            "SELECT id FROM category WHERE retailer_id = %s AND url = %s",
            (retailer_id, _CATEGORY_URL),
        ).fetchone()[0]
        product_id = uuid4()
        connection.execute(
            "INSERT INTO product (id, retailer_id, retailer_product_id) VALUES (%s, %s, '12345')",
            (product_id, retailer_id),
        )
        connection.execute(
            """
            INSERT INTO run_product_membership (
                retailer_id, run_date, run_id, category_id, product_id
            )
            VALUES (%s, %s, %s, %s, %s)
            """,
            (retailer_id, run.run_date, run.run_id, category_id, product_id),
        )
        connection.execute(
            """
            INSERT INTO run_product (
                retailer_id, run_date, run_id, product_id, outcome, content_hash, error
            )
            VALUES (%s, %s, %s, %s, 'ok', %s, %s)
            """,
            (
                retailer_id,
                run.run_date,
                run.run_id,
                product_id,
                "a" * 64,
                Jsonb(error) if error is not None else None,
            ),
        )
        connection.execute(
            """
            INSERT INTO staged_observation (
                retailer_id, run_date, run_id, product_id, name, brand, price, currency,
                was_price, promo_state, category_path, seller_name, seller_type, is_available,
                product_url, image_url, field_sources, content_hash
            )
            VALUES (
                %s, %s, %s, %s, %s, 'Brand', %s, 'GBP',
                %s, %s, ARRAY['Widgets'], 'B&Q', 'first_party', true,
                %s, 'https://media.diy.com/is/image/12345', %s, %s
            )
            """,
            (
                retailer_id,
                run.run_date,
                run.run_id,
                product_id,
                name,
                price,
                was_price,
                promo_state,
                _PRODUCT_URL,
                Jsonb(
                    {
                        "name": "jsonld",
                        "brand": "jsonld",
                        "price": "jsonld",
                        "category_path": "jsonld",
                        "image_url": "jsonld",
                    }
                ),
                "a" * 64,
            ),
        )
        connection.execute(
            "UPDATE crawl_task SET state = 'done' WHERE run_id = %s",
            (run.run_id,),
        )
        connection.execute(
            """
            UPDATE run_category_coverage
            SET advertised_total = 1, discovered = 1, fetched = 1, parsed = 1,
                valid = 1, persisted = 1, pages = 1, discovery_complete = true,
                stop_reason = 'advertised_total_reached'
            WHERE run_id = %s
            """,
            (run.run_id,),
        )
        connection.commit()
        coordinator.collect(run.run_id)
    return run.run_id


def test_gate_accepts_and_persists_a_complete_collected_run(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection)

    result = run_gate(postgres_connection, run_id)

    assert result.status == "passed"
    assert result.required_checks == REQUIRED_RULE_CHECKS
    assert postgres_connection.execute(
        "SELECT status, gate_check_execution_id FROM scrape_run WHERE id = %s",
        (run_id,),
    ).fetchone() == ("accepted", result.execution_id)
    assert postgres_connection.execute(
        "SELECT status, required_checks FROM check_execution WHERE id = %s",
        (result.execution_id,),
    ).fetchone() == ("passed", list(REQUIRED_RULE_CHECKS))
    assert postgres_connection.execute(
        "SELECT count(*) FROM check_result WHERE execution_id = %s",
        (result.execution_id,),
    ).fetchone()[0] == len(REQUIRED_RULE_CHECKS)


def test_gate_rejects_a_blocking_completeness_failure(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection, price=Decimal(0))

    result = run_gate(postgres_connection, run_id)

    completeness = next(item for item in result.results if item.name == "completeness")
    assert result.status == "failed"
    assert completeness.status == "failed"
    assert completeness.blocking is True
    assert (
        postgres_connection.execute(
            "SELECT status FROM scrape_run WHERE id = %s",
            (run_id,),
        ).fetchone()[0]
        == "rejected"
    )


def test_gate_rejects_a_price_that_disagrees_with_the_page_display(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(
        postgres_connection,
        error={
            "extraction_issues": [
                {"field": "brand", "code": "missing_field", "detail": "absent"},
                {"field": "price", "code": "price_display_mismatch", "detail": "12.50 vs 99"},
            ]
        },
    )

    result = run_gate(postgres_connection, run_id)

    check = next(item for item in result.results if item.name == "price_display")
    assert result.status == "failed"
    assert check.status == "failed"
    assert check.details["mismatched_product_ids"] == ["12345"]


def test_source_disagreements_are_reported_without_blocking_a_usable_offer(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(
        postgres_connection,
        error={
            "extraction_issues": [
                {"field": "ean", "code": "source_mismatch", "detail": "different valid GTINs"},
                {"field": "name", "code": "source_mismatch", "detail": "different titles"},
                {"field": "brand", "code": "missing_field", "detail": "absent"},
            ]
        },
    )

    result = run_gate(postgres_connection, run_id, quarantine_records=True)

    check = next(item for item in result.results if item.name == "source_consistency")
    assert result.status == "passed"
    assert check.status == "warning"
    assert check.details == {
        "mismatches_by_field": {"ean": 1, "name": 1},
        "mismatched_product_ids": ["12345"],
    }
    quality = next(item for item in result.results if item.name == "record_quality")
    assert quality.details["quarantined_products"] == 0


def test_gate_rejects_a_missing_required_check(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection)

    result = run_gate(postgres_connection, run_id, required_checks=("not_registered",))

    missing = next(item for item in result.results if item.name == "not_registered")
    assert result.status == "failed"
    assert missing.status == "error"
    assert missing.details["reason"] == "required_check_missing"
    assert (
        postgres_connection.execute(
            "SELECT status FROM scrape_run WHERE id = %s",
            (run_id,),
        ).fetchone()[0]
        == "rejected"
    )


def test_required_check_subset_cannot_bypass_a_blocking_rule(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection, price=Decimal(0))

    result = run_gate(postgres_connection, run_id, required_checks=("discovery_complete",))

    assert result.status == "failed"
    assert any(
        item.name == "completeness" and item.status == "failed" and item.blocking
        for item in result.results
    )
    assert (
        postgres_connection.execute(
            "SELECT status FROM scrape_run WHERE id = %s",
            (run_id,),
        ).fetchone()[0]
        == "rejected"
    )


def test_quarantine_cannot_publish_an_empty_healthy_subset(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection, price=Decimal(0))

    result = run_gate(postgres_connection, run_id, quarantine_records=True)

    quality = next(item for item in result.results if item.name == "record_quality")
    assert result.status == "failed"
    assert quality.details["quarantined_products"] == 1
    assert quality.details["healthy_products"] == 0
    assert (
        postgres_connection.execute(
            "SELECT reasons FROM quarantined_product WHERE run_id = %s", (run_id,)
        ).fetchone()[0][0]["check"]
        == "completeness"
    )


def test_missing_brand_does_not_block_quarantined_run(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection)
    with postgres_connection.transaction():
        postgres_connection.execute(
            "UPDATE staged_observation SET brand = NULL WHERE run_id = %s", (run_id,)
        )

    result = run_gate(postgres_connection, run_id, quarantine_records=True)

    assert result.status == "passed"
    fill = next(item for item in result.results if item.name == "field_fill")
    assert fill.status == "passed"
    assert fill.details["failed_fields"] == []
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM quarantined_product WHERE run_id = %s", (run_id,)
        ).fetchone()[0]
        == 0
    )


class _FakeResponses:
    def __init__(self, title_suggestions: TitleSuggestions) -> None:
        self.request_count = 0
        self.title_suggestions = title_suggestions

    def parse(
        self,
        *,
        model: str,
        input: tuple[dict[str, str], ...],
        text_format: type[BaseModel],
        max_output_tokens: int,
        timeout: float,
    ) -> SimpleNamespace:
        self.request_count += 1
        if text_format is LlmBatchOutput:
            products = json.loads(input[1]["content"])
            parsed = LlmBatchOutput(
                findings=[
                    LlmFinding(
                        product_id=product["product_id"],
                        verdict="suspect",
                        issue_type="unexpected_price",
                        field="price",
                        explanation="Check the observed price.",
                        evidence=[Evidence(field="price", quote=product["price"])],
                        confidence=0.8,
                        title_suggestions=self.title_suggestions,
                    )
                    for product in products
                ]
            )
        elif text_format is LlmSummaryOutput:
            parsed = LlmSummaryOutput(findings=[])
        else:
            raise AssertionError("unexpected output schema")
        return SimpleNamespace(
            output_parsed=parsed,
            output=(),
            id=f"fake-request-{self.request_count}",
            usage=SimpleNamespace(input_tokens=10, output_tokens=3),
        )


class _FakeClient:
    def __init__(self) -> None:
        self.responses = _FakeResponses(TitleSuggestions())


class _RefusingResponses:
    def parse(self, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            output_parsed=None,
            output=(SimpleNamespace(type="refusal"),),
            id="fake-refusal-request",
            usage=SimpleNamespace(input_tokens=7, output_tokens=2),
        )


class _RefusingClient:
    def __init__(self) -> None:
        self.responses = _RefusingResponses()


class _LiveRunPatternResponses:
    """Replays the gpt-4o-mini findings seen on the live gripper-rods run."""

    def parse(
        self, *, input: tuple[dict[str, str], ...], text_format: type[BaseModel], **_: object
    ) -> SimpleNamespace:
        data = json.loads(input[1]["content"])
        parsed: BaseModel
        if text_format is LlmBatchOutput:
            parsed = LlmBatchOutput(
                findings=[
                    LlmFinding(
                        product_id=product["product_id"],
                        verdict="suspect",
                        issue_type="price inconsistency",
                        field="was_price",
                        explanation="Significant discount needs verification.",
                        evidence=[Evidence(field="was_price", quote=product["was_price"])],
                        confidence=0.7,
                        title_suggestions=TitleSuggestions(),
                    )
                    for product in data
                ]
            )
        else:
            parsed = LlmSummaryOutput(
                findings=[
                    LlmSummaryFinding(
                        verdict="suspect",
                        issue_type="new product volume",
                        explanation="Every product is new.",
                        evidence=[
                            Evidence(
                                field="new_product_count", quote=str(data["new_product_count"])
                            )
                        ],
                        confidence=0.8,
                    ),
                    LlmSummaryFinding(
                        verdict="ok",
                        issue_type="brand fill",
                        explanation="Brand fill is normal.",
                        evidence=[Evidence(field="brand_fill_pct", quote=data["brand_fill_pct"])],
                        confidence=0.6,
                    ),
                    LlmSummaryFinding(
                        verdict="suspect",
                        issue_type="price range",
                        explanation="Narrow price range.",
                        evidence=[Evidence(field="price_max", quote=data["price_max"])],
                        confidence=0.5,
                    ),
                ]
            )
        return SimpleNamespace(
            output_parsed=parsed,
            output=(),
            id="fake-live-pattern",
            usage=SimpleNamespace(input_tokens=10, output_tokens=3),
        )


def test_llm_audit_records_rule_validated_discount_and_ok_summary_as_passed(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection, was_price=Decimal("15.00"), promo_state="shown")
    assert run_gate(postgres_connection, run_id).status == "passed"

    result = run_llm_audit(
        postgres_connection,
        run_id,
        client=SimpleNamespace(responses=_LiveRunPatternResponses()),
        model="test-model",
        config=AuditConfig(max_items=1, batch_size=1, max_batches=1),
        seed=7,
    )

    assert result.status == "complete"
    rows = postgres_connection.execute(
        """
        SELECT check_name, status, details->>'verdict', details->>'rule_override'
        FROM check_result
        WHERE execution_id = %s AND layer = 'llm' AND check_name <> 'sample_manifest'
        ORDER BY check_name
        """,
        (result.execution_id,),
    ).fetchall()
    assert [row[1:] for row in rows] == [
        ("passed", "suspect", "rule_validated_discount"),
        ("passed", "suspect", "first_run_all_products_new"),
        ("passed", "ok", None),
        ("warning", "suspect", None),
    ]
    assert rows[0][0].startswith("product:")
    assert [row[0] for row in rows[1:]] == ["summary:1", "summary:2", "summary:3"]


def test_listed_product_that_was_not_found_does_not_corrupt_the_baseline(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection)
    assert run_gate(postgres_connection, run_id).status == "passed"
    publish_run(postgres_connection, run_id)
    retailer_id, run_date, scope_hash, context_key, offer_policy, hash_schema = (
        postgres_connection.execute(
            """
            SELECT retailer_id, run_date, scope_hash, context_key,
                   offer_policy_version, hash_schema_version
            FROM scrape_run WHERE id = %s
            """,
            (run_id,),
        ).fetchone()
    )
    category_id = postgres_connection.execute(
        "SELECT id FROM category WHERE retailer_id = %s", (retailer_id,)
    ).fetchone()[0]
    gone_id = uuid4()
    postgres_connection.execute(
        "INSERT INTO product (id, retailer_id, retailer_product_id) VALUES (%s, %s, '404')",
        (gone_id, retailer_id),
    )
    postgres_connection.execute(
        """
        INSERT INTO run_product_membership (retailer_id, run_date, run_id, category_id, product_id)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (retailer_id, run_date, run_id, category_id, gone_id),
    )
    postgres_connection.execute(
        """
        INSERT INTO run_product (retailer_id, run_date, run_id, product_id, outcome, http_status)
        VALUES (%s, %s, %s, %s, 'not_found', 404)
        """,
        (retailer_id, run_date, run_id, gone_id),
    )
    postgres_connection.commit()

    products, members, error = _load_baseline(
        postgres_connection,
        retailer_id=retailer_id,
        baseline_run_id=run_id,
        scope_hash=scope_hash,
        context_key=context_key,
        offer_policy_version=offer_policy,
        hash_schema_version=hash_schema,
    )

    assert error is None
    assert gone_id in members
    assert products[gone_id].outcome == "not_found"
    assert products[gone_id].price is None


def test_llm_audit_without_client_is_skipped_and_does_not_change_gate(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection)
    gate = run_gate(postgres_connection, run_id)

    result = run_llm_audit(
        postgres_connection,
        run_id,
        client=None,
        model="test-model",
    )

    assert gate.status == "passed"
    assert result.status == "skipped"
    assert (
        postgres_connection.execute(
            "SELECT status FROM llm_audit WHERE execution_id = %s",
            (result.execution_id,),
        ).fetchone()[0]
        == "skipped"
    )
    assert (
        postgres_connection.execute(
            "SELECT status FROM check_execution WHERE id = %s",
            (result.execution_id,),
        ).fetchone()[0]
        == "skipped"
    )
    assert postgres_connection.execute(
        "SELECT status, gate_check_execution_id FROM scrape_run WHERE id = %s",
        (run_id,),
    ).fetchone() == ("accepted", gate.execution_id)


def test_llm_advice_is_persisted_as_non_blocking_and_never_replaces_gate(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection)
    gate = run_gate(postgres_connection, run_id)
    client = _FakeClient()

    result = run_llm_audit(
        postgres_connection,
        run_id,
        client=client,
        model="test-model",
        config=AuditConfig(max_items=1, batch_size=1, max_batches=1),
        seed=7,
    )

    assert result.status == "complete"
    assert result.items == 1
    assert result.batches == 2
    assert result.input_tokens == 20
    assert result.output_tokens == 6
    assert client.responses.request_count == 2
    assert postgres_connection.execute(
        """
        SELECT blocking, status, details->>'verdict'
        FROM check_result
        WHERE execution_id = %s AND layer = 'llm' AND check_name LIKE 'product:%%'
        """,
        (result.execution_id,),
    ).fetchone() == (False, "warning", "suspect")
    assert (
        postgres_connection.execute(
            "SELECT status FROM check_execution WHERE id = %s",
            (result.execution_id,),
        ).fetchone()[0]
        == "passed"
    )
    assert postgres_connection.execute(
        "SELECT status, gate_check_execution_id FROM scrape_run WHERE id = %s",
        (run_id,),
    ).fetchone() == ("accepted", gate.execution_id)


def test_export_adds_only_grounded_title_suggestions_beside_unchanged_source_data(
    postgres_connection: psycopg.Connection, tmp_path: Path
) -> None:
    run_id = _collected_run(postgres_connection, name="Acme MX-2 brackets, 25 mm (Pack of 4)")
    assert run_gate(postgres_connection, run_id).status == "passed"
    publish_run(postgres_connection, run_id)
    paths = export_published_run(postgres_connection, run_id, tmp_path)
    before = json.loads(paths.products.read_text(encoding="utf-8"))
    assert "llm_title_suggestions" not in before

    responses = _FakeResponses(
        TitleSuggestions(brand="Acme", model_number="MX-2", size="25 mm", pack_quantity="4-pack")
    )
    audit = run_llm_audit(
        postgres_connection, run_id, client=SimpleNamespace(responses=responses), model="test-model"
    )
    assert audit.status == "complete"
    export_published_run(postgres_connection, run_id, tmp_path)
    after = json.loads(paths.products.read_text(encoding="utf-8"))
    assert after.pop("llm_title_suggestions") == {
        "brand": "Acme",
        "model_number": "MX-2",
        "size": "25 mm",
    }
    assert after == before
    llm = json.loads(paths.health.read_text(encoding="utf-8"))["llm"]
    finding = next(
        item for item in llm["findings"] if item["name"] == f"product:{after['product_id']}"
    )
    assert finding["details"]["rejected_title_suggestions"] == {
        "pack_quantity": {"value": "4-pack", "reason": "not_verbatim_title_span"}
    }


@pytest.mark.parametrize(
    ("selector", "status", "value"),
    [(".current-price", "needs_human_review", "12.5"), (".old-price", "rejected", "15.00")],
)
def test_parser_repair_checks_published_capture_against_saved_price(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
    selector: str,
    status: str,
    value: str,
) -> None:
    run_id = _collected_run(postgres_connection)
    ref = archive_body(
        tmp_path, b'<span class="current-price">12.5</span><span class="old-price">15.00</span>'
    ).object_ref
    postgres_connection.execute(
        "UPDATE run_product SET raw_object_ref = %s, http_status = 200 WHERE run_id = %s",
        (ref, run_id),
    )
    postgres_connection.commit()
    assert run_gate(postgres_connection, run_id).status == "passed"
    publish_run(postgres_connection, run_id)

    def suggest(**request: object) -> SimpleNamespace:
        schema = request["text_format"]
        return SimpleNamespace(output_parsed=schema(selector=selector, note="Candidate."))

    client = SimpleNamespace(responses=SimpleNamespace(parse=suggest))
    with pytest.raises(ParserRepairError, match="no archived pages.*--check-known"):
        propose_parser_repair(
            postgres_connection,
            run_id,
            "price",
            archive_root=tmp_path,
            client=client,
            model="test-model",
        )
    result = propose_parser_repair(
        postgres_connection,
        run_id,
        "price",
        archive_root=tmp_path,
        client=client,
        model="test-model",
        check_known=True,
    )

    assert result.status == status
    assert result.samples == (
        {"product_id": "12345", "url": _PRODUCT_URL, "value": value, "expected": "12.50"},
    )
    assert postgres_connection.execute(
        "SELECT run.status, version.price FROM scrape_run AS run "
        "JOIN product_version AS version ON version.run_id = run.id WHERE run.id = %s",
        (run_id,),
    ).fetchone() == ("published", Decimal("12.50"))


def test_llm_refusal_is_persisted_without_exposing_provider_message(
    postgres_connection: psycopg.Connection,
) -> None:
    run_id = _collected_run(postgres_connection)
    run_gate(postgres_connection, run_id)

    result: LlmAuditResult = run_llm_audit(
        postgres_connection,
        run_id,
        client=_RefusingClient(),
        model="test-model",
        config=AuditConfig(max_items=1, batch_size=1, max_batches=1),
    )

    assert result.status == "refused"
    assert result.reason == "provider_refusal"
    assert postgres_connection.execute(
        """
        SELECT status, reason, refusals, input_tokens, output_tokens, request_ids
        FROM llm_audit WHERE execution_id = %s
        """,
        (result.execution_id,),
    ).fetchone() == (
        "refused",
        "provider_refusal",
        1,
        7,
        2,
        ["fake-refusal-request"],
    )
    assert postgres_connection.execute(
        """
        SELECT status, details->>'reason'
        FROM check_result
        WHERE execution_id = %s AND check_name = 'product_batch_1'
        """,
        (result.execution_id,),
    ).fetchone() == ("error", "provider_refusal")
