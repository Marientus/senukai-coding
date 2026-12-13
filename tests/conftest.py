from collections.abc import Callable

import pytest
from fixture_loader import load_fixture


@pytest.fixture
def fixture_bytes() -> Callable[..., bytes]:
    return load_fixture
