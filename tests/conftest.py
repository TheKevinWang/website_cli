import tempfile
from pathlib import Path


def pytest_configure(config):
    if not config.option.basetemp:
        root = Path(__file__).resolve().parents[1] / ".work" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        config.option.basetemp = tempfile.mkdtemp(prefix="run-", dir=root)
