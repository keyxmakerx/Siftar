from __future__ import annotations

import io
import os
from pathlib import Path

import pytest

os.environ["SIFTAR_LOG_STRICT"] = "1"

from siftar import safelog  # noqa: E402
from siftar.config import Config  # noqa: E402
from siftar.db import connect, migrate  # noqa: E402
from siftar.health import BreakerConfig, CircuitBreaker  # noqa: E402
from siftar.testing.mock_immich import MockImmich  # noqa: E402


class FakeClock:
    """A clock that only moves when something sleeps on it."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


@pytest.fixture
def logbuf() -> io.StringIO:
    buf = io.StringIO()
    safelog.configure(stream=buf, strict=True, install_hooks=False)
    safelog.metrics.reset()
    return buf


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    d = tmp_path / "data"
    d.mkdir()
    return d


@pytest.fixture
def secrets_dir(tmp_path: Path) -> Path:
    d = tmp_path / "secrets"
    d.mkdir()
    key = d / "main.key"
    key.write_text("test-key\n")
    key.chmod(0o600)
    return d


@pytest.fixture
def cfg(data_dir: Path, secrets_dir: Path) -> Config:
    return Config.model_validate(
        {
            "siftar": {"data_dir": str(data_dir), "secrets_dir": str(secrets_dir)},
            "instances": [
                {"name": "main", "url": "http://immich-server:2283", "key_file": "main.key"}
            ],
        }
    )


@pytest.fixture
def conn(cfg: Config, logbuf):
    c = connect(cfg.db_path)
    migrate(c)
    yield c
    c.close()


@pytest.fixture
def breaker(clock: FakeClock) -> CircuitBreaker:
    return CircuitBreaker(
        "main", BreakerConfig(consecutive_failures=5, cooldown_s=300), clock=clock
    )


@pytest.fixture
def immich() -> MockImmich:
    return MockImmich(n_images=12, n_videos=3)
