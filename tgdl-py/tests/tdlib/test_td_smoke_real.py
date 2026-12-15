"""Real TDLib smoke test (manual): a fresh database must reach authorizationStateWaitPhoneNumber.

Never logs in: the auth handler raises at the first prompt. Uses the public TDLib test
credentials and a temporary database. Run with::

    TGDL_REAL_SMOKE=1 uv run pytest tests/tdlib/test_td_smoke_real.py
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from tgdl.tdlib.client import TdClient

pytestmark = pytest.mark.skipif(
    os.environ.get("TGDL_REAL_SMOKE") != "1", reason="real TDLib smoke test; set TGDL_REAL_SMOKE=1"
)

PUBLIC_API_ID = 94575
PUBLIC_API_HASH = "a3406de8d171bb422bb6ddf3bbd800e2"


class _StopAtFirstPrompt(Exception):
    pass


class RefusingAuth:
    def __init__(self) -> None:
        self.notes: list[str] = []

    async def phone_number(self) -> str:
        raise _StopAtFirstPrompt("phone_number")

    async def code(self) -> str:
        raise _StopAtFirstPrompt("code")

    async def password(self, hint: str) -> str:
        raise _StopAtFirstPrompt("password")

    async def email_address(self) -> str:
        raise _StopAtFirstPrompt("email_address")

    async def email_code(self) -> str:
        raise _StopAtFirstPrompt("email_code")

    def notify(self, message: str) -> None:
        self.notes.append(message)


async def test_fresh_database_reaches_wait_phone_number(tmp_path: Path) -> None:
    db_dir = tmp_path / "tdlib" / "db"
    files_dir = tmp_path / "tdlib" / "files"
    client = TdClient(PUBLIC_API_ID, PUBLIC_API_HASH, db_dir, files_dir)  # default: tdjson package
    async with client:
        with pytest.raises(_StopAtFirstPrompt, match="phone_number"):
            await client.start(RefusingAuth())
        assert client.authorization_state == "authorizationStateWaitPhoneNumber"
        version = await client.invoke({"@type": "getOption", "name": "version"})
        assert version["@type"] == "optionValueString"
    assert client.is_closed
    assert client.authorization_state == "authorizationStateClosed"
    assert not any(t.name == "tdlib-receive" and t.is_alive() for t in threading.enumerate())
    assert (tmp_path / "tdlib" / "tdlib.log").is_file()
