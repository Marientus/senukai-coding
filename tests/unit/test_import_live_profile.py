from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC
from io import BytesIO
from pathlib import Path
from types import ModuleType

import pytest
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from bqscraper.parse.listing import parse_listing

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "import_live_profile.py"
PRODUCT_URL = "https://www.diy.com/departments/tools/12345_BQ.prd"
REFUSED_URL = "https://www.diy.com/departments/tools/67890_BQ.prd"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("import_live_profile", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["import_live_profile"] = module
    spec.loader.exec_module(module)
    return module


def _write_response(
    writer: WARCWriter,
    url: str,
    body: bytes,
    content_type: str,
    *,
    status: int = 200,
) -> None:
    headers = StatusAndHeaders(
        f"{status} {'OK' if status == 200 else 'Service Unavailable'}",
        [("Content-Type", content_type), ("Content-Length", str(len(body)))],
        protocol="HTTP/1.1",
    )
    writer.write_record(
        writer.create_warc_record(
            url,
            "response",
            payload=BytesIO(body),
            http_headers=headers,
        )
    )


def _profile(directory: Path, *, outcome: str = "ok") -> None:
    directory.mkdir()
    (directory / "urls.json").write_text(
        json.dumps({"source": "test sample", "urls": [PRODUCT_URL, REFUSED_URL]}),
        encoding="utf-8",
    )
    (directory / "results.jsonl").write_text(
        "\n".join(
            (
                json.dumps({"url": PRODUCT_URL, "outcome": "ok", "status": 200}),
                json.dumps(
                    {
                        "url": REFUSED_URL,
                        "outcome": outcome,
                        "status": 200 if outcome == "ok" else 503,
                    }
                ),
            )
        )
        + "\n",
        encoding="utf-8",
    )
    with (directory / "pages.warc.gz").open("wb") as stream:
        writer = WARCWriter(stream, gzip=True)
        _write_response(
            writer,
            "https://www.diy.com/robots.txt",
            b"User-agent: *\nAllow: /\n",
            "text/plain",
        )
        _write_response(writer, PRODUCT_URL, b"<html>product</html>", "text/html")
        if outcome == "ok":
            _write_response(
                writer,
                REFUSED_URL,
                b"blocked",
                "text/html",
                status=503,
            )
            _write_response(writer, REFUSED_URL, b"<html>product 2</html>", "text/html")


def test_manifest_listing_is_explicitly_bounded_to_supplied_urls() -> None:
    module = _load()
    category_url, body = module.build_manifest_listing((PRODUCT_URL,))
    parsed = parse_listing(body, category_url)

    assert category_url.endswith(".cat")
    assert parsed.product_urls == (PRODUCT_URL,)
    assert parsed.advertised_total == parsed.displayed_count == 1
    assert parsed.terminal_evidence == "advertised_total_reached"


def test_load_profile_requires_successful_result_and_archived_robots(
    tmp_path: Path,
) -> None:
    module = _load()
    profile = tmp_path / "profile"
    _profile(profile)

    bundle = module.load_profile(profile)

    assert bundle.urls == (PRODUCT_URL, REFUSED_URL)
    assert bundle.responses[PRODUCT_URL].body == b"<html>product</html>"
    assert bundle.excluded_urls == ()
    assert bundle.captured_at[PRODUCT_URL].tzinfo == UTC
    assert bundle.robots_hash

    failed_profile = tmp_path / "failed"
    _profile(failed_profile, outcome="refused")
    with pytest.raises(ValueError, match="successful live capture"):
        module.load_profile(failed_profile)

    partial = module.load_profile(failed_profile, successful_only=True)
    assert partial.urls == (PRODUCT_URL,)
    assert partial.excluded_urls == (REFUSED_URL,)


CATEGORY_URL = "https://www.diy.com/departments/tools.cat"


def _category_profile(directory: Path, listing: str) -> None:
    _profile(directory)
    (directory / "categories.json").write_text(
        json.dumps([{"category": CATEGORY_URL, "pages": [CATEGORY_URL]}]), encoding="utf-8"
    )
    with (directory / "pages.warc.gz").open("ab") as stream:
        _write_response(WARCWriter(stream, gzip=True), CATEGORY_URL, listing.encode(), "text/html")


def test_load_profile_uses_complete_captured_category(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    _category_profile(
        profile,
        f'<a href="{PRODUCT_URL}">A</a><a href="{REFUSED_URL}">B</a><p>Showing 2 of 2 products</p>',
    )

    bundle = _load().load_profile(profile)

    assert [category.pages for category in bundle.categories] == [(CATEGORY_URL,)]
    assert CATEGORY_URL in bundle.responses


def test_load_profile_refuses_partially_captured_category(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    _category_profile(
        profile,
        f'<a href="{PRODUCT_URL}">A</a><a href="{CATEGORY_URL}?page=2">Next</a>'
        "<p>Showing 1 of 2 products</p>",
    )

    with pytest.raises(ValueError, match="not fully discovered"):
        _load().load_profile(profile)


def test_definitive_product_failures_are_replayed_only_when_requested(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "urls.json").write_text(
        json.dumps({"source": "test", "urls": [PRODUCT_URL, REFUSED_URL]}), encoding="utf-8"
    )
    (profile / "results.jsonl").write_text(
        json.dumps({"url": PRODUCT_URL, "outcome": "ok", "status": 200})
        + "\n"
        + json.dumps({"url": REFUSED_URL, "outcome": "not_found", "status": 404})
        + "\n",
        encoding="utf-8",
    )
    with (profile / "pages.warc.gz").open("wb") as stream:
        writer = WARCWriter(stream, gzip=True)
        _write_response(
            writer, "https://www.diy.com/robots.txt", b"User-agent: *\nAllow: /\n", "text/plain"
        )
        _write_response(writer, PRODUCT_URL, b"<html>product</html>", "text/html")
        _write_response(writer, REFUSED_URL, b"gone", "text/html", status=404)

    module = _load()
    with pytest.raises(ValueError, match="successful live capture"):
        module.load_profile(profile)

    bundle = module.load_profile(profile, include_definitive_failures=True)
    assert bundle.urls == (PRODUCT_URL, REFUSED_URL)
    assert bundle.responses[REFUSED_URL].status == 404
