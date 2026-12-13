import subprocess
import sys

import bqscraper


def test_package_exposes_version_string() -> None:
    assert isinstance(bqscraper.__version__, str)
    assert bqscraper.__version__


def test_module_entrypoint_prints_version() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "bqscraper", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert bqscraper.__version__ in result.stdout
