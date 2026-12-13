"""Fetch one page from Common Crawl and save it as a test fixture.

Only talks to index.commoncrawl.org and data.commoncrawl.org, never to the origin site.

    uv run python scripts/fetch_cc_fixture.py list --crawl CC-MAIN-2026-47 \\
        --url "www.diy.com/departments/*" --limit 50
    uv run python scripts/fetch_cc_fixture.py fetch --crawl CC-MAIN-2026-47 \\
        --url "https://www.diy.com/..." --name pdp_marketplace --kind pdp --notes "..."
"""

import argparse
import gzip
import hashlib
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

USER_AGENT = "bqscraper-fixture-builder (take-home exercise)"
INDEX_HOST = "https://index.commoncrawl.org"
DATA_HOST = "https://data.commoncrawl.org"
ALLOWED_HOSTS = ("index.commoncrawl.org", "data.commoncrawl.org")
FIXTURES_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
MANIFEST_PATH = FIXTURES_DIR / "manifest.json"
MIN_INTERVAL_S = 1.0
# Downloaded records are cached so re-running with different --require/--reject costs nothing.
CACHE_DIR = Path(__file__).resolve().parents[1] / ".cc_cache"

_last_request = [0.0]


def _split_headers(data: bytes) -> tuple[list[bytes], bytes]:
    head, sep, rest = data.partition(b"\r\n\r\n")
    if not sep:
        raise ValueError("no header terminator found")
    return head.split(b"\r\n"), rest


def _header(lines: list[bytes], name: bytes) -> bytes | None:
    for line in lines[1:]:
        key, _, value = line.partition(b":")
        if key.strip().lower() == name.lower():
            return value.strip()
    return None


def _dechunk(data: bytes) -> bytes:
    out = bytearray()
    pos = 0
    while True:
        eol = data.index(b"\r\n", pos)
        size = int(data[pos:eol].split(b";", 1)[0].strip(), 16)
        if size == 0:
            return bytes(out)
        start = eol + 2
        out += data[start : start + size]
        pos = start + size + 2


def extract_http_body(warc_record: bytes) -> tuple[int, bytes]:
    """Return (HTTP status, body) from an uncompressed WARC response record."""
    warc_lines, block = _split_headers(warc_record)
    length = _header(warc_lines, b"Content-Length")
    if length is not None:
        block = block[: int(length)]
    http_lines, body = _split_headers(block)
    status = int(http_lines[0].split()[1])
    if b"chunked" in (_header(http_lines, b"Transfer-Encoding") or b"").lower():
        body = _dechunk(body)
    content_encoding = (_header(http_lines, b"Content-Encoding") or b"").lower()
    if content_encoding in (b"gzip", b"x-gzip"):
        body = gzip.decompress(body)
    elif content_encoding == b"deflate":
        body = zlib.decompress(body)
    return status, body


