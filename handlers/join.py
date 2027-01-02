"""
Join requests: /approval ON-OFF panel, automatic approval, and reactions to the
bot being promoted / demoted in a channel or group.

The ON/OFF switch is ONE global setting (MongoDB), used for every channel and group.
"""

import asyncio
import logging
import time

from telegram import InlineKeyboardMarkup, Update
from telegram.error import RetryAfter, TelegramError
from telegram.ext import ContextTypes

import models
import rewards
import texts
from config import ADMIN_CHAT_ID
from handlers import delivery
from handlers.ui import btn, url_btn

logger = logging.getLogger(__name__)

SETTING = "auto_approval"
_last_alert: dict = {}      # chat_id -> time of the last "approval failed" alert
_ALERT_COOLDOWN = 30 * 60


async def is_enabled() -> bool:
    return bool(await models.get_setting(SETTING, True))     # ON until the owner turns it OFF


# ── /approval panel ──────────────────────────────────────────────────────────

def _panel(enabled: bool):
    text = (
        "⚙️ <b>Bot Auto Approval</b>\n\n"
        "Do you want to turn Auto Approval <b>ON</b> or <b>OFF</b>?\n\n"
        "🟢 <b>ON</b> — I instantly accept every new join request in all channels/groups where I am admin.\n"
        "🔴 <b>OFF</b> — requests stay pending, so you can accept them manually.\n\n"
        f"Current: <b>{'ON ✅' if enabled else 'OFF ✅'}</b>\n"
        "<i>One saved setting for all your channels and groups.</i>"
    )
    markup = InlineKeyboardMarkup([[
        btn("ON ✅" if enabled else "ON", "aap_on", "success"),
        btn("OFF" if enabled else "OFF ✅", "aap_off", "danger"),
    ]])
    return text, markup


async def show_panel(update: Update) -> None:
    text, markup = _panel(await is_enabled())
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def toggle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query.from_user.id != ADMIN_CHAT_ID:
        await query.answer()          # only the owner gets a response
        return
    enabled = query.data == "aap_on"
    await models.set_setting(SETTING, enabled)
    await query.answer(f"Auto Approval is now {'ON' if enabled else 'OFF'}")
    text, markup = _panel(enabled)
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    except TelegramError as exc:
        if "not modified" not in str(exc).lower():
            logger.warning("approval panel edit failed: %s", exc)


# ── Join requests ────────────────────────────────────────────────────────────

async def _welcome(bot, request) -> None:
    """DM the user. Telegram only allows this for a short time while the request is open."""
    markup = InlineKeyboardMarkup([[url_btn("🛍️ Open Store", f"https://t.me/{bot.username}?start=join", "primary")]])
    try:
        await asyncio.wait_for(bot.send_message(
            chat_id=request.user_chat_id,
            text=(f"Hey {texts.esc(request.from_user.first_name)} 👋\n\n"
                  f"Your request to join <b>{texts.esc(request.chat.title)}</b> is accepted ✅"),
            parse_mode="HTML", reply_markup=markup,
        ), timeout=5)
    except (TelegramError, asyncio.TimeoutError) as exc:
        logger.info("join DM skipped for %s: %s", request.from_user.id, exc)


async def join_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    request = update.chat_join_request
    if not await is_enabled():
        return                        # OFF: leave it pending for manual approval
    await _welcome(context.bot, request)

    chat, user = request.chat, request.from_user
    error = None
    for _ in range(3):
        try:
            await context.bot.approve_chat_join_request(chat.id, user.id)
            return
        except RetryAfter as exc:
            error = exc
            await asyncio.sleep(min(rewards._seconds(exc.retry_after), 60) + 1)
        except TelegramError as exc:
            message = str(exc).lower()
            if "already_participant" in message or "hide_requester_missing" in message:
                return                # already handled by someone else
            error = exc
            break

    logger.warning("approve failed (%s / %s): %s", chat.id, user.id, error)
    if time.time() - _last_alert.get(chat.id, 0) > _ALERT_COOLDOWN:
        _last_alert[chat.id] = time.time()
        await delivery.safe_send(
            context.bot, ADMIN_CHAT_ID,
            f"⚠️ I could not approve a join request in <b>{texts.esc(chat.title)}</b>: "
            f"<code>{texts.esc(error)}</code>\nCheck my admin rights there.")


# ── Bot promoted / demoted ───────────────────────────────────────────────────

async def my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    change = update.my_chat_member
    chat = change.chat
    if chat.type == "private":
        return
    new, old = change.new_chat_member, change.old_chat_member
    is_admin = new.status == "administrator"
    can_invite = is_admin and bool(getattr(new, "can_invite_users", False))
    product_ids = await models.get_reward_products_for_chat(chat.id)
    title = texts.esc(chat.title)

    # The owner just made the bot admin: give him the ready-to-copy line
    if is_admin and old.status != "administrator" and change.from_user.id == ADMIN_CHAT_ID:
        tip = (f"To use it as a product reward, send <code>/addkeys PRODUCT_ID</code> and then:\n"
               f"<code>JOIN: {chat.id}</code>")
        if not can_invite:
            tip = "⚠️ Please also turn ON <b>Invite Users via Link</b>.\n\n" + tip
        await delivery.safe_send(
            context.bot, ADMIN_CHAT_ID,
            f"✅ I am now admin in <b>{title}</b>\n🆔 <code>{chat.id}</code>\n\n{tip}")

    if not product_ids:
        return
    if not can_invite:
        await delivery.safe_send(
            context.bot, ADMIN_CHAT_ID,
            f"⚠️ I can no longer create invite links in <b>{title}</b> (<code>{chat.id}</code>), "
            f"which is the reward of {len(product_ids)} product(s). Make me admin with "
            "<b>Invite Users via Link</b>.")
        return
    delivered = 0
    for product_id in product_ids:
        delivered += await delivery.deliver_waiting_orders(context.bot, product_id)
    if delivered:
        await delivery.safe_send(context.bot, ADMIN_CHAT_ID,
                                 f"📬 Rights restored: delivered <b>{delivered}</b> waiting order(s).")
