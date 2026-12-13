import importlib.util
import json
import os
import sys
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "import_live_profile.py"
CATEGORY_URL = "https://www.diy.com/departments/tools.cat"
PRODUCT_URL = "https://www.diy.com/departments/tools/12345_BQ.prd"


def _write(writer: WARCWriter, url: str, body: bytes, content_type: str) -> None:
    headers = StatusAndHeaders(
        "200 OK",
        [("Content-Type", content_type), ("Content-Length", str(len(body)))],
        protocol="HTTP/1.1",
    )
    writer.write_record(
        writer.create_warc_record(url, "response", payload=BytesIO(body), http_headers=headers)
    )


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("import_live_profile", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["import_live_profile"] = module
    spec.loader.exec_module(module)
    return module


def _make_profile(profile: Path, product_body: bytes = b"<html>product</html>") -> None:
    profile.mkdir()
    (profile / "urls.json").write_text(
        json.dumps({"source": "test", "urls": [PRODUCT_URL]}), encoding="utf-8"
    )
    (profile / "results.jsonl").write_text(
        json.dumps({"url": PRODUCT_URL, "outcome": "ok", "status": 200}) + "\n",
        encoding="utf-8",
    )
    (profile / "categories.json").write_text(
        json.dumps([{"category": CATEGORY_URL, "pages": [CATEGORY_URL]}]), encoding="utf-8"
    )
    with (profile / "pages.warc.gz").open("wb") as stream:
        writer = WARCWriter(stream, gzip=True)
        _write(writer, "https://www.diy.com/robots.txt", b"User-agent: *\nAllow: /\n", "text/plain")
        listing = f'<a href="{PRODUCT_URL}">A</a><p>Showing 1 of 1 products</p>'
        _write(writer, CATEGORY_URL, listing.encode(), "text/html")
        _write(writer, PRODUCT_URL, product_body, "text/html")


def test_category_profile_import_reaches_the_rule_gate(
    postgres_connection: psycopg.Connection, tmp_path: Path
) -> None:
    module = _load_module()
    profile = tmp_path / "profile"
    _make_profile(profile)

    result = module.create_profile_run(
        postgres_connection, profile=profile, archive_root=tmp_path / "archive"
    )

    assert result.status in {"passed", "failed"}
    assert postgres_connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


def test_cycle_imports_of_one_category_share_a_scope_and_keep_provenance(
    postgres_connection: psycopg.Connection, tmp_path: Path
) -> None:
    module = _load_module()
    first, second = tmp_path / "first", tmp_path / "second"
    _make_profile(first, b"<html>product v1</html>")
    _make_profile(second, b"<html>product v2</html>")

    runs = [
        module.create_profile_run(
            postgres_connection, profile=p, archive_root=tmp_path / "archive", cycle=True
        ).run_id
        for p in (first, second)
    ]

    rows = postgres_connection.execute(
        """
        SELECT scope_hash, context_key, kind, stats -> 'capture' ->> 'capture_archive_sha256'
        FROM scrape_run WHERE id = ANY(%s) ORDER BY started_at
        """,
        (runs,),
    ).fetchall()
    assert runs[0] != runs[1]
    assert rows[0][0] == rows[1][0]
    assert {row[1] for row in rows} == {module.CYCLE_CONTEXT_KEY}
    assert {row[2] for row in rows} == {"scheduled"}
    assert rows[0][3] != rows[1][3] and None not in (rows[0][3], rows[1][3])


def test_wap_cycle_publishes_a_valid_saved_capture_without_network(
    postgres_connection: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.spec_from_file_location("wap_loop", SCRIPT.parent / "wap_loop.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    profile = tmp_path / "profile"
    product = {
        "@type": "Product",
        "name": "Widget",
        "brand": {"name": "Brand"},
        "category": "Widgets",
        "image": "https://media.diy.com/is/image/widget",
        "offers": {
            "@type": "Offer",
            "seller": {"name": "B&Q"},
            "price": "12.50",
            "priceCurrency": "GBP",
            "description": "Home delivery",
            "availability": "https://schema.org/InStock",
        },
    }
    body = f'<script type="application/ld+json">{json.dumps(product)}</script>'.encode()
    _make_profile(profile, body)
    monkeypatch.setenv(
        "DATABASE_URL",
        make_conninfo(os.environ["TEST_DATABASE_URL"], dbname=postgres_connection.info.dbname),
    )

    def already_captured(current, _args, _save):
        assert current["stages_done"] == ["discover", "crawl"]

    monkeypatch.setattr(module, "write_capture", already_captured)
    current = {
        "category": CATEGORY_URL,
        "profile": str(profile),
        "parser_version": module.importer.PARSER_VERSION,
        "stages_done": ["discover", "crawl"],
    }
    module.run_cycle(
        SimpleNamespace(object_root=tmp_path / "archive", audit_model=""),
        {"current": current},
        lambda: None,
    )

    assert current["gate"] == "passed"
    assert postgres_connection.execute(
        "SELECT status FROM scrape_run WHERE id = %s", (current["run_id"],)
    ).fetchone() == ("published",)
    assert postgres_connection.execute("SELECT count(*) FROM product_current").fetchone()[0] == 1
