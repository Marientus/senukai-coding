import gzip
import importlib.util
import json
import random
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from fixture_loader import fixture_meta, load_fixture
from warcio.archiveiterator import ArchiveIterator

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "live_profile.py"


@pytest.fixture(scope="module")
def lp() -> ModuleType:
    spec = importlib.util.spec_from_file_location("live_profile", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PDP = "https://www.diy.com/departments/diall-beige-masking-tape-l-50m-w-48mm/1718562_BQ.prd"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (PDP, PDP),
        (PDP + "?skuId=1#reviews", PDP),
        (PDP.replace("https://", "http://"), PDP),
        ("https://www.diy.com/heating-plumbing-cooling/air-treatment/cooling.cat", None),
        ("https://www.diy.com/departments/x/1718562_BQ.prd/reviews", None),
        ("https://evil.example/departments/x/1718562_BQ.prd", None),
    ],
)
def test_normalise_pdp_url(lp: ModuleType, raw: str, expected: str | None) -> None:
    assert lp.normalise_pdp_url(raw) == expected


def test_sample_urls_is_deterministic_and_deduplicated(lp: ModuleType) -> None:
    urls = [f"{PDP[:-11]}{i}_BQ.prd" for i in range(50)] * 2
    first = lp.sample_urls(urls, 10, seed=7)
    assert first == lp.sample_urls(list(reversed(urls)), 10, seed=7)
    assert len(first) == len(set(first)) == 10
    assert lp.sample_urls(urls[:3], 10, seed=7) == sorted(set(urls[:3]))


@pytest.mark.parametrize(
    ("fixture", "status", "outcome"),
    [
        ("pdp_first_party", 200, "ok"),
        ("refusal_200_challenge", 200, "refused"),
        ("refusal_503_maintenance", 503, "refused"),
    ],
)
def test_classify_fixtures(lp: ModuleType, fixture: str, status: int, outcome: str) -> None:
    assert lp.classify(status, load_fixture(fixture)) == outcome


@pytest.mark.parametrize(
    ("status", "body", "outcome"),
    [
        (403, b"", "refused"),
        (429, b"", "refused"),
        (404, b"<html>not here</html>", "not_found"),
        (410, b"", "not_found"),
        (500, b"", "transient"),
        (200, b"<html><body>plain page</body></html>", "no_product_data"),
    ],
)
def test_classify_status_codes(lp: ModuleType, status: int, body: bytes, outcome: str) -> None:
    assert lp.classify(status, body) == outcome


def test_classify_challenge_before_product_markup(lp: ModuleType) -> None:
    assert lp.classify(200, b'{"@type":"Product"} Just a moment...') == "refused"


def test_should_stop(lp: ModuleType) -> None:
    # a refusal stops only after the allowed cooldowns are used up
    assert lp.should_stop("refused", consecutive_transient=0, consecutive_refused=1) is False
    assert lp.should_stop("refused", consecutive_transient=0, consecutive_refused=3) is False
    assert lp.should_stop("refused", consecutive_transient=0, consecutive_refused=4) is True
    assert lp.should_stop("transient", consecutive_transient=3, consecutive_refused=0) is True
    assert lp.should_stop("transient", consecutive_transient=2, consecutive_refused=0) is False
    assert lp.should_stop("not_found", consecutive_transient=0, consecutive_refused=0) is False


def test_should_stop_immediately_when_cooldowns_disabled(lp: ModuleType) -> None:
    assert lp.should_stop("refused", 0, consecutive_refused=1, max_cooldowns=0) is True


@pytest.mark.parametrize(
    ("attempt", "low", "high"), [(1, 300, 450), (2, 600, 900), (3, 1200, 1800)]
)
def test_cooldown_backs_off_exponentially_with_jitter(
    lp: ModuleType, attempt: int, low: float, high: float
) -> None:
    rng = random.Random(7)
    waits = [lp.cooldown_seconds(attempt, None, rng) for _ in range(200)]
    assert all(low <= w <= high for w in waits)
    assert len({round(w) for w in waits}) > 10  # jittered, not a fixed value


def test_cooldown_honours_a_longer_retry_after(lp: ModuleType) -> None:
    rng = random.Random(7)
    assert lp.cooldown_seconds(1, 3600.0, rng) == 3600.0
    assert 300 <= lp.cooldown_seconds(1, 10.0, rng) <= 450  # never shorter than our own floor


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("120", 120.0),
        ("garbage", None),
        ("-5", None),
        ("Sat, 12 Dec 2026 17:05:00 GMT", 180.0),
    ],
)
def test_parse_retry_after(lp: ModuleType, value: str | None, expected: float | None) -> None:
    now = datetime(2026, 12, 12, 17, 2, 0, tzinfo=UTC)
    assert lp.parse_retry_after(value, now) == expected


