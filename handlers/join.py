"""
Join requests: /approval ON-OFF panel, automatic approval, the buyers' personal
approval links, and reactions to the bot being promoted / demoted.

Buyer links: only the buyer is ever approved (others are declined, even when
Auto Approval is OFF) and the link is revoked once the buyer is in.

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

async def _dm_requester(bot, request, text: str, markup=None) -> None:
    """DM the user. Telegram only allows this for a short time while the request is open."""
    try:
        await asyncio.wait_for(bot.send_message(
            chat_id=request.user_chat_id, text=text, parse_mode="HTML", reply_markup=markup), timeout=5)
    except (TelegramError, asyncio.TimeoutError) as exc:
        logger.info("join DM skipped for %s: %s", request.from_user.id, exc)


async def _welcome(bot, request) -> None:
    markup = InlineKeyboardMarkup([[url_btn("🛍️ Open Store", f"https://t.me/{bot.username}?start=join", "primary")]])
    await _dm_requester(
        bot, request,
        f"Hey {texts.esc(request.from_user.first_name)} 👋\n\n"
        f"Your request to join <b>{texts.esc(request.chat.title)}</b> is accepted ✅",
        markup)


async def _approve(bot, chat_id: int, user_id: int):
    """(True, None) when the user is in, (False, error) otherwise."""
    error = None
    for _ in range(3):
        try:
            await bot.approve_chat_join_request(chat_id, user_id)
            return True, None
        except RetryAfter as exc:
            error = exc
            await asyncio.sleep(min(rewards._seconds(exc.retry_after), 60) + 1)
        except TelegramError as exc:
            message = str(exc).lower()
            if "already_participant" in message:
                return True, None
            return False, exc
    return False, error


async def _notify_accepted(bot, chat_id: int, user_id: int) -> None:
    """Tell a waiting user that the owner accepted him (only once per request)."""
    pending = await models.pop_join_request(chat_id, user_id)
    if not pending:
        return
    kind = rewards.kind_word(pending.get("type")).lower()
    await delivery.safe_send(          # never raises (the user may not have started the bot)
        bot, user_id,
        "🎉 <b>Successfully Accepted!</b>\n\n"
        "Your join request was approved by the owner ✅\n\n"
        f"🔍 Search this {kind}: <b>{texts.esc(pending.get('title'))}</b>\n"
        "and Enjoy! 🎊")


async def _close_links(bot, chat_id: int, user_id: int) -> None:
    """The buyer is in: revoke his personal link(s) of this chat."""
    for record in await models.get_open_join_links(chat_id, user_id):
        await rewards.revoke_link(bot, chat_id, record["_id"])
        await models.mark_join_link_used(record["_id"])


async def join_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    request = update.chat_join_request
    bot, chat, user = context.bot, request.chat, request.from_user
    link = request.invite_link.invite_link if request.invite_link else None
    record = await models.get_join_link(link) if link else None

    if record and (record["user_id"] != user.id or record.get("used")):
        await _reject_stranger(bot, request, record)
        return

    if not await is_enabled():        # OFF: leave it pending, the owner decides
        await models.save_join_request(chat.id, user.id, chat.title, chat.type)
        if record:
            await _ask_owner(bot, request, record)
        return

    await models.pop_join_request(chat.id, user.id)    # the welcome below already says "accepted"
    await _welcome(bot, request)
    ok, error = await _approve(bot, chat.id, user.id)
    if ok:
        await _close_links(bot, chat.id, user.id)
        return
    if "hide_requester_missing" in str(error).lower():
        return                        # already handled by someone else

    logger.warning("approve failed (%s / %s): %s", chat.id, user.id, error)
    if time.time() - _last_alert.get(chat.id, 0) > _ALERT_COOLDOWN:
        _last_alert[chat.id] = time.time()
        await delivery.safe_send(
            bot, ADMIN_CHAT_ID,
            f"⚠️ I could not approve a join request in <b>{texts.esc(chat.title)}</b>: "
            f"<code>{texts.esc(error)}</code>\nCheck my admin rights there.")


async def _reject_stranger(bot, request, record: dict) -> None:
    """Someone else (or a second try) used a buyer's personal link."""
    await _dm_requester(bot, request,
                        "⛔ This link is personal: only the buyer's account can use it.")
    try:
        await bot.decline_chat_join_request(request.chat.id, request.from_user.id)
    except TelegramError as exc:
        logger.warning("decline failed: %s", exc)
        return
    await delivery.safe_send(
        bot, ADMIN_CHAT_ID,
        f"⛔ Declined <code>{request.from_user.id}</code> ({texts.esc(request.from_user.first_name)}) in "
        f"<b>{texts.esc(request.chat.title)}</b>: used the personal link of order "
        f"<code>{record['order_code']}</code>.")


