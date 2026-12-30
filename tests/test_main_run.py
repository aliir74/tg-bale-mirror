"""Tests for the entrypoint lifecycle, with Telegram and Bale kept offline."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import runpy
import signal
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from src import main as main_module

ENV = {
    "TG_API_ID": "1",
    "TG_API_HASH": "hash",
    "TG_SOURCE_CHANNEL": "-1001",
    "BALE_BOT_TOKEN": "token",
    "BALE_CHANNEL_ID": "@bale",
}


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run away from the repo so no real .env, session or queue file is read."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("dotenv.load_dotenv", MagicMock())
    monkeypatch.setattr(main_module, "load_dotenv", MagicMock())
    for name in ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def root_logging() -> Iterator[logging.Logger]:
    root = logging.getLogger()
    httpx_logger = logging.getLogger("httpx")
    saved = (root.handlers[:], root.level, httpx_logger.level)
    try:
        yield root
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        httpx_logger.setLevel(saved[2])


@pytest.fixture
def telegram(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    client = AsyncMock()
    client.add_handler = MagicMock()
    monkeypatch.setattr(main_module, "Client", MagicMock(return_value=client))
    monkeypatch.setattr(main_module, "_configure_logging", MagicMock())
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    return client


def test_configure_logging_redacts_tokens_and_quiets_httpx(
    root_logging: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    root_logging.handlers.clear()  # pytest attaches its own after fixture setup
    main_module._configure_logging("debug")
    assert root_logging.level == logging.DEBUG
    assert logging.getLogger("httpx").level == logging.WARNING
    logging.getLogger("x").info("POST https://tapi.bale.ai/botSECRET/sendMessage")
    out = capsys.readouterr().out
    assert "/bot<redacted>/sendMessage" in out
    assert "SECRET" not in out


async def test_main_listens_until_signal_and_persists_state(
    telegram: AsyncMock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    task = asyncio.create_task(main_module.main())
    async with asyncio.timeout(5):
        while "listening for posts" not in caplog.text:
            await asyncio.sleep(0.001)
        telegram.stop.assert_not_awaited()
        os.kill(os.getpid(), signal.SIGTERM)
        await task

    telegram.start.assert_awaited_once()
    telegram.stop.assert_awaited_once()
    assert telegram.add_handler.call_count == 2
    saved = json.loads((tmp_path / ".bale_message_map").read_text())
    assert saved == {"bale_chat_id": "@bale", "messages": {}}
    assert json.loads((tmp_path / ".bale_retry_queue").read_text()) == {"items": []}


async def test_main_cleans_up_when_source_cannot_be_resolved(
    telegram: AsyncMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TG_SOURCE_CHANNEL", "@missing")
    telegram.get_chat.return_value = MagicMock(id=None)

    with pytest.raises(RuntimeError, match="could not resolve source '@missing'"):
        await main_module.main()

    telegram.add_handler.assert_not_called()
    telegram.stop.assert_awaited_once()
    assert (tmp_path / ".bale_message_map").exists()


def test_module_entry_point_requires_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pyrogram.client.Client", MagicMock(side_effect=AssertionError))
    monkeypatch.delitem(sys.modules, "src.main")
    with pytest.raises(ValidationError, match="tg_api_id"):
        runpy.run_module("src.main", run_name="__main__")