def test_pace_slows_after_a_refusal_up_to_a_cap(lp: ModuleType) -> None:
    assert lp.slowed_delay(5.0) == 10.0
    assert lp.slowed_delay(40.0) == 60.0


def test_robots_rules_from_real_capture(lp: ModuleType) -> None:
    robots = load_fixture("robots_txt").decode("utf-8")
    assert fixture_meta("robots_txt")["url"] == "https://www.diy.com/robots.txt"
    assert lp.robots_allows(robots, PDP) is True
    assert lp.robots_allows(robots, "https://www.diy.com/search?term=paint") is False


def test_next_delay_respects_minimum(lp: ModuleType) -> None:
    rng = random.Random(1)
    delays = [lp.next_delay(5.0, 2.0, rng) for _ in range(50)]
    assert all(5.0 <= d <= 7.0 for d in delays)
    with pytest.raises(ValueError):
        lp.next_delay(0.5, 0.0, rng)
    assert lp.next_delay(1.0, 0.0, rng) == 1.0  # robots.txt Crawl-delay: 1 is the floor


def test_clean_headers_matches_decoded_body(lp: ModuleType) -> None:
    headers = {
        "content-type": "text/html",
        "content-encoding": "br",
        "transfer-encoding": "chunked",
        "content-length": "999",
    }
    cleaned = dict(lp.clean_headers(headers, body_length=42))
    assert cleaned == {"content-type": "text/html", "content-length": "42"}


def test_write_record_round_trips_through_warcio(lp: ModuleType, tmp_path: Path) -> None:
    warc = tmp_path / "pages.warc.gz"
    body = b"<html>hello</html>"
    with warc.open("ab") as handle:
        lp.write_response_record(handle, PDP, 200, {"content-type": "text/html"}, body)
        lp.write_response_record(handle, PDP + "x", 404, {}, b"")
    with warc.open("rb") as handle:
        records = [r for r in ArchiveIterator(handle) if r.rec_type == "response"]
    assert [r.rec_headers.get_header("WARC-Target-URI") for r in records] == [PDP, PDP + "x"]
    assert records[0].http_headers.get_statuscode() == "200"
    with warc.open("rb") as handle:
        first = next(r for r in ArchiveIterator(handle) if r.rec_type == "response")
        assert first.content_stream().read() == body
    assert gzip.decompress(warc.read_bytes())  # every record is a valid gzip member


def test_load_done_supports_resume(lp: ModuleType, tmp_path: Path) -> None:
    results = tmp_path / "results.jsonl"
    assert lp.load_done(results) == set()
    lines = [
        {"url": PDP, "outcome": "ok"},
        {"url": PDP + "t", "outcome": "transient"},
        {"url": PDP + "r", "outcome": "refused"},
        {"url": PDP + "n", "outcome": "not_found"},
    ]
    results.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    # refused and transient outcomes are retried on the next run
    assert lp.load_done(results) == {PDP, PDP + "n"}


