from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from bqscraper import cli


class _Connection:
    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_cli_exposes_operational_commands() -> None:
    parser = cli.build_parser()

    args = parser.parse_args(["report", "--run", str(UUID(int=1)), "--output", "exports"])

    assert args.command == "report"
    assert args.run_id == UUID(int=1)
    assert args.output == Path("exports")


def test_cli_exposes_repeated_live_category_urls() -> None:
    args = cli.build_parser().parse_args(
        [
            "run",
            "--category",
            "https://www.diy.com/tools.cat",
            "--category",
            "https://www.diy.com/garden.cat",
            "--request-delay",
            "2",
        ]
    )

    assert args.command == "run"
    assert args.category == [
        "https://www.diy.com/tools.cat",
        "https://www.diy.com/garden.cat",
    ]
    assert args.request_delay == 2


def test_live_run_command_reports_gate_result(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = UUID(int=21)
    captured: dict[str, object] = {}
    monkeypatch.setattr(cli.psycopg, "connect", lambda _dsn: _Connection())

    def fake_run(
        _connection: object,
        *,
        category_urls: list[str],
        archive_root: Path,
        request_delay_seconds: float,
    ) -> SimpleNamespace:
        captured.update(
            category_urls=category_urls,
            archive_root=archive_root,
            request_delay_seconds=request_delay_seconds,
        )
        return SimpleNamespace(
            run_id=run_id,
            gate=SimpleNamespace(status="passed"),
            products=12,
            categories=1,
        )

    monkeypatch.setattr(cli, "run_live_crawl", fake_run)

    exit_code = cli.main(
        [
            "run",
            "--category",
            "https://www.diy.com/tools.cat",
            "--request-delay",
            "2",
            "--archive-root",
            "archive",
            "--database-url",
            "postgresql://test",
        ]
    )

    assert exit_code == 0
    assert captured == {
        "category_urls": ["https://www.diy.com/tools.cat"],
        "archive_root": Path("archive"),
        "request_delay_seconds": 2.0,
    }
    assert '"gate_status": "passed"' in capsys.readouterr().out


def test_live_run_command_reports_invalid_scope(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli.psycopg, "connect", lambda _dsn: _Connection())

    def reject_scope(*_args: object, **_kwargs: object) -> None:
        raise ValueError("category URLs must be bare https://www.diy.com/*.cat URLs")

    monkeypatch.setattr(cli, "run_live_crawl", reject_scope)

    exit_code = cli.main(
        [
            "run",
            "--category",
            "https://example.com/tools.cat",
            "--database-url",
            "postgresql://test",
        ]
    )

    assert exit_code == 1
    assert '"status": "error"' in capsys.readouterr().out


def test_cli_exposes_bounded_retention_options() -> None:
    args = cli.build_parser().parse_args(
        ["retention", "--archive-root", "data/raw", "--batch-size", "50", "--max-batches", "3"]
    )

    assert args.command == "retention"
    assert args.batch_size == 50
    assert args.max_batches == 3


def test_cli_exposes_reparse_source_and_run_date() -> None:
    source_run = UUID(int=5)

    args = cli.build_parser().parse_args(
        ["reparse", "--source-run", str(source_run), "--run-date", "2026-12-12"]
    )

    assert args.command == "reparse"
    assert args.source_run == source_run
    assert args.run_date.isoformat() == "2026-12-12"


def test_cli_exposes_bounded_llm_audit_command() -> None:
    run_id = UUID(int=8)

    args = cli.build_parser().parse_args(
        ["llm-audit", "--run", str(run_id), "--model", "test-model"]
    )

    assert args.command == "llm-audit"
    assert args.run_id == run_id
    assert args.model == "test-model"


def test_cli_exposes_archived_parser_repair() -> None:
    args = cli.build_parser().parse_args(
        [
            "repair-parser",
            "--run",
            str(UUID(int=10)),
            "--field",
            "price",
            "--model",
            "test-model",
            "--archive-root",
            "archive",
            "--check-known",
        ]
    )

    assert args.command == "repair-parser"
    assert args.run_id == UUID(int=10)
    assert args.field == "price"
    assert args.model == "test-model"
    assert args.archive_root == Path("archive")
    assert args.check_known


def test_cli_requires_database_url_from_flag_or_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["migrate"])

    assert exc_info.value.code == 2


