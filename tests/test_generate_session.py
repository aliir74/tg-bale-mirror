"""Tests for the session generator, with Telegram replaced by a fake client."""

from __future__ import annotations

import runpy
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts import generate_session

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "generate_session.py"


async def test_prints_exported_string(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.export_session_string.return_value = "SESSION-VALUE"
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(generate_session, "Client", factory)
    monkeypatch.setattr(generate_session, "load_dotenv", MagicMock())
    monkeypatch.setenv("TG_API_ID", "123")
    monkeypatch.setenv("TG_API_HASH", "hash")

    await generate_session.main()

    factory.assert_called_once_with(
        name="tg_bale_mirror_session_gen", api_id=123, api_hash="hash", in_memory=True
    )
    client.__aexit__.assert_awaited_once()
    assert "SESSION-VALUE" in capsys.readouterr().out.splitlines()


def test_script_requires_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("dotenv.load_dotenv", MagicMock())
    monkeypatch.setattr("pyrogram.client.Client", MagicMock(side_effect=AssertionError))
    monkeypatch.delenv("TG_API_ID", raising=False)
    monkeypatch.delenv("TG_API_HASH", raising=False)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert exc.value.code == 1
    assert "set TG_API_ID and TG_API_HASH" in capsys.readouterr().err
