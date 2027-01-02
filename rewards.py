"""
Channel / Group rewards: the "JOIN: -100..." keyword, admin-rights check and
personal approval links.

Telegram does not allow member_limit together with join approval, and a
member_limit link skips approval completely. So every link is an APPROVAL link
(creates_join_request=True, no expiry). The bot makes it one-user: only the
buyer can be approved, and the link is revoked as soon as he joins.
"""

import asyncio
import logging
import re
from typing import Any, Dict, Optional, Tuple

from telegram.error import RetryAfter, TelegramError

logger = logging.getLogger(__name__)

KEY_TYPE = "chat"      # digital_keys.key_type of a channel / group reward

_KEYWORD = re.compile(r"^\s*join\s*:", re.IGNORECASE)
_KEYWORD_ID = re.compile(r"^\s*join\s*:\s*-?\d+", re.IGNORECASE)
_FULL = re.compile(r"\s*join\s*:\s*(-\d{5,20})\s*", re.IGNORECASE)


def is_join_command(text: str) -> bool:
    """True for "JOIN: ..." (a long multi-line text reward that only starts with "Join:" is not one)."""
    text = (text or "").strip()
    if not _KEYWORD.match(text):
        return False
    return "\n" not in text or bool(_KEYWORD_ID.match(text))


def parse_chat_id(text: str) -> Optional[int]:
    match = _FULL.fullmatch(text or "")
    return int(match.group(1)) if match else None


async def revoke_link(bot, chat_id: int, link: str) -> bool:
    try:
        await bot.revoke_chat_invite_link(chat_id=chat_id, invite_link=link)
        return True
    except TelegramError as exc:
        logger.warning("Could not revoke a link of chat %s: %s", chat_id, exc)
        return False


def kind_word(chat_type: str) -> str:
    return "Channel" if chat_type == "channel" else "Group"


async def check_chat(bot, chat_id: int) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Returns (info, problem). info = {chat_id, title, type} (None if the chat can't be read),
    problem = None when the bot can create invite links there.
    """
    try:
        chat = await bot.get_chat(chat_id)
    except TelegramError as exc:
        return None, (f"I can't open this chat ({exc}). Check the ID and add me to that "
                      "channel/group as <b>admin</b>.")
    if chat.type not in ("channel", "supergroup", "group"):
        return None, "This ID is not a channel or group."
    info = {"chat_id": chat_id, "title": chat.title or str(chat_id), "type": chat.type}
    try:
        me = await bot.get_chat_member(chat_id, bot.id)
    except TelegramError as exc:
        return info, f"I can't read my rights there ({exc}). Make me <b>admin</b>."
    if me.status == "creator":
        return info, None
    if me.status != "administrator":
        return info, "I am not an admin there. Please make me <b>admin</b>."
    if not getattr(me, "can_invite_users", False):
        return info, ("I am admin, but the permission <b>Invite Users via Link</b> "
                      "(Add Subscribers) is OFF. Please turn it ON.")
    return info, None


def _seconds(value) -> float:
    return value.total_seconds() if hasattr(value, "total_seconds") else float(value)


async def create_one_time_link(bot, chat_id: int, order_code: str) -> Tuple[Optional[str], str]:
    """(link, "") on success, (None, error) on failure. Waits out short flood limits."""
    error = "Telegram flood limit"
    for _ in range(3):
        try:
            link = await bot.create_chat_invite_link(
                chat_id=chat_id, creates_join_request=True, name=f"Order {order_code}"[:32])
            return link.invite_link, ""
        except RetryAfter as exc:
            wait = _seconds(exc.retry_after)
            if wait > 30:
                break
            await asyncio.sleep(wait + 1)
        except TelegramError as exc:
            error = str(exc)
            break
    logger.warning("Invite link failed for chat %s (order %s): %s", chat_id, order_code, error)
    return None, error
