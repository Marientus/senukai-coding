import importlib.util
import urllib.error
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fetch_cc_fixture.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fetch_cc_fixture", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _warc(http: bytes) -> bytes:
    head = (
        b"WARC/1.0\r\n"
        b"WARC-Type: response\r\n"
        b"Content-Type: application/http; msgtype=response\r\n"
        b"Content-Length: " + str(len(http)).encode() + b"\r\n\r\n"
    )
    return head + http + b"\r\n\r\n"


def test_extract_http_body_plain() -> None:
    http = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 13\r\n\r\n<html></html>"
    assert _load().extract_http_body(_warc(http)) == (200, b"<html></html>")


def test_extract_http_body_dechunks() -> None:
    http = (
        b"HTTP/1.1 404 Not Found\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"5\r\nhello\r\n7;ext=1\r\n, world\r\n0\r\n\r\n"
    )
    assert _load().extract_http_body(_warc(http)) == (404, b"hello, world")


def test_index_cache_reuses_exact_query_and_can_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load()
    monkeypatch.setattr(module, "CACHE_DIR", tmp_path)
    requests: list[str] = []

    def get(url: str) -> bytes:
        requests.append(url)
        return b'{"url":"https://www.diy.com/example","status":"200"}\n'

    monkeypatch.setattr(module, "_get", get)
    args = ("CC-MAIN-2026-47", "www.diy.com/*", 20, ["status:200"])
    expected = module.cdx_query(*args)
    assert module.cdx_query(*args) == expected
    assert len(requests) == 1

    module.cdx_query(*args, refresh=True)
    assert len(requests) == 2
    module.cdx_query(args[0], args[1], 10, args[3])
    module.cdx_query(args[0], args[1], args[2], ["status:404"])
    assert len(requests) == 4


@pytest.mark.parametrize("status", [429, 503])
def test_index_rate_limit_does_not_trigger_automatic_retries(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    module = _load()
    attempts: list[str] = []
    url = "https://index.commoncrawl.org/CC-MAIN-2026-47-index"

    def get_once(url: str, headers: object) -> bytes:
        attempts.append(url)
        raise urllib.error.HTTPError(url, status, "Unavailable", None, None)

    monkeypatch.setattr(module, "_get_once", get_once)
    with pytest.raises(urllib.error.HTTPError):
        module._get(url)
    assert attempts == [url]
