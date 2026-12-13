from bqscraper.report import _render_report


def test_report_exposes_reconciliation_quarantine_and_not_applicable_checks() -> None:
    health = {
        "run": {
            "date": "2026-12-13",
            "id": "run-id",
            "retailer": "B&Q UK",
            "status": "published",
            "kind": "manual",
        },
        "crawl": {
            "category_count": 1,
            "discovered": 515,
            "fetched": 515,
            "parsed": 515,
            "persisted": 515,
            "discovery_complete": True,
            "categories": [
                {
                    "name": "Alarms",
                    "advertised_total": 516,
                    "discovered": 515,
                    "fetched": 515,
                    "parsed": 515,
                    "valid": 515,
                    "persisted": 515,
                    "discovery_complete": True,
                    "stop_reason": "advertised_total_reached",
                }
            ],
        },
        "gate": {
            "status": "passed",
            "execution_id": "gate-id",
            "checks": [
                {
                    "name": "baseline_integrity",
                    "blocking": True,
                    "status": "passed",
                    "metric": None,
                    "threshold": None,
                    "details": {
                        "applicability": "not_applicable",
                        "reason": "no_comparable_baseline",
                    },
                },
                {
                    "name": "discovery_reconciliation",
                    "blocking": True,
                    "status": "passed",
                    "metric": "0",
                    "threshold": "0",
                    "details": {"minimum_pct": "98", "maximum_pct": "102"},
                },
                {
                    "name": "completeness",
                    "blocking": True,
                    "status": "passed",
                    "metric": "100.00",
                    "threshold": "99",
                    "details": {"complete_products": 2505, "discovered_products": 2505},
                },
                {
                    "name": "record_quality",
                    "blocking": True,
                    "status": "passed",
                    "metric": "99.84",
                    "threshold": "97",
                    "details": {
                        "healthy_products": 2505,
                        "discovered_products": 2509,
                        "quarantined_products": 4,
                    },
                },
            ],
        },
        "llm": {"display_status": "NOT AUDITED", "status": "not_audited", "findings": []},
    }

    report = _render_report(health)

    assert "Listing pagination terminal reached: True" in report
    assert "| Alarms | 516 | 515 | 99.81% |" in report
    assert "does not prove that every advertised product was discovered" in report
    assert (
        "Required-field completeness: 2505/2505 non-quarantined observations; "
        "quarantined products are excluded (see record quality)." in report
    )
    assert "Record quality: 2505/2509 healthy (99.84%), 4 quarantined." in report
    assert "not applicable (no_comparable_baseline)" in report