def test_crawl_returns_failure_when_requested_urls_remain_transient(
    lp: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from argparse import Namespace
    from types import SimpleNamespace

    import playwright.sync_api

    class _Browser:
        def new_context(self) -> "_Browser":
            return self

        def new_page(self) -> "_Browser":
            return self

        def route(self, *_: object) -> None:
            pass

        def goto(self, url: str, **_: object) -> SimpleNamespace:
            status = 200 if url.endswith("/robots.txt") else 500
            body = b"User-agent: *\nAllow: /\n" if status == 200 else b"temporary failure"
            return SimpleNamespace(
                status=status,
                url=url,
                headers={},
                body=lambda: body,
            )

        def close(self) -> None:
            pass

    browser = _Browser()

    class _Playwright:
        chromium = SimpleNamespace(launch=lambda **_: browser)

        def __enter__(self) -> "_Playwright":
            return self

        def __exit__(self, *_: object) -> None:
            pass

    requested = [PDP, PDP + "x", PDP + "y", PDP + "z"]
    outcomes: dict[str, str] = {}
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", _Playwright)
    monkeypatch.setattr(lp, "load_done", lambda _: set())
    monkeypatch.setattr(lp, "read_url_list", lambda _: requested)
    monkeypatch.setattr(
        lp,
        "_append_result",
        lambda _path, row: outcomes.update({row["url"]: row["outcome"]}),
    )
    monkeypatch.setattr(lp, "final_outcomes", lambda _: outcomes)
    monkeypatch.setattr(lp.time, "sleep", lambda _: None)

    result = lp.cmd_crawl(
        Namespace(
            out=str(tmp_path),
            urls="unused",
            max=2,
            delay=1,
            jitter=0,
            channel="chrome",
            headless=False,
            operator="",
            max_cooldowns=3,
        )
    )

    assert result == 1


def test_final_outcome_is_the_latest_attempt(lp: ModuleType, tmp_path: Path) -> None:
    results = tmp_path / "results.jsonl"
    lines = [{"url": PDP, "outcome": "refused"}, {"url": PDP, "outcome": "ok"}]
    results.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    assert lp.final_outcomes(results) == {PDP: "ok"}
    assert lp.load_done(results) == {PDP}


def test_read_url_list_accepts_json_and_text(lp: ModuleType, tmp_path: Path) -> None:
    as_json = tmp_path / "urls.json"
    as_json.write_text(json.dumps({"urls": [PDP]}), encoding="utf-8")
    as_text = tmp_path / "urls.txt"
    as_text.write_text(f"# comment\n{PDP}\n\n", encoding="utf-8")
    assert lp.read_url_list(as_json) == [PDP]
    assert lp.read_url_list(as_text) == [PDP]


@pytest.mark.parametrize(
    ("resource_type", "allowed"),
    [
        ("document", True),
        ("script", False),
        ("xhr", False),
        ("fetch", False),
        ("stylesheet", False),
    ],
)
def test_only_the_html_document_is_requested(
    lp: ModuleType, resource_type: str, allowed: bool
) -> None:
    assert lp.is_allowed_resource(resource_type) is allowed


def _plp(ids: range, total: int) -> bytes:
    flat = [
        {"_1": 2},
        "loaderData",
        {"_3": 4},
        "routes/plp",
        {"_5": 6},
        "lister",
        {"_7": 8},
        "meta",
        {"_9": 10},
        "paging",
        {"_11": 12, "_13": 14, "_15": 16},
        "firstRecord",
        1,
        "lastRecord",
        len(ids),
        "totalResults",
        total,
    ]
    state = json.dumps(json.dumps(flat) + "\n")
    links = "".join(f'<a href="/departments/widget/{n}_BQ.prd">Widget</a>' for n in ids)
    script = f"<script>window.__reactRouterContext.streamController.enqueue({state});</script>"
    return f"<html><body>{links}{script}</body></html>".encode()


class _FakeResponse:
    def __init__(self, url: str, body: bytes) -> None:
        self.url, self.status, self._body = url, 200, body
        self.headers = {"content-type": "text/html; charset=utf-8"}

    def body(self) -> bytes:
        return self._body


class _FakeBrowser:
    def __init__(self, pages: dict[str, bytes], visited: list[str]) -> None:
        self._pages, self._visited = pages, visited

    def new_context(self) -> "_FakeBrowser":
        return self

    def new_page(self) -> "_FakeBrowser":
        return self

    def route(self, *_: object) -> None:
        pass

    def goto(self, url: str, **_: object) -> _FakeResponse:
        self._visited.append(url)
        return _FakeResponse(url, self._pages[url])

    def close(self) -> None:
        pass


def _run_discover(
    lp: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pages: dict[str, bytes],
    extra: list[str],
) -> tuple[int, list[str]]:
    import playwright.sync_api

    visited: list[str] = []
    pages = {"https://www.diy.com/robots.txt": b"User-agent: *\nAllow: /\n", **pages}
    browser = _FakeBrowser(pages, visited)

    class _Playwright:
        chromium = type("Chromium", (), {"launch": staticmethod(lambda **_: browser)})

        def __enter__(self) -> "_Playwright":
            return self

        def __exit__(self, *_: object) -> None:
            pass

    monkeypatch.setattr(playwright.sync_api, "sync_playwright", _Playwright)
    monkeypatch.setattr(lp.time, "sleep", lambda _: None)
    argv = ["discover", "--out", str(tmp_path), "--delay", str(lp.MIN_DELAY_S), *extra]
    for url in pages:
        if url.endswith(".cat"):
            argv += ["--category", url]
    return lp.main(argv), visited


def test_discover_skips_landing_pages_and_stops_at_target(
    lp: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    landing = "https://www.diy.com/security.cat"
    first = "https://www.diy.com/security/cameras.cat"
    second = "https://www.diy.com/security/alarms.cat"
    code, visited = _run_discover(
        lp,
        monkeypatch,
        tmp_path,
        {
            landing: b'<a href="/departments/promo/9_BQ.prd">Promo</a>',
            first: _plp(range(100, 103), total=3),
            second: _plp(range(200, 202), total=2),
        },
        ["--target-products", "3"],
    )

    assert code == 0
    assert second not in visited
    categories = json.loads((tmp_path / "categories.json").read_text(encoding="utf-8"))
    assert [c["category"] for c in categories] == [first]
    manifest = json.loads((tmp_path / "urls.json").read_text(encoding="utf-8"))
    assert manifest["categories"] == [first]
    assert len(manifest["urls"]) == 3


def test_discover_fails_when_a_category_is_not_fully_walked(
    lp: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    category = "https://www.diy.com/security/cameras.cat"
    code, _ = _run_discover(
        lp, monkeypatch, tmp_path, {category: _plp(range(100, 103), total=10)}, []
    )

    assert code == 1
