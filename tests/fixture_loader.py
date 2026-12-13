"""Load saved pages from tests/fixtures/pages, verifying checksums from the manifest."""

import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
MANIFEST_PATH = FIXTURES_DIR / "manifest.json"
PAGES_DIR = FIXTURES_DIR / "pages"


def _read_manifest(manifest_path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(manifest_path.read_bytes())
    return data


def fixture_meta(name: str, manifest_path: Path = MANIFEST_PATH) -> dict[str, Any]:
    entry: dict[str, Any] = _read_manifest(manifest_path)[name]
    return entry


def load_fixture(name: str, manifest_path: Path = MANIFEST_PATH) -> bytes:
    """Page bytes; `.gz` files are decompressed and the checksum covers the decoded page."""
    entry = fixture_meta(name, manifest_path)
    data: bytes = (manifest_path.parent / entry["file"]).read_bytes()
    if entry["file"].endswith(".gz"):
        data = gzip.decompress(data)
    actual = hashlib.sha256(data).hexdigest()
    if actual != entry["sha256"]:
        raise ValueError(f"fixture {name!r}: sha256 {actual} != manifest {entry['sha256']}")
    return data
