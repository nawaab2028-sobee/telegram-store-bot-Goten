"""
Owner flow for channel / group rewards:

    /addkeys PRODUCT_ID  ->  JOIN: -100xxxxxxxxxx  ->  bot checks the chat  ->  YES / NO
        YES = every buyer gets a personal approval link that only he can use
        NO  = the owner sends a simple text reward instead
"""

import asyncio
import logging

from telegram import InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import models
import rewards
import texts
from config import ADMIN_CHAT_ID
from handlers import delivery
from handlers.ui import btn

logger = logging.getLogger(__name__)

_save_lock = asyncio.Lock()       # a double tap on YES must save only one reward

FORMAT_HELP = "Send it exactly like this:\n<code>JOIN: -1001234567890</code>"


async def handle_join(update: Update, context: ContextTypes.DEFAULT_TYPE, product_id: int, text: str) -> None:
    """The owner sent "JOIN: <id>" while adding the reward of `product_id`."""
    msg = update.message
    context.user_data.pop("join_choice", None)
    chat_id = rewards.parse_chat_id(text)
    if chat_id is None:
        await msg.reply_text(f"⚠️ <b>Wrong channel/group ID.</b>\n{FORMAT_HELP}\n(or /cancel)", parse_mode="HTML")
        return

    info, problem = await rewards.check_chat(context.bot, chat_id)
    if problem:
        await msg.reply_text(
            "⚠️ <b>Problem with this channel/group</b>\n\n"
            + (f"📌 {texts.esc(info['title'])}\n" if info else "")
            + f"🆔 <code>{chat_id}</code>\n\n{problem}\n\n"
            f"After fixing it, send <code>JOIN: {chat_id}</code> again (or /cancel).",
            parse_mode="HTML")
        return

    product = await models.get_product(product_id)
    kind = rewards.kind_word(info["type"])
    context.user_data["join_choice"] = True
    markup = InlineKeyboardMarkup([[
        btn("YES ✅", f"jry_{product_id}_{chat_id}", "success"),
        btn("NO ❌", f"jrn_{product_id}_{chat_id}", "danger"),
    ]])
    await msg.reply_text(
        f"🔎 <b>{kind} found</b>\n\n"
        f"📌 Title: <b>{texts.esc(info['title'])}</b>\n"
        f"📂 Type: {kind}\n"
        f"🆔 ID: <code>{chat_id}</code>\n"
        "🤖 Bot is admin: ✅\n"
        f"📦 Product: <b>{texts.esc(product['name'] if product else product_id)}</b>\n\n"
        f"Do you want a <b>one-time join link</b> reward for this {kind.lower()}?\n"
        "<b>YES</b> — every buyer gets a personal approval link: only that ONE buyer can join (no expiry).\n"
        "<b>NO</b> — use a simple text reward instead.",
        parse_mode="HTML", reply_markup=markup)


async def _edit(query, text: str) -> None:
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=None)
    except TelegramError as exc:
        logger.warning("edit failed: %s", exc)


async def _open_product(query, product_id: int):
    """The product, if it still exists and has no reward yet. Otherwise tells the owner."""
    product = await models.get_product(product_id)
    if not product or not product.get("is_active", True):
        await _edit(query, "⚠️ This product no longer exists.")
        return None
    if await models.get_stock_count(product_id) >= 1:
        await _edit(query, f"ℹ️ <b>{texts.esc(product['name'])}</b> already has its reward.")
        return None
    return product


async def yes_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query.from_user.id != ADMIN_CHAT_ID:
        await query.answer()
        return
    _, pid, cid = query.data.split("_")
    product_id, chat_id = int(pid), int(cid)

    async with _save_lock:
        info, problem = await rewards.check_chat(context.bot, chat_id)   # rights may have changed
        if problem:
            await query.answer("I can't create links there now. Fix my admin rights and tap YES again.",
                               show_alert=True)
            return
        await query.answer()
        product = await _open_product(query, product_id)
        if not product:
            return
        await models.add_digital_key(
            product_id, f"One-time join link: {info['title']}", rewards.KEY_TYPE,
            extra={"chat_id": chat_id, "chat_title": info["title"], "chat_type": info["type"]})
        context.user_data.pop("adding_keys_product", None)
        context.user_data.pop("join_choice", None)

    await _edit(
        query,
        f"✅ <b>Reward saved for {texts.esc(product['name'])}</b>\n\n"
        f"{rewards.kind_word(info['type'])}: <b>{texts.esc(info['title'])}</b>\n"
        "Each buyer now gets a personal approval link for one user.\n"
        "Auto Approval ON = I accept him instantly. OFF = you accept him.\n"
        "♾ Unlimited buyers, until you /RemoveProduct.")
    delivered = await delivery.deliver_waiting_orders(context.bot, product_id)
    if delivered:
        await delivery.safe_send(context.bot, ADMIN_CHAT_ID,
                                 f"📬 Delivered to <b>{delivered}</b> waiting order(s).")


async def no_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query.from_user.id != ADMIN_CHAT_ID:
        await query.answer()
        return
    await query.answer()
    product_id = int(query.data.split("_")[1])
    product = await _open_product(query, product_id)
    if not product:
        return
    context.user_data.pop("adding_product", None)
    context.user_data.pop("join_choice", None)
    context.user_data["adding_keys_product"] = product_id
    await _edit(
        query,
        f"📝 <b>Simple reward for {texts.esc(product['name'])}</b>\n\n"
        "Send the text reward now (photo, video or file also works). (/cancel to stop)")
