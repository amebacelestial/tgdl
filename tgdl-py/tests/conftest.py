from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = Path(__file__).parent / "golden"


@pytest.fixture(autouse=True)
def roomy_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """A download is compared with the free space first (`tgdl.ops.space`). No test may depend
    on the disk of the machine it runs on: every folder is on one volume with plenty of room,
    and the tests of the check itself install the volumes they need."""
    from tgdl.ops import space

    monkeypatch.setattr(space, "disk_volume", lambda path: space.Volume(key="test-volume", free=1 << 50))


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def golden_dir() -> Path:
    return GOLDEN