def test_llm_audit_requires_api_key_before_database_connection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(
        cli.psycopg,
        "connect",
        lambda _dsn: pytest.fail("database connection should not be opened"),
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main(
            [
                "llm-audit",
                "--run",
                str(UUID(int=9)),
                "--model",
                "test-model",
                "--database-url",
                "postgresql://test",
            ]
        )

    assert exc_info.value.code == 2
    assert "OPENAI_API_KEY" in capsys.readouterr().err


@pytest.mark.parametrize(("status", "expected_exit"), [("complete", 0), ("incomplete", 1)])
def test_llm_audit_command_is_bounded_and_reports_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
    expected_exit: int,
) -> None:
    run_id = UUID(int=10)
    captured: dict[str, object] = {}

    class _Client:
        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_run_llm_audit(
        _connection: object,
        actual_run_id: UUID,
        *,
        client: object,
        model: str,
        config: object,
    ) -> SimpleNamespace:
        captured.update(run_id=actual_run_id, client=client, model=model, config=config)
        return SimpleNamespace(
            execution_id=UUID(int=11),
            run_id=actual_run_id,
            status=status,
            items=20,
            batches=2,
            input_tokens=100,
            output_tokens=20,
            reason=None if status == "complete" else "request_timeout",
        )

    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-used")
    monkeypatch.setattr(cli.psycopg, "connect", lambda _dsn: _Connection())
    monkeypatch.setattr(cli, "create_openai_client", _Client)
    monkeypatch.setattr(cli, "run_llm_audit", fake_run_llm_audit)

    exit_code = cli.main(
        [
            "llm-audit",
            "--run",
            str(run_id),
            "--model",
            "test-model",
            "--database-url",
            "postgresql://test",
        ]
    )

    output = capsys.readouterr().out
    assert exit_code == expected_exit
    assert captured["run_id"] == run_id
    assert captured["model"] == "test-model"
    assert captured["config"].max_items == 20
    assert '"status": "' + status + '"' in output


def test_migrate_command_reports_applied_versions(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli.psycopg, "connect", lambda _dsn: _Connection())
    monkeypatch.setattr(cli, "apply_migrations", lambda _connection: (1, 2))

    exit_code = cli.main(["migrate", "--database-url", "postgresql://test"])

    assert exit_code == 0
    assert "Applied migrations: 0001, 0002" in capsys.readouterr().out


def test_health_command_reports_gate_result_and_nonzero_on_rejection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    execution_id = UUID(int=2)
    run_id = UUID(int=3)
    monkeypatch.setattr(cli.psycopg, "connect", lambda _dsn: _Connection())
    monkeypatch.setattr(
        cli,
        "run_gate",
        lambda _connection, actual_run: SimpleNamespace(
            execution_id=execution_id,
            run_id=actual_run,
            status="failed",
            required_checks=("completeness",),
        ),
    )

    exit_code = cli.main(["health", "--run", str(run_id), "--database-url", "postgresql://test"])

    assert exit_code == 1
    assert str(execution_id) in capsys.readouterr().out


def test_report_command_prints_the_export_directory(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    run_id = UUID(int=4)
    monkeypatch.setattr(cli.psycopg, "connect", lambda _dsn: _Connection())
    monkeypatch.setattr(
        cli,
        "export_published_run",
        lambda _connection, actual_run, output: SimpleNamespace(
            directory=output / str(actual_run),
            report=output / str(actual_run) / "report.md",
            products=output / str(actual_run) / "products.jsonl",
            health=output / str(actual_run) / "health.json",
        ),
    )

    exit_code = cli.main(
        [
            "report",
            "--run",
            str(run_id),
            "--output",
            str(tmp_path),
            "--database-url",
            "postgresql://test",
        ]
    )

    assert exit_code == 0
    assert str(tmp_path / str(run_id)) in capsys.readouterr().out


def test_reparse_command_returns_nonzero_when_reparsed_run_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    source_run = UUID(int=6)
    reparsed_run = UUID(int=7)
    monkeypatch.setattr(cli.psycopg, "connect", lambda _dsn: _Connection())
    monkeypatch.setattr(
        cli,
        "reparse_published_run",
        lambda _connection, actual_source, *, archive_root, run_date: SimpleNamespace(
            source_run_id=actual_source,
            run_id=reparsed_run,
            gate=SimpleNamespace(status="failed"),
            publication=None,
        ),
    )

    exit_code = cli.main(
        [
            "reparse",
            "--source-run",
            str(source_run),
            "--archive-root",
            str(tmp_path),
            "--database-url",
            "postgresql://test",
        ]
    )

    assert exit_code == 1
    assert str(reparsed_run) in capsys.readouterr().out
