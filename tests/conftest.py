import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from code02.config import settings as base_settings  # noqa: E402
from code02.memory import Memory  # noqa: E402


def mock_settings():
    cfg = copy.copy(base_settings)
    cfg.provider = "mock"
    return cfg


@pytest.fixture()
def memory(tmp_path):
    mem = Memory(tmp_path / "test.db")
    mem.init()
    return mem
