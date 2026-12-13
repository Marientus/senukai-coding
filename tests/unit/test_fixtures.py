import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from fixture_loader import FIXTURES_DIR, MANIFEST_PATH, PAGES_DIR, fixture_meta, load_fixture

REQUIRED = {
    "pdp_first_party": {"common_crawl"},
    "pdp_marketplace": {"common_crawl"},
    "pdp_discounted": {"common_crawl"},
    "category_page": {"common_crawl"},
    "robots_txt": {"common_crawl", "reconstructed"},
    "pdp_aggregateoffer_synthetic": {"synthetic"},
    "refusal_503_maintenance": {"synthetic"},
    "refusal_200_challenge": {"synthetic"},
}
# Live product pages archived by scripts/live_profile.py (2026-12-12), one per profiled case.
LIVE_PDPS = {
    "pdp_live_mp_discount_active",
    "pdp_live_mp_discount_expired",
    "pdp_live_mp_was_price",
    "pdp_live_first_party",
    "pdp_live_first_party_was_price",
    "pdp_live_aggregateoffer_multi_seller",
    "pdp_live_sold_out",
    "pdp_live_invalid_gtin",
    "pdp_live_id_not_gtin",
    "pdp_live_basket_promotion",
}
KEYS = {"file", "kind", "source", "url", "captured_at", "sha256", "cc", "notes"}
SOURCES = {"common_crawl", "synthetic", "reconstructed", "live_profile"}


def _manifest() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(MANIFEST_PATH.read_bytes())
    return data


def test_every_manifest_entry_exists_and_checksum_matches() -> None:
    for name, entry in _manifest().items():
        path = FIXTURES_DIR / entry["file"]
        assert path.is_file(), name
        load_fixture(name)  # verifies the checksum of the (decompressed) page
        assert entry.keys() >= KEYS, name
        assert entry["kind"] in {"pdp", "category", "robots", "refusal"}
        assert entry["source"] in SOURCES, name
        assert (entry["cc"] is not None) == (entry["source"] == "common_crawl"), name
        if entry["source"] == "live_profile":
            assert entry["warc"]["record_id"].startswith("<urn:uuid:"), name
            assert entry["http_status"] == 200, name


def test_live_fixtures_present_and_gzipped() -> None:
    manifest = _manifest()
    for name in LIVE_PDPS:
        assert manifest[name]["source"] == "live_profile", name
        assert manifest[name]["file"].endswith(".html.gz"), name
        assert b'"@type":"Product"' in load_fixture(name), name


def test_load_fixture_decompresses_gzip_and_checks_decoded_bytes(tmp_path: Path) -> None:
    (tmp_path / "pages").mkdir()
    (tmp_path / "pages" / "x.html.gz").write_bytes(gzip.compress(b"<html>ok</html>"))
    entry = {"file": "pages/x.html.gz", "sha256": hashlib.sha256(b"<html>ok</html>").hexdigest()}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"x": entry}))
    assert load_fixture("x", manifest_path=manifest) == b"<html>ok</html>"


def test_no_orphan_pages() -> None:
    listed = {entry["file"] for entry in _manifest().values()}
    on_disk = {f"pages/{p.name}" for p in PAGES_DIR.iterdir() if p.is_file()}
    assert on_disk - listed == set()


def test_required_fixtures_present_with_expected_source() -> None:
    manifest = _manifest()
    for name, sources in REQUIRED.items():
        assert name in manifest, name
        assert manifest[name]["source"] in sources, name


def test_synthetic_files_are_labelled_in_file() -> None:
    for name, entry in _manifest().items():
        if entry["source"] in {"synthetic", "reconstructed"}:
            head = load_fixture(name)[:500].decode("utf-8").upper()
            assert entry["source"].upper() in head, name


def test_refusal_entries_carry_http_status() -> None:
    assert fixture_meta("refusal_503_maintenance")["http_status"] == 503
    assert fixture_meta("refusal_200_challenge")["http_status"] == 200
    assert b"application/ld+json" not in load_fixture("refusal_200_challenge")


def test_fixture_bytes_pytest_fixture_loads_by_name(fixture_bytes: Any) -> None:
    assert b"5093300964863" in fixture_bytes("pdp_aggregateoffer_synthetic")


def test_load_fixture_unknown_name_raises_key_error() -> None:
    with pytest.raises(KeyError):
        load_fixture("nope")


def test_load_fixture_tampered_checksum_raises_value_error(tmp_path: Path) -> None:
    (tmp_path / "pages").mkdir()
    page = tmp_path / "pages" / "x.html"
    page.write_bytes(b"<html></html>")
    manifest = tmp_path / "manifest.json"
    entry = {
        "file": "pages/x.html",
        "kind": "pdp",
        "source": "synthetic",
        "url": None,
        "captured_at": None,
        "sha256": "0" * 64,
        "cc": None,
        "notes": "",
    }
    manifest.write_text(json.dumps({"x": entry}))
    with pytest.raises(ValueError):
        load_fixture("x", manifest_path=manifest)
    entry["sha256"] = hashlib.sha256(b"<html></html>").hexdigest()
    manifest.write_text(json.dumps({"x": entry}))
    assert load_fixture("x", manifest_path=manifest) == b"<html></html>"