def _get(url: str, headers: dict[str, str] | None = None, retries: int = 6) -> bytes:
    for attempt in range(retries):
        try:
            return _get_once(url, headers)
        except urllib.error.HTTPError as exc:
            host = urllib.parse.urlsplit(url).hostname
            if host == "index.commoncrawl.org" and exc.code in (429, 503):
                print(
                    f"Common Crawl index returned HTTP {exc.code}; stop and wait before retrying.",
                    file=sys.stderr,
                )
                raise
            if exc.code < 500 or attempt == retries - 1:
                raise
            print(f"HTTP {exc.code}, retrying in {5 * (attempt + 1)}s", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    raise AssertionError("unreachable")


def _get_once(url: str, headers: dict[str, str] | None) -> bytes:
    host = urllib.parse.urlsplit(url).hostname
    if host not in ALLOWED_HOSTS:
        raise ValueError(f"refusing to contact {host}")
    wait = _last_request[0] + MIN_INTERVAL_S - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data: bytes = response.read()
            return data
    finally:
        _last_request[0] = time.monotonic()


def cdx_query(
    crawl: str,
    url: str,
    limit: int = 50,
    filters: list[str] | None = None,
    *,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    params = [("url", url), ("output", "json"), ("limit", str(limit))]
    params += [("filter", f) for f in filters or []]
    query_url = f"{INDEX_HOST}/{crawl}-index?{urllib.parse.urlencode(params)}"
    key = hashlib.sha256(query_url.encode()).hexdigest()
    cached = CACHE_DIR / f"index-{key}.jsonl"
    raw = cached.read_bytes() if cached.exists() and not refresh else _get(query_url)
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    if not cached.exists() or refresh:
        CACHE_DIR.mkdir(exist_ok=True)
        cached.write_bytes(raw)
    return rows


def fetch_record(filename: str, offset: int, length: int) -> bytes:
    key = hashlib.sha256(f"{filename}:{offset}:{length}".encode()).hexdigest()[:24]
    cached = CACHE_DIR / f"{key}.warc.gz"
    if cached.exists():
        return gzip.decompress(cached.read_bytes())
    byte_range = f"bytes={offset}-{offset + length - 1}"
    raw = _get(f"{DATA_HOST}/{filename}", {"Range": byte_range})
    CACHE_DIR.mkdir(exist_ok=True)
    cached.write_bytes(raw)
    return gzip.decompress(raw)


def captured_at(cdx_timestamp: str) -> str:
    parsed = datetime.strptime(cdx_timestamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_manifest(name: str, entry: dict[str, Any], manifest_path: Path = MANIFEST_PATH) -> None:
    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_bytes())
    manifest[name] = entry
    text = json.dumps(dict(sorted(manifest.items())), indent=2, ensure_ascii=False) + "\n"
    manifest_path.write_bytes(text.encode("utf-8"))


def save_fixture(
    name: str,
    body: bytes,
    *,
    kind: str,
    url: str,
    timestamp: str,
    cc: dict[str, Any],
    notes: str,
    suffix: str = ".html",
) -> Path:
    path = FIXTURES_DIR / "pages" / f"{name}{suffix}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    entry = {
        "file": f"pages/{path.name}",
        "kind": kind,
        "source": "common_crawl",
        "url": url,
        "captured_at": captured_at(timestamp),
        "sha256": hashlib.sha256(body).hexdigest(),
        "cc": cc,
        "notes": notes,
    }
    upsert_manifest(name, entry)
    return path


def _cmd_list(args: argparse.Namespace) -> int:
    for row in cdx_query(args.crawl, args.url, args.limit, args.filter):
        print(row.get("status"), row.get("mime"), row["timestamp"], row["url"])
    return 0


def _cmd_fetch(args: argparse.Namespace) -> int:
    rows = [r for r in cdx_query(args.crawl, args.url, 10) if r.get("status") == "200"]
    if not rows:
        print(f"no 200 capture for {args.url} in {args.crawl}", file=sys.stderr)
        return 1
    row = rows[-1]
    offset, length = int(row["offset"]), int(row["length"])
    status, body = extract_http_body(fetch_record(row["filename"], offset, length))
    if status != 200:
        print(f"unexpected HTTP status {status}", file=sys.stderr)
        return 1
    if args.require and args.require.encode() not in body:
        print(f"body lacks required marker {args.require!r}; not saved", file=sys.stderr)
        return 1
    if args.reject and args.reject.encode() in body:
        print(f"body contains rejected marker {args.reject!r}; not saved", file=sys.stderr)
        return 1
    cc = {"crawl": args.crawl, "filename": row["filename"], "offset": offset, "length": length}
    path = save_fixture(
        args.name,
        body,
        kind=args.kind,
        url=row["url"],
        timestamp=row["timestamp"],
        cc=cc,
        notes=args.notes,
        suffix=args.suffix,
    )
    print(f"saved {path} ({len(body)} bytes)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Save a Common Crawl capture as a test fixture.")
    sub = parser.add_subparsers(dest="command", required=True)
    lst = sub.add_parser("list", help="list CDX captures for a URL pattern")
    lst.add_argument("--crawl", required=True)
    lst.add_argument("--url", required=True)
    lst.add_argument("--limit", type=int, default=50)
    lst.add_argument("--filter", action="append", default=[])
    lst.set_defaults(func=_cmd_list)
    fetch = sub.add_parser("fetch", help="download one capture and save it as a fixture")
    fetch.add_argument("--crawl", required=True)
    fetch.add_argument("--url", required=True)
    fetch.add_argument("--name", required=True)
    fetch.add_argument("--kind", required=True, choices=["pdp", "category", "robots", "refusal"])
    fetch.add_argument("--notes", default="")
    fetch.add_argument("--suffix", default=".html")
    fetch.add_argument("--require", help="fail unless the body contains this text")
    fetch.add_argument("--reject", help="fail if the body contains this text")
    fetch.set_defaults(func=_cmd_fetch)
    args = parser.parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
