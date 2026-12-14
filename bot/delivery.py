"""How a finished search reaches the user.

Telegram notifies for new messages but not for edits, so editing the progress message into the
results let a long search or a digest finish silently. The outcome is sent as new messages and
the progress message is deleted instead.
"""
import asyncio
import logging
from typing import Optional

from telegram import Bot, InlineKeyboardMarkup, Message
from telegram.error import NetworkError, RetryAfter, TelegramError

logger = logging.getLogger(__name__)

MAX_RETRY_AFTER = 3
NETWORK_RETRY_SECONDS = 1.0


async def send_resilient(bot: Bot, chat_id: int, text: str,
                         reply_markup: Optional[InlineKeyboardMarkup] = None,
                         *, disable_notification: bool = False) -> Message:
    """Send one message, honouring RetryAfter and retrying once on transient NetworkError."""
    extra = {"disable_notification": True} if disable_notification else {}
    rate_limit_retries = 0
    network_retried = False
    while True:
        try:
            return await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, **extra)
        except RetryAfter as e:
            if rate_limit_retries >= MAX_RETRY_AFTER:
                raise
            rate_limit_retries += 1
            wait = e.retry_after
            await asyncio.sleep(wait.total_seconds() if hasattr(wait, "total_seconds") else wait)
        except NetworkError:
            if network_retried:
                raise
            network_retried = True
            await asyncio.sleep(NETWORK_RETRY_SECONDS)


async def deliver(bot: Bot, chat_id: int, status: Optional[Message], chunks: list[str],
                  reply_markup: Optional[InlineKeyboardMarkup] = None) -> Optional[Message]:
    """Send the chunks (the keyboard goes on the last one), then delete the progress message.

    Returns the last message sent, or None if sending failed; any earlier chunks from this call
    are cleaned up on failure, while the progress message stays for the caller to handle.
    """
    sent: list[Message] = []
    for index, chunk in enumerate(chunks):
        try:
            msg = await send_resilient(bot, chat_id, chunk,
                                       reply_markup=reply_markup if index == len(chunks) - 1 else None)
            sent.append(msg)
        except TelegramError:
            logger.exception("Failed to send search results to %s", chat_id)
            for earlier in sent:
                try:
                    await earlier.delete()
                except TelegramError:
                    logger.debug("Could not delete partial result message", exc_info=True)
            return None
    if status:
        try:
            await status.delete()
        except TelegramError:
            logger.debug("Could not delete the progress message", exc_info=True)  # harmless leftover
    return sent[-1] if sent else None
