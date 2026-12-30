"""Entrypoint: wire Pyrogram + Bale + retry queue and run until SIGINT/SIGTERM."""

from __future__ import annotations

import asyncio
import logging
import re
import signal
import sys
from typing import NotRequired, TypedDict

from dotenv import load_dotenv
from pyrogram.client import Client

from src.album_debouncer import AlbumDebouncer
from src.bale_client import BaleClient
from src.config import Config
from src.delete_reconciler import DeleteReconciler
from src.message_map import MessageMap
from src.mirror import Mirror
from src.retry_queue import RetryQueue
from src.tg_listener import TgListener

logger = logging.getLogger(__name__)


# Bale's Bot API puts the token in the URL path (/bot<TOKEN>/method).
_BOT_TOKEN_IN_URL = re.compile(r"/bot[^/\s]+/")


class RedactingFormatter(logging.Formatter):
    """Mask bot tokens anywhere in a log record, tracebacks included.

    ``httpx.HTTPStatusError`` messages carry the full request URL, so failed
    sends would otherwise write the token to journald.
    """

    def format(self, record: logging.LogRecord) -> str:
        return _BOT_TOKEN_IN_URL.sub("/bot<redacted>/", super().format(record))


def _configure_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        handlers=[handler],
    )
    # httpx logs every request URL at INFO; that is noise even when redacted.
    logging.getLogger("httpx").setLevel(logging.WARNING)


class TgClientKwargs(TypedDict):
    name: str
    api_id: int
    api_hash: str
    bot_token: NotRequired[str]
    session_string: NotRequired[str]
    in_memory: NotRequired[bool]


def build_tg_client_kwargs(config: Config) -> TgClientKwargs:
    """Pick pyrofork Client kwargs based on config.

    Precedence:
      1. tg_bot_token set        → bot mode (in-memory). Wins over session_string
         with a warning if both are configured.
      2. tg_session_string set   → userbot in-memory mode.
      3. neither set             → userbot interactive (.session file on disk).
    """
    kwargs: TgClientKwargs = {
        "name": config.tg_session_name,
        "api_id": config.tg_api_id,
        "api_hash": config.tg_api_hash,
    }
    if config.tg_bot_token:
        if config.tg_session_string:
            logger.warning(
                "both TG_BOT_TOKEN and TG_SESSION_STRING are set; "
                "bot mode wins, ignoring TG_SESSION_STRING"
            )
        kwargs["bot_token"] = config.tg_bot_token
        kwargs["in_memory"] = True
        logger.info("using bot mode (in-memory)")
    elif config.tg_session_string:
        kwargs["session_string"] = config.tg_session_string
        kwargs["in_memory"] = True
        logger.info("using session string from env (in-memory mode)")
    else:
        logger.info("using session file %s.session", config.tg_session_name)
    return kwargs


async def main() -> None:
    load_dotenv()
    config = Config()  # type: ignore[call-arg]  # populated from env
    _configure_logging(config.log_level)
    logger.info("starting tg-bale-mirror")

    bale = BaleClient(config.bale_bot_token, config.bale_channel_id)
    message_map = MessageMap(bale_chat_id=config.bale_channel_id)
    queue = RetryQueue(bale, message_map=message_map)
    tg = Client(**build_tg_client_kwargs(config))
    mirror = Mirror(tg, bale, queue, config.temp_media_dir, message_map)
    debouncer = AlbumDebouncer(on_flush=mirror.handle)
    listener = TgListener(tg, config.tg_source_channel, debouncer, on_deleted=mirror.handle_deleted)
    reconciler: DeleteReconciler | None = None

    message_map.load()
    await bale.start()
    await queue.start()
    await tg.start()

    shutdown = asyncio.Event()
    try:
        source_id = await listener.resolve_source()
        listener.register()
        reconciler = DeleteReconciler(
            tg,
            source_id,
            message_map,
            mirror.handle_deleted,
            config.tg_delete_reconcile_interval,
        )
        reconciler.start()
        logger.info("listening for posts")

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, shutdown.set)
        await shutdown.wait()
    finally:
        logger.info("shutting down")
        if reconciler is not None:
            await reconciler.stop()
        await debouncer.flush_all()
        await tg.stop()
        await queue.stop()
        await bale.stop()
        message_map.save()


if __name__ == "__main__":
    asyncio.run(main())
