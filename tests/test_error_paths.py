"""Failure and boundary behavior not covered by the per-module tests."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx
from pydantic import ValidationError

from src.album_debouncer import AlbumDebouncer
from src.bale_client import BALE_API_BASE, BaleClient
from src.config import Config
from src.delete_reconciler import DeleteReconciler
from src.message_map import MessageMap
from src.mirror import Mirror
from src.retry_queue import RetryQueue
from src.tg_listener import TgListener

SENT = {"ok": True, "result": {"message_id": 100}}


async def _until(condition: Any) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.001)


def _message(message_id: int = 1, **fields: Any) -> MagicMock:
    names = ("text", "caption", "photo", "video", "document", "audio", "voice", "animation")
    base: dict[str, Any] = dict.fromkeys((*names, "media_group_id"))
    return MagicMock(id=message_id, **(base | fields))


# --- album debouncer ---


async def test_new_album_item_restarts_the_timer() -> None:
    flushed = AsyncMock()
    debouncer = AlbumDebouncer(on_flush=flushed, delay=0.01)
    first, second = _message(1, media_group_id="g"), _message(2, media_group_id="g")
    await debouncer.add(first)
    timer = debouncer._tasks["g"]
    await asyncio.sleep(0)  # let the first timer start waiting
    await debouncer.add(second)
    await _until(lambda: flushed.await_count)
    assert timer.done()
    flushed.assert_awaited_once_with([first, second])


async def test_empty_buffers_are_never_delivered() -> None:
    flushed = AsyncMock()
    debouncer = AlbumDebouncer(on_flush=flushed, delay=0)
    await debouncer._flush_after_delay("already-flushed")
    debouncer._buffers["empty"] = []
    await debouncer.flush_all()
    flushed.assert_not_awaited()


# --- bale client ---


async def test_stop_before_start_is_noop() -> None:
    client = BaleClient("T", "@c")
    await client.stop()
    with pytest.raises(RuntimeError, match="not started"):
        _ = client.http


@respx.mock
async def test_is_healthy_false_on_connection_error() -> None:
    respx.get(f"{BALE_API_BASE}T/getMe").mock(side_effect=httpx.ConnectError("down"))
    client = BaleClient("T", "@c")
    await client.start()
    try:
        assert await client.is_healthy() is False
    finally:
        await client.stop()


# --- config ---


def _config(**overrides: Any) -> Config:
    values: dict[str, Any] = {
        "tg_api_id": 1,
        "tg_api_hash": "h",
        "tg_source_channel": -1,
        "bale_bot_token": "t",
        "bale_channel_id": -2,
    }
    return Config(_env_file=None, **(values | overrides))


@pytest.mark.parametrize("field", ["tg_source_channel", "bale_channel_id"])
@pytest.mark.parametrize(
    ("value", "expected"), [(5, 5), (" -7 ", -7), (" @name ", "@name"), (" name ", "name")]
)
def test_channel_values_are_normalized(field: str, value: Any, expected: int | str) -> None:
    assert getattr(_config(**{field: value}), field) == expected


@pytest.mark.parametrize("field", ["tg_source_channel", "bale_channel_id"])
def test_channel_of_wrong_type_is_rejected(field: str) -> None:
    with pytest.raises((TypeError, ValidationError), match=f"{field} must be int or str, got list"):
        _config(**{field: []})


# --- delete reconciler ---


async def test_reconcile_loop_survives_errors_and_stops(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    message_map = MessageMap(map_file=tmp_path / ".map")
    message_map.record(1, [10])
    tg = MagicMock()
    tg.get_messages = AsyncMock(
        side_effect=[RuntimeError("network"), [MagicMock(id=1, empty=True)], *([[]] * 10_000)]
    )
    on_deleted = AsyncMock()
    reconciler = DeleteReconciler(tg, -100, message_map, on_deleted, interval=0.001)
    reconciler.start()
    await _until(lambda: on_deleted.await_count)
    await reconciler.stop()
    calls = tg.get_messages.await_count
    await asyncio.sleep(0.01)

    on_deleted.assert_awaited_once_with([1])
    assert "delete reconcile failed" in caplog.text
    assert tg.get_messages.await_count == calls
    await reconciler.stop()  # stopping twice is harmless


# --- message map ---


def test_map_without_file_starts_empty(tmp_path: Path) -> None:
    message_map = MessageMap(map_file=tmp_path / "absent")
    message_map.load()
    assert message_map.tg_ids() == []


def test_map_ignores_empty_records_and_survives_write_errors(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    message_map = MessageMap(map_file=tmp_path)  # a directory cannot be written
    message_map.record(1, [])
    assert message_map.tg_ids() == []
    message_map.record(2, [20])
    assert "could not save" in caplog.text
    assert message_map.pop(2) == [20]


# --- mirror ---


@pytest.fixture
def bale() -> MagicMock:
    fake = MagicMock(spec=BaleClient)
    for method in ("send_message", "send_photo", "send_video", "send_document"):
        getattr(fake, method).return_value = SENT
    fake.send_media_group.return_value = {"ok": True, "result": [{"message_id": 100}]}
    fake.is_healthy.return_value = True
    return fake


@pytest.fixture
def message_map(tmp_path: Path) -> MessageMap:
    return MessageMap(map_file=tmp_path / ".map")


@pytest.fixture
def queue(tmp_path: Path, bale: MagicMock, message_map: MessageMap) -> RetryQueue:
    return RetryQueue(bale, queue_file=tmp_path / ".queue", message_map=message_map)


@pytest.fixture
def telegram(tmp_path: Path) -> MagicMock:
    async def download(message: Any, file_name: str) -> str:
        path = Path(file_name) / f"{message.id}.bin"
        path.write_bytes(b"data")
        return str(path)

    return MagicMock(download_media=AsyncMock(side_effect=download))


@pytest.fixture
def mirror(
    tmp_path: Path,
    telegram: MagicMock,
    bale: MagicMock,
    queue: RetryQueue,
    message_map: MessageMap,
) -> Mirror:
    return Mirror(telegram, bale, queue, tmp_path / "media", message_map)


def _queued(queue: RetryQueue) -> list[tuple[str, Any]]:
    return [(item["kind"], item.get("tg_id")) for item in queue._items]


async def test_failed_media_with_long_caption_queues_media_and_tail(
    mirror: Mirror, bale: MagicMock, queue: RetryQueue, tmp_path: Path
) -> None:
    bale.send_photo.side_effect = RuntimeError("down")
    await mirror.handle([_message(1, photo=True, caption="x" * 1001)])
    assert _queued(queue) == [("media", 1), ("text", 1)]
    assert (tmp_path / "media" / "1.bin").exists()
    bale.send_message.assert_not_awaited()


async def test_failed_download_sends_nothing(
    mirror: Mirror, telegram: MagicMock, bale: MagicMock, queue: RetryQueue
) -> None:
    telegram.download_media.side_effect = RuntimeError("gone")
    with pytest.raises(RuntimeError, match="gone"):
        await mirror.handle([_message(1, photo=True)])
    bale.send_photo.assert_not_awaited()
    assert queue.size == 0


async def test_album_skips_failed_downloads_and_unsupported_items(
    mirror: Mirror, telegram: MagicMock, bale: MagicMock, message_map: MessageMap
) -> None:
    download = telegram.download_media.side_effect

    async def flaky(message: Any, file_name: str) -> str:
        if message.id == 1:
            raise RuntimeError("gone")
        return await download(message, file_name)

    telegram.download_media.side_effect = flaky
    await mirror.handle([_message(1, photo=True), _message(2, document=True), _message(3, video=1)])
    items = bale.send_media_group.await_args.args[0]
    assert [(it["type"], it["tg_id"]) for it in items] == [("video", 3)]
    assert message_map.tg_ids() == [3]


async def test_album_with_nothing_to_send_is_skipped(
    mirror: Mirror, telegram: MagicMock, bale: MagicMock
) -> None:
    telegram.download_media.side_effect = RuntimeError("gone")
    await mirror.handle([_message(1, photo=True), _message(2, photo=True)])
    bale.send_media_group.assert_not_awaited()


@pytest.mark.parametrize("fails", [False, True])
async def test_album_caption_tail_follows_the_album(
    mirror: Mirror, bale: MagicMock, queue: RetryQueue, message_map: MessageMap, fails: bool
) -> None:
    if fails:
        bale.send_media_group.side_effect = RuntimeError("down")
    await mirror.handle([_message(4, photo=True, caption="x" * 1001, media_group_id="g")])
    if fails:
        assert _queued(queue) == [("album", None), ("text", 4)]
        bale.send_message.assert_not_awaited()
    else:
        assert queue.size == 0
        bale.send_message.assert_awaited_once_with("x")
        assert message_map.pop(4) == [100, 100]


async def test_failed_text_is_queued(mirror: Mirror, bale: MagicMock, queue: RetryQueue) -> None:
    bale.send_message.side_effect = RuntimeError("down")
    await mirror.handle([_message(1, text="hello")])
    assert _queued(queue) == [("text", 1)]


async def test_text_without_telegram_id_is_sent_unmapped(
    mirror: Mirror, bale: MagicMock, message_map: MessageMap
) -> None:
    await mirror._send_text("hello", None)
    bale.send_message.assert_awaited_once_with("hello")
    assert message_map.tg_ids() == []


# --- retry queue ---


async def test_queue_stop_before_start_saves(queue: RetryQueue, tmp_path: Path) -> None:
    await queue.stop()
    assert (tmp_path / ".queue").read_text() == '{"items": []}'


async def test_drop_pending_removes_emptied_album(queue: RetryQueue) -> None:
    queue.enqueue_album([{"type": "photo", "path": Path("a"), "caption": None, "tg_id": 1}])
    queue.enqueue_delete(5)
    assert queue.drop_pending(2) is False
    assert queue.drop_pending(1) is True
    assert _queued(queue) == [("delete", None)]


async def test_flush_of_empty_queue_skips_health_check(queue: RetryQueue, bale: MagicMock) -> None:
    assert await queue.flush() is True
    bale.is_healthy.assert_not_awaited()


async def test_item_dropped_during_flush_is_not_sent(queue: RetryQueue, bale: MagicMock) -> None:
    queue.enqueue_text("first", tg_id=1)
    queue.enqueue_text("second", tg_id=2)

    async def send(text: str, parse_mode: str | None) -> dict[str, Any]:
        queue.drop_pending(2)
        return SENT

    bale.send_message.side_effect = send
    assert await queue.flush() is True
    bale.send_message.assert_awaited_once_with("first", parse_mode=None)
    assert queue.size == 0


def _album() -> list[dict[str, Any]]:
    return [
        {"type": "photo", "path": Path("a"), "caption": None, "tg_id": 1},
        {"type": "photo", "path": Path("b"), "caption": None, "tg_id": 2},
    ]


async def test_album_item_deleted_during_retry_keeps_ids_aligned(
    queue: RetryQueue, bale: MagicMock, message_map: MessageMap
) -> None:
    queue.enqueue_album(_album())

    async def send(items: list[dict[str, Any]]) -> dict[str, Any]:
        queue.drop_pending(1)
        return {"ok": True, "result": [{"message_id": 10}, {"message_id": 20}]}

    bale.send_media_group.side_effect = send
    assert await queue.flush() is True
    assert message_map.pop(1) == [10]
    assert message_map.pop(2) == [20]


async def test_retried_album_with_unexpected_ids_is_not_mapped(
    queue: RetryQueue, message_map: MessageMap
) -> None:
    queue.enqueue_album(_album())  # the fake returns one id for two items
    assert await queue.flush() is True
    assert message_map.tg_ids() == []


async def test_corrupt_queue_file_starts_empty(
    queue: RetryQueue, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / ".queue").write_text("{broken")
    await queue.start()
    await queue.stop()
    assert queue.size == 0
    assert "could not load" in caplog.text


def test_queue_survives_write_errors(
    tmp_path: Path, bale: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    queue = RetryQueue(bale, queue_file=tmp_path)  # a directory cannot be written
    queue.enqueue_text("kept")
    assert queue.size == 1
    assert "could not save" in caplog.text


async def test_loop_flushes_queued_items_on_interval(
    tmp_path: Path, bale: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = MagicMock(wraps=asyncio, CancelledError=asyncio.CancelledError)
    clock.sleep = AsyncMock(wraps=asyncio.sleep)
    monkeypatch.setattr("src.retry_queue.asyncio", clock)
    queue = RetryQueue(bale, queue_file=tmp_path / ".queue", retry_interval=0.001)
    await queue.start()
    try:
        await _until(lambda: clock.sleep.await_count >= 2)
        bale.is_healthy.assert_not_awaited()  # nothing queued, nothing to do
        queue.enqueue_text("later")
        await _until(lambda: queue.size == 0)
    finally:
        await queue.stop()
    bale.send_message.assert_awaited_once_with("later", parse_mode=None)


# --- listener ---


async def test_unresolvable_source_raises() -> None:
    client = MagicMock(get_chat=AsyncMock(return_value=MagicMock(id=None)))
    listener = TgListener(client, "@x", MagicMock())
    with pytest.raises(RuntimeError, match="could not resolve source '@x'"):
        await listener.resolve_source()


async def test_listener_logs_dispatch_failures(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    debouncer = MagicMock(add=AsyncMock(side_effect=RuntimeError("boom")))
    on_deleted = AsyncMock(side_effect=RuntimeError("boom"))
    listener = TgListener(MagicMock(), 42, debouncer, on_deleted=on_deleted)
    await listener.resolve_source()

    await listener._on_message(MagicMock(), _message(9))
    await listener._on_deleted(MagicMock(), [MagicMock(id=8, chat=MagicMock(id=42))])

    assert "dispatch failed for message 9" in caplog.text
    assert "delete dispatch failed for [8]" in caplog.text


async def test_deletes_from_other_chats_are_ignored() -> None:
    on_deleted = AsyncMock()
    listener = TgListener(MagicMock(), 42, MagicMock(), on_deleted=on_deleted)
    await listener.resolve_source()
    await listener._on_deleted(MagicMock(), [MagicMock(id=8, chat=MagicMock(id=7))])
    on_deleted.assert_not_awaited()
