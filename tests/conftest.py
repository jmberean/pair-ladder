import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from census.maker_census import CensusParams  # noqa: E402
from config import loader  # noqa: E402


@pytest.fixture
def cfg():
    return loader.load("research")


@pytest.fixture
def btc5m(cfg):
    return loader.product(cfg, "btc-5m")


@pytest.fixture
def params(cfg):
    return CensusParams.from_config(cfg)
