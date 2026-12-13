import pytest
from fixture_loader import load_fixture

from bqscraper.refusals import is_refusal


@pytest.mark.parametrize("status", [403, 429, 503])
def test_refusal_statuses_are_detected(status: int) -> None:
    assert is_refusal(status, b"")


@pytest.mark.parametrize("status", [200, 404, 410, 500, 502, 504])
def test_other_statuses_are_not_refusal_by_status_alone(status: int) -> None:
    assert not is_refusal(status, b"<html>ordinary response</html>")


def test_http_200_challenge_fixture_is_detected() -> None:
    assert is_refusal(200, load_fixture("refusal_200_challenge"))


def test_product_fixture_is_not_mistaken_for_a_challenge(fixture_bytes) -> None:
    assert not is_refusal(200, fixture_bytes("pdp_first_party"))
