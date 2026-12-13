import pytest

from bqscraper.runner import _category_seeds


@pytest.mark.parametrize(
    "url",
    [
        "http://www.diy.com/tools.cat",
        "https://example.com/tools.cat",
        "https://www.diy.com/tools.cat?page=2",
        "https://www.diy.com/departments/tools/12345_BQ.prd",
    ],
)
def test_category_seeds_reject_non_bare_diy_category_urls(url: str) -> None:
    with pytest.raises(ValueError, match="bare https://www.diy.com"):
        _category_seeds((url,))


def test_category_seeds_require_unique_categories() -> None:
    with pytest.raises(ValueError, match="duplicate category URL"):
        _category_seeds(("https://www.diy.com/tools.cat", "https://www.diy.com/tools.cat"))


def test_category_seeds_reject_empty_scope() -> None:
    with pytest.raises(ValueError, match="at least one"):
        _category_seeds(())
