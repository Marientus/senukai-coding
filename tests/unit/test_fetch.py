import pytest

from bqscraper.fetch import FetchError, ReplayFetcher, WarcLog, read_warc_page


def test_replay_serves_the_latest_capture_of_each_url(tmp_path) -> None:
    path = tmp_path / "pages.warc.gz"
    warc = WarcLog(path)
    warc.write("https://www.diy.com/a.cat", 503, "text/html", b"busy")
    retry = warc.write("https://www.diy.com/a.cat", 200, "text/html", b"<html>ok</html>")
    warc.write("https://www.diy.com/robots.txt", 200, "text/plain", b"User-agent: *")
    warc.close()

    page = ReplayFetcher(path).fetch("https://www.diy.com/a.cat")

    assert (page.status, page.body, page.warc_offset) == (200, b"<html>ok</html>", retry)
    assert read_warc_page(path, retry).body == b"<html>ok</html>"


def test_read_past_the_end_of_a_warc_reports_a_fetch_error(tmp_path) -> None:
    path = tmp_path / "pages.warc.gz"
    warc = WarcLog(path)
    warc.write("https://www.diy.com/a.cat", 200, "text/html", b"<html>ok</html>")
    warc.close()

    with pytest.raises(FetchError, match="no HTTP response at WARC offset"):
        read_warc_page(path, path.stat().st_size)