async def _ask_owner(bot, request, record: dict) -> None:
    """Auto Approval is OFF and a paying buyer is waiting."""
    chat, user = request.chat, request.from_user
    await _dm_requester(bot, request,
                        f"⏳ Request received for <b>{texts.esc(chat.title)}</b>. "
                        "The owner will approve it soon.")
    markup = InlineKeyboardMarkup([[
        btn("Approve ✅", f"jqa_{chat.id}_{user.id}", "success"),
        btn("Decline ❌", f"jqd_{chat.id}_{user.id}", "danger"),
    ]])
    await delivery.safe_send(
        bot, ADMIN_CHAT_ID,
        "🔔 <b>Buyer waiting for approval</b> (Auto Approval is OFF)\n\n"
        f"👤 {texts.esc(user.first_name)} • <code>{user.id}</code>\n"
        f"📌 {texts.esc(chat.title)}\n"
        f"🧾 Order <code>{record['order_code']}</code>",
        reply_markup=markup)


async def request_decision_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`jqa_` / `jqd_` — the owner approves / declines a waiting buyer from the bot."""
    query = update.callback_query
    if query.from_user.id != ADMIN_CHAT_ID:
        await query.answer()
        return
    action, cid, uid = query.data.split("_")
    chat_id, user_id = int(cid), int(uid)
    if action == "jqa":
        ok, error = await _approve(context.bot, chat_id, user_id)
        if ok:
            await _close_links(context.bot, chat_id, user_id)
            await _notify_accepted(context.bot, chat_id, user_id)
        result = "✅ Approved."
    else:
        try:
            await context.bot.decline_chat_join_request(chat_id, user_id)
            ok, error = True, None
            await models.pop_join_request(chat_id, user_id)
        except TelegramError as exc:
            ok, error = False, exc
        result = "❌ Declined."
    if not ok and "hide_requester_missing" not in str(error).lower():
        await query.answer(f"Failed: {error}"[:190], show_alert=True)
        return
    await query.answer()
    if not ok:
        result = "ℹ️ This request was already handled."
    try:
        await query.edit_message_text(f"{query.message.text_html}\n\n{result}",
                                      parse_mode="HTML", reply_markup=None)
    except TelegramError as exc:
        logger.warning("edit failed: %s", exc)


async def member_joined(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Someone joined (e.g. the owner approved inside Telegram): close the used link."""
    change = update.chat_member
    old, new = change.old_chat_member, change.new_chat_member
    if old.status not in ("left", "kicked") or new.status not in ("member", "restricted"):
        return
    chat_id, user_id = change.chat.id, new.user.id
    await _close_links(context.bot, chat_id, user_id)
    await _notify_accepted(context.bot, chat_id, user_id)     # approved inside Telegram

    link = change.invite_link.invite_link if change.invite_link else None
    record = await models.get_join_link(link) if link else None
    if record and record["user_id"] != user_id and not record.get("used"):
        await rewards.revoke_link(context.bot, chat_id, link)
        await models.mark_join_link_used(link)
        await delivery.safe_send(
            context.bot, ADMIN_CHAT_ID,
            f"⚠️ <code>{user_id}</code> joined with the personal link of order "
            f"<code>{record['order_code']}</code> (not the buyer). The link is now closed.")


# ── Links delivered by the previous version ──────────────────────────────────

async def upgrade_old_links(bot) -> None:
    """
    Old member_limit links skip approval. Revoke each one; a buyer who has not
    joined yet gets a new approval link. Safe to run on every start.
    """
    try:
        for order in await models.get_orders_with_join_rewards():
            for index, item in enumerate(order.get("items") or []):
                chat = item.get("reward_chat")
                if not chat or chat.get("approval") or not item.get("key"):
                    continue
                await _upgrade_one(bot, order, index, item, chat)
    except Exception:                  # never stop the bot because of this
        logger.exception("old join link upgrade failed")


async def _upgrade_one(bot, order: dict, index: int, item: dict, chat: dict) -> None:
    chat_id, user_id, old_link = chat["chat_id"], order["user_id"], item["key"]
    try:
        inside = (await bot.get_chat_member(chat_id, user_id)).status not in ("left", "kicked")
    except TelegramError:
        inside = False
    await rewards.revoke_link(bot, chat_id, old_link)
    if inside:
        await models.set_item_key(order["order_code"], index, old_link,
                                  reward_chat={**chat, "approval": True})
        return
    link, _ = await rewards.create_one_time_link(bot, chat_id, order["order_code"])
    if not link:
        return                         # retried on the next start
    await models.add_join_link(link, chat_id, user_id, order["order_code"])
    new_chat = {**chat, "approval": True}
    await models.set_item_key(order["order_code"], index, link, reward_chat=new_chat)
    fresh = await models.get_order_by_code(order["order_code"])
    await models.update_order(order["order_code"], {"delivered_key": "\n".join(
        it["key"] for it in fresh["items"] if it.get("key"))})
    await delivery.safe_send(
        bot, user_id,
        "🔄 <b>Your join link was updated</b> (the old one no longer works).\n\n"
        + "\n".join(texts.join_reward_lines({**item, "key": link, "reward_chat": new_chat})))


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
