"""Shared-library Telegram video vault bot for Render + Supabase.

All admins share ONE library: any admin account can add, search, tag and
retrieve videos/photos added by any other admin account.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import io
import json
import logging
import os
import shlex
import time
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, List, Union

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaVideo, Update
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from database import db

load_dotenv()

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(), RotatingFileHandler("bot.log", maxBytes=2_000_000, backupCount=2)],
)
logger = logging.getLogger("video_bot")
logging.getLogger("httpx").setLevel(logging.WARNING)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "10000"))
USE_POLLING = os.getenv("USE_POLLING", "").strip().lower() in ("1", "true", "yes", "on")
RENDER_URL = "" if USE_POLLING else os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()


def _parse_channels(*raw_values: str) -> List[Union[int, str]]:
    out: List[Union[int, str]] = []
    for raw_value in raw_values:
        for raw in raw_value.split(","):
            raw = raw.strip()
            if not raw:
                continue
            if raw.lstrip("-").isdigit():
                ch: Union[int, str] = int(raw)
            elif raw.startswith("@"):
                ch = raw
            else:
                logger.warning("Ignoring invalid BACKUP_CHANNELS entry: %r", raw)
                continue
            if ch not in out:
                out.append(ch)
    return out


BACKUP_CHANNELS: List[Union[int, str]] = _parse_channels(
    os.getenv("BACKUP_CHANNELS", ""), os.getenv("VAULT_CHANNEL_ID", "")
)

ADMIN_IDS: set[int] = set()
for raw in os.getenv("ADMIN_IDS", "").split(","):
    try:
        if raw.strip():
            ADMIN_IDS.add(int(raw.strip()))
    except ValueError:
        logger.warning("Ignoring non-numeric value in ADMIN_IDS: %r", raw)

DEFAULT_SETTINGS = {
    "accept_photos": False,
    "album_size": 10,
    "pause_auto_flush": False,
    "auto_flush_seconds": 120,
    "strip_metadata": True,
}
settings: Dict[str, Any] = {**DEFAULT_SETTINGS, **db.get_all_settings()}
flush_locks: set[tuple] = set()
SCAN_LOCKS: set[int] = set()
_deny_cooldown: Dict[int, float] = {}

SEARCH_PAGE_SIZE = 20
SEND_PAGE_SIZE = 40
RECENT_COUNT = 60
CLEAN_CONCURRENCY = 3
CLEAN_CHUNK = 60


def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in ADMIN_IDS)


async def deny(update: Update) -> None:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return
    if update.effective_chat and update.effective_chat.type != "private":
        return
    now = time.monotonic()
    if now - _deny_cooldown.get(user.id, 0.0) < 60:
        return
    _deny_cooldown[user.id] = now
    try:
        await msg.reply_text("🔒 This bot is private and admin-only.")
    except RetryAfter:
        pass


def fmt_size(n: int) -> str:
    size = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def fmt_duration(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    return (
        f"{seconds // 3600}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"
        if seconds >= 3600
        else f"{seconds // 60}:{seconds % 60:02d}"
    )


def checksum_for(size: int, duration: int, width: int, height: int) -> str:
    return hashlib.sha256(f"{size}:{duration}:{width}:{height}".encode()).hexdigest()


async def resolve_video_uid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str | None:
    if context.args:
        return context.args[0].strip()
    msg = update.effective_message
    target = msg.reply_to_message if msg and msg.reply_to_message else msg
    if target and target.video:
        return target.video.file_unique_id
    return None


def vault_caption(uid: str) -> str:
    tags = db.get_video_tags(uid)
    cap = db.get_caption(uid)
    parts = [f"🎬 {uid}"]
    if cap:
        parts.append(cap)
    if tags:
        parts.append("🏷 " + ", ".join(tags))
    return "\n".join(parts)


async def mirror_to_vault(bot, item: Dict[str, Any]) -> bool:
    if not BACKUP_CHANNELS:
        return False
    uid = item["file_unique_id"]
    caption = vault_caption(uid)
    recorded = False
    for ch in BACKUP_CHANNELS:
        try:
            sent = await bot.send_video(chat_id=ch, video=item["file_id"], caption=caption)
            db.increment_stat("vaulted_videos")
            if not recorded:
                db.set_vault_msg_id(uid, sent.message_id)
                recorded = True
        except TelegramError:
            logger.exception("Backup to channel %s failed for %s", ch, uid)
    return recorded


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📥 Queue status", callback_data="queue_status"),
         InlineKeyboardButton("📤 Send queued", callback_data="flush")],
        [InlineKeyboardButton("📚 Send all saved videos", callback_data="send_all")],
        [InlineKeyboardButton("🔎 Search", callback_data="search_help"),
         InlineKeyboardButton("🎲 Random", callback_data="random")],
        [InlineKeyboardButton("🕒 Recent", callback_data="recent"),
         InlineKeyboardButton("♻️ Duplicates", callback_data="duplicates")],
        [InlineKeyboardButton("🧹 Clean DB", callback_data="clean"),
         InlineKeyboardButton("🗄 Vault", callback_data="vault")],
        [InlineKeyboardButton("🏷 Tags", callback_data="tags"),
         InlineKeyboardButton("⭐ Favorites", callback_data="favorites")],
        [InlineKeyboardButton("📊 Stats", callback_data="stats"),
         InlineKeyboardButton("⚙️ Settings", callback_data="settings"),
         InlineKeyboardButton("❔ Help", callback_data="help")],
    ])


def settings_keyboard() -> InlineKeyboardMarkup:
    photo = bool(settings.get("accept_photos", False))
    pause = bool(settings.get("pause_auto_flush", False))
    strip = bool(settings.get("strip_metadata", True))
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"Photos: {'ON ✅' if photo else 'OFF 🚫'}", callback_data="toggle_photos")],
        [InlineKeyboardButton(f"Auto-send: {'PAUSED ⏸' if pause else 'ON ▶️'}", callback_data="toggle_pause")],
        [InlineKeyboardButton(f"Strip names: {'ON ✅' if strip else 'OFF 🚫'}", callback_data="toggle_strip")],
        [InlineKeyboardButton("🔙 Main menu", callback_data="menu")],
    ])


def video_result_keyboard(uid: str, favorite: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("▶️ Send video", callback_data=f"sendone:video:{uid}"),
         InlineKeyboardButton("⭐ Unfavorite" if favorite else "⭐ Favorite", callback_data=f"favorite:{uid}")],
        [InlineKeyboardButton("🏷 Tag", callback_data=f"tag:{uid}"),
         InlineKeyboardButton("✏️ Caption", callback_data=f"caption:{uid}")],
        [InlineKeyboardButton("🗑 Delete", callback_data=f"del:{uid}")],
    ])


def sent_video_keyboard(uid: str, favorite: bool, user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⭐ Unfavorite" if favorite else "⭐ Favorite",
                              callback_data=f"favsent:{uid}:{user_id}")],
        [InlineKeyboardButton("🗑 Delete from library", callback_data=f"delsent:{uid}")],
    ])


def pager_text(pager: Dict[str, Any]) -> str:
    label = {"recent": "🕒 Recent videos", "all": "📚 Library", "search": "🔎 Search results"}.get(pager["kind"], "Collection")
    done = min(pager["offset"], pager["total"])
    return f"{label}: {done}/{pager['total']} sent."


def pager_keyboard(pager: Dict[str, Any]) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    if pager["offset"] < pager["total"]:
        rows.append([InlineKeyboardButton(f"➡️ Send next {pager['page_size']}  ({pager['offset']}/{pager['total']})",
                                          callback_data="pgnext")])
    rows.append([InlineKeyboardButton("⏹ Stop", callback_data="pgstop"),
                 InlineKeyboardButton("🔙 Menu", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


async def _fetch_pager_items(pager: Dict[str, Any]) -> List[Dict[str, Any]]:
    kind, off, ps = pager["kind"], pager["offset"], pager["page_size"]
    if kind == "recent":
        return db.get_recent_videos(limit=ps, offset=off)
    if kind == "all":
        return db.get_all_videos(limit=ps, offset=off)
    if kind == "search":
        f = pager["filters"]
        fav_user = pager.get("uid") if f.get("favorites") else None
        return db.search_videos_smart(
            f["q"], limit=ps, offset=off,
            min_duration=f.get("min_duration"), exact_duration=f.get("exact_duration"),
            min_size_mb=f.get("min_size_mb"), max_size_mb=f.get("max_size_mb"),
            tag=f.get("tag"), favorites_of=fav_user)
    return []


async def _send_pager_page(update: Update, context: ContextTypes.DEFAULT_TYPE,
                           pager: Dict[str, Any], items: List[Dict[str, Any]]) -> tuple:
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    sent_ids: List[str] = []
    failed_ids: List[str] = []
    for offset in range(0, len(items), 10):
        batch = items[offset:offset + 10]
        try:
            if len(batch) == 1:
                item = batch[0]
                fav = db.is_favorite(user_id, item["file_unique_id"])
                await context.bot.send_video(chat_id=chat_id, video=item["file_id"],
                                             caption=db.get_caption(item["file_unique_id"]),
                                             reply_markup=sent_video_keyboard(item["file_unique_id"], fav, user_id))
            else:
                media = [InputMediaVideo(media=x["file_id"]) for x in batch]
                await context.bot.send_media_group(chat_id=chat_id, media=media)
            sent_ids.extend(x["file_unique_id"] for x in batch)
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 1)
            s, f = await _send_singles(context.bot, chat_id, batch)
            sent_ids.extend(s)
            failed_ids.extend(f)
        except TelegramError:
            logger.exception("Telegram failed to send a batch of %d videos", len(batch))
            s, f = await _send_singles(context.bot, chat_id, batch)
            sent_ids.extend(s)
            failed_ids.extend(f)
        if offset + 10 < len(items):
            await asyncio.sleep(4)
    return sent_ids, failed_ids


async def pager_next(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    pager = context.chat_data.get("pager")
    if not pager:
        await query.answer("No active collection. Use /recent, /search or Send all first.", show_alert=True)
        return
    if pager.get("owner") != (update.effective_chat.id, update.effective_user.id):
        await query.answer("Only the person who started this collection can continue it.", show_alert=True)
        return
    if pager.get("busy"):
        await query.answer("Already sending, please wait…", show_alert=True)
        return
    items = await _fetch_pager_items(pager)
    if not items:
        await query.answer("No more items.", show_alert=True)
        return
    pager["busy"] = True
    try:
        if pager["kind"] == "search":
            for item in items:
                await _send_search_result(update, context, item)
        else:
            sent, _ = await _send_pager_page(update, context, pager, items)
            for uid in sent:
                db.mark_video_sent(uid)
            if sent:
                db.increment_stat("sent_videos", len(sent))
        pager["offset"] += len(items)
        try:
            await query.edit_message_text(pager_text(pager), reply_markup=pager_keyboard(pager))
        except TelegramError:
            pass
    finally:
        pager["busy"] = False


async def pager_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.chat_data.pop("pager", None)
    await update.callback_query.edit_message_text("⏹ Stopped. Remaining items were not sent.",
                                                  reply_markup=main_keyboard())


async def backup_photo_to_vault(bot, item: Dict[str, Any]) -> int:
    if not BACKUP_CHANNELS:
        return 0
    ok = 0
    for ch in BACKUP_CHANNELS:
        try:
            await bot.send_photo(chat_id=ch, photo=item["file_id"])
            ok += 1
        except TelegramError:
            logger.exception("Backup photo to channel %s failed", ch)
    return ok


async def vault_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not BACKUP_CHANNELS:
        await update.effective_message.reply_text(
            "🗄 No backup vault configured.\n\n"
            "Set BACKUP_CHANNELS in Render env vars to one or more channel IDs "
            "(e.g. <code>-1001234567890,-1009876543210</code>) and add this bot to the "
            "channel(s) as admin. Every saved video/photo will be mirrored there.",
            parse_mode="HTML", reply_markup=main_keyboard())
        return
    lines = []
    for ch in BACKUP_CHANNELS:
        try:
            chat = await context.bot.get_chat(ch)
            title = getattr(chat, "title", None) or str(ch)
            lines.append(f"✅ <code>{ch}</code> — {html.escape(title)}")
        except TelegramError:
            lines.append(f"⚠️ <code>{ch}</code> — unreachable (check bot is admin)")
    await update.effective_message.reply_text(
        f"🗄 <b>Backup vault</b> ({len(BACKUP_CHANNELS)} channel(s))\n\n" + "\n".join(lines) +
        f"\n\nTotal items backed up: {db.get_stat('vault_backed_up')}",
        parse_mode="HTML", reply_markup=main_keyboard())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    user = update.effective_user
    db.touch_user(user.id, user.username, user.first_name, user.last_name)
    await update.effective_message.reply_text(
        "🎬 <b>Video Vault</b> — shared library\n\n"
        "All admin accounts share one library. Send videos/photos here to save them. "
        "Tag them, search, and pull them back from any of your accounts.\n\n"
        "Choose an action below or use /help.",
        parse_mode="HTML", reply_markup=main_keyboard())


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    help_text = (
        "<b>Commands</b>\n"
        "/start or /menu — open menu\n"
        "/finish — send remaining queued videos\n"
        "/search &lt;query&gt; — smart search\n"
        "/random [tag] — send a random video\n"
        "/recent — send the most recent videos\n"
        "/duplicates — find identical videos and remove copies\n"
        "/clean — scan DB for dead files, then remove them\n"
        "/tags — list all tags\n"
        "/tag &lt;uid&gt; &lt;tag&gt; — tag a video\n"
        "/untag &lt;uid&gt; &lt;tag&gt; — remove a tag\n"
        "/caption &lt;uid&gt; &lt;text&gt; — set a custom caption\n"
        "/favorites — show your favorited videos\n"
        "/delete — reply to a video, or forward one with /delete as caption\n"
        "/export — download library backup (JSON)\n"
        "/addadmin &lt;id&gt; /removeadmin &lt;id&gt; /listadmins — manage admins\n"
        "/stats — counts and progress\n"
        "/settings — toggles"
    )
    await update.effective_message.reply_text(help_text, parse_mode="HTML", reply_markup=main_keyboard())


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    await update.effective_message.reply_text(
        f"⚙️ <b>Settings</b>\n\n"
        f"Photos: {'ON' if settings.get('accept_photos') else 'OFF'}\n"
        f"Auto-send: {'paused' if settings.get('pause_auto_flush') else 'on'}\n"
        f"Strip uploader names: {'ON' if settings.get('strip_metadata') else 'OFF'}\n"
        f"Auto-flush interval: {settings.get('auto_flush_seconds', 120)}s",
        parse_mode="HTML", reply_markup=settings_keyboard())


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    counts = db.get_counts()
    await update.effective_message.reply_text(
        f"📊 <b>Video Vault Stats</b> (shared library)\n\n"
        f"📚 Saved videos: {counts['videos']}\n"
        f"📷 Saved photos: {counts['photos']}\n"
        f"💾 Total size: {fmt_size(db.get_total_size())}\n"
        f"📥 Total accepted: {db.get_stat('total_videos')}\n"
        f"📤 Videos sent: {db.get_stat('sent_videos')}\n"
        f"♻️ Duplicates skipped: {db.get_stat('duplicate_videos')}\n"
        f"🧹 Dead entries removed: {db.get_stat('cleaned_dead')}\n"
        f"🏷 Tags in use: {len(db.list_tags())}\n"
        f"🗄️ Database: {'Supabase/PostgreSQL' if db.use_postgres else 'SQLite (local file)'}",
        parse_mode="HTML", reply_markup=main_keyboard())


async def queue_status(update: Update, context: ContextTypes.DEFAULT_TYPE, callback: bool = False):
    counts = db.get_counts(update.effective_user.id)
    text = (
        f"📦 <b>Queue status</b>\n\nQueued videos: {counts['queued']}\n"
        f"Shared library: {counts['videos']} videos / {counts['photos']} photos\n\n"
        f"Use /finish to send the queued items now."
    )
    if callback and update.callback_query:
        await update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=main_keyboard())
    else:
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=main_keyboard())


async def _send_singles(bot, chat_id: int, items: List[Dict[str, Any]]) -> tuple:
    sent_ids: List[str] = []
    failed_ids: List[str] = []
    for item in items:
        try:
            await bot.send_video(chat_id=chat_id, video=item["file_id"])
            sent_ids.append(item["file_unique_id"])
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 1)
            try:
                await bot.send_video(chat_id=chat_id, video=item["file_id"])
                sent_ids.append(item["file_unique_id"])
            except TelegramError:
                failed_ids.append(item["file_unique_id"])
        except TelegramError:
            failed_ids.append(item["file_unique_id"])
    return sent_ids, failed_ids


async def _send_video_batches(bot, chat_id: int, items: List[Dict[str, Any]]) -> tuple:
    sent_ids: List[str] = []
    failed_ids: List[str] = []
    for offset in range(0, len(items), 10):
        batch = items[offset:offset + 10]
        try:
            if len(batch) == 1:
                await bot.send_video(chat_id=chat_id, video=batch[0]["file_id"])
            else:
                media = [InputMediaVideo(media=x["file_id"]) for x in batch]
                await bot.send_media_group(chat_id=chat_id, media=media)
            sent_ids.extend(x["file_unique_id"] for x in batch)
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 1)
            s, f = await _send_singles(bot, chat_id, batch)
            sent_ids.extend(s)
            failed_ids.extend(f)
        except TelegramError:
            logger.exception("Telegram failed to send a batch of %d videos", len(batch))
            s, f = await _send_singles(bot, chat_id, batch)
            sent_ids.extend(s)
            failed_ids.extend(f)
        if offset + 10 < len(items):
            await asyncio.sleep(3)
    return sent_ids, failed_ids


async def flush_queue(update: Update, context: ContextTypes.DEFAULT_TYPE, callback: bool = False):
    if not is_admin(update):
        if update.callback_query:
            await update.callback_query.answer("Access denied", show_alert=True)
        else:
            await deny(update)
        return
    chat_id, user_id = update.effective_chat.id, update.effective_user.id
    key = (chat_id, user_id)
    if key in flush_locks:
        msg = "A send operation is already running. Please wait."
        if callback and update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        else:
            await update.effective_message.reply_text(msg)
        return
    items = db.get_queue(chat_id, user_id)
    if not items:
        msg = "ℹ️ Your queue is empty. Send me some videos first."
        if callback and update.callback_query:
            await update.callback_query.edit_message_text(msg, reply_markup=main_keyboard())
        else:
            await update.effective_message.reply_text(msg, reply_markup=main_keyboard())
        return
    flush_locks.add(key)
    status_msg = None
    try:
        if callback and update.callback_query:
            await update.callback_query.edit_message_text(f"📤 Sending {len(items)} queued video(s)...")
            status_msg = update.callback_query.message
        else:
            status_msg = await update.effective_message.reply_text(f"📤 Sending {len(items)} queued video(s)...")
        sent_ids, failed_ids = await _send_video_batches(context.bot, chat_id, items)
        if sent_ids:
            db.remove_queue_items(chat_id, user_id, sent_ids)
            for uid in sent_ids:
                db.mark_video_sent(uid)
            db.increment_stat("sent_videos", len(sent_ids))
            if len(sent_ids) > 1:
                db.increment_stat("total_batches")
        summary = f"✅ Sent: {len(sent_ids)}\n⚠️ Still queued for retry: {len(failed_ids)}"
        if status_msg:
            try:
                await context.bot.edit_message_text(summary, chat_id=chat_id, message_id=status_msg.message_id,
                                                    reply_markup=main_keyboard())
            except TelegramError:
                await context.bot.send_message(chat_id=chat_id, text=summary, reply_markup=main_keyboard())
    except Exception:
        logger.exception("Queue flush failed")
        if update.effective_message:
            await update.effective_message.reply_text("⚠️ Sending failed. Items remain in the queue.")
    finally:
        flush_locks.discard(key)


async def video_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    msg = update.effective_message
    video = msg.video if msg else None
    if not video:
        return
    uid = video.file_unique_id
    cap = (msg.caption or "").strip()
    if cap.startswith("/"):
        parts = cap.split(None, 1)
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1] if len(parts) > 1 else ""
        if cmd == "/delete":
            if db.video_exists(uid):
                db.delete_video(uid)
                db.increment_stat("deleted_videos")
                await msg.reply_text("🗑 Video deleted from the shared library.")
            else:
                await msg.reply_text("That video isn't in the library.")
            return
        if cmd == "/tag":
            if arg and db.video_exists(uid):
                db.add_tag(uid, arg)
                await msg.reply_text(f"🏷 Tagged with '{html.escape(arg)}'.", parse_mode="HTML")
            else:
                await msg.reply_text("Usage: forward video with caption '/tag <tag>'")
            return
        if cmd == "/caption":
            if arg and db.video_exists(uid):
                db.set_caption(uid, arg)
                await msg.reply_text("✏️ Caption saved.")
            else:
                await msg.reply_text("Usage: forward video with caption '/caption <text>'")
            return
    try:
        if db.video_exists(uid):
            db.increment_stat("duplicate_videos")
            await msg.reply_text("♻️ Duplicate video skipped. This file is already in the shared library.")
            return
        checksum = checksum_for(video.file_size or 0, video.duration or 0, video.width or 0, video.height or 0)
        inserted = db.add_video(video.file_id, uid, checksum, video.file_size or 0, video.duration or 0,
                                video.width or 0, video.height or 0, update.effective_chat.id, update.effective_user.id)
        if not inserted:
            db.increment_stat("duplicate_videos")
            await msg.reply_text("♻️ Duplicate video skipped.")
            return
        payload = {"file_id": video.file_id, "file_unique_id": uid, "file_size": video.file_size or 0,
                   "duration": video.duration or 0, "width": video.width or 0, "height": video.height or 0,
                   "checksum": checksum}
        try:
            db.enqueue_video(update.effective_chat.id, update.effective_user.id, payload)
        except Exception:
            db.remove_video_record(uid)
            raise
        db.increment_stat("total_videos")
        if BACKUP_CHANNELS:
            await mirror_to_vault(context.bot, payload)
        counts = db.get_counts(update.effective_user.id)
        batch_size = int(settings.get("album_size", 10))
        if counts["queued"] >= batch_size and not settings.get("pause_auto_flush", False):
            await flush_queue(update, context)
            try:
                await msg.delete()
            except TelegramError:
                pass
        else:
            try:
                await msg.delete()
            except TelegramError:
                pass
            if counts["queued"] == 1 or counts["queued"] % batch_size == 0:
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=f"📥 Saved to shared library. Your queue: {counts['queued']} | Library: {counts['videos']}")
    except Exception:
        logger.exception("Video processing failed")
        await context.bot.send_message(chat_id=update.effective_chat.id,
                                       text="⚠️ I couldn't save that video. Please resend it.")


async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    if not settings.get("accept_photos", False):
        return
    message = update.effective_message
    photo = message.photo[-1]
    try:
        if db.photo_exists(photo.file_unique_id):
            db.increment_stat("duplicate_photos")
            await message.reply_text("♻️ Duplicate photo skipped.")
            return
        inserted = db.add_photo(photo.file_id, photo.file_unique_id, photo.file_size or 0,
                                update.effective_chat.id, update.effective_user.id)
        if not inserted:
            return
        db.increment_stat("total_photos")
        if BACKUP_CHANNELS:
            backed = await backup_photo_to_vault(context.bot, {"file_id": photo.file_id})
            if backed:
                db.increment_stat("vault_backed_up", backed)
        await message.reply_text("📷 Photo saved to the shared library.")
    except Exception:
        logger.exception("Photo processing failed")
        await message.reply_text("⚠️ I could not save this photo.")


async def _send_search_result(update: Update, context: ContextTypes.DEFAULT_TYPE, item: Dict[str, Any]):
    uid = item["file_unique_id"]
    favorite = db.is_favorite(update.effective_user.id, uid)
    tags = db.get_video_tags(uid)
    caption = db.get_caption(uid)
    text = (f"🎬 <b>Saved video</b>\nDuration: {fmt_duration(item.get('duration', 0))}\n"
            f"Size: {fmt_size(item.get('file_size', 0))}\n"
            f"Status: {html.escape(str(item.get('status', 'saved')))}\n"
            f"Tags: {html.escape(', '.join(tags)) if tags else 'none'}\n"
            f"Caption: {html.escape(caption) if caption else 'none'}\n"
            f"Favorite: {'⭐ Yes' if favorite else 'No'}\n"
            f"ID: <code>{html.escape(uid)}</code>")
    await update.effective_message.reply_text(text, parse_mode="HTML",
                                              reply_markup=video_result_keyboard(uid, favorite))


async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    raw = " ".join(context.args).strip()
    if not raw:
        await update.effective_message.reply_text("Usage: /search <seconds | --tag name | --favorites | text>", parse_mode="HTML")
        return
    try:
        args = shlex.split(raw)
        query_parts: List[str] = []
        filters_map: Dict[str, Any] = {"min_duration": None, "exact_duration": None,
                                       "min_size_mb": None, "max_size_mb": None,
                                       "tag": None, "favorites": False}
        i = 0
        while i < len(args):
            arg = args[i]
            if arg in ("--min-duration", "--exact-duration", "--min-size", "--max-size", "--tag"):
                value = args[i + 1]
                if arg in ("--min-size", "--max-size"):
                    filters_map["min_size_mb" if arg == "--min-size" else "max_size_mb"] = float(value)
                elif arg == "--tag":
                    filters_map["tag"] = value
                else:
                    filters_map["min_duration" if arg == "--min-duration" else "exact_duration"] = int(value)
                i += 2
            elif arg == "--favorites":
                filters_map["favorites"] = True
                i += 1
            else:
                query_parts.append(arg)
                i += 1
        query_text = " ".join(query_parts).strip()
        user_id = update.effective_user.id if filters_map["favorites"] else None
        videos = db.search_videos_smart(
            query_text, limit=SEARCH_PAGE_SIZE, offset=0,
            min_duration=filters_map["min_duration"], exact_duration=filters_map["exact_duration"],
            min_size_mb=filters_map["min_size_mb"], max_size_mb=filters_map["max_size_mb"],
            tag=filters_map["tag"], favorites_of=user_id)
        total = db.count_videos_smart(
            query_text, min_duration=filters_map["min_duration"], exact_duration=filters_map["exact_duration"],
            min_size_mb=filters_map["min_size_mb"], max_size_mb=filters_map["max_size_mb"],
            tag=filters_map["tag"], favorites_of=user_id)
    except (ValueError, TypeError, IndexError) as exc:
        await update.effective_message.reply_text(f"⚠️ Search options: {html.escape(str(exc))}", parse_mode="HTML")
        return
    if not videos:
        await update.effective_message.reply_text("No saved videos matched that search.")
        return
    pager = {"kind": "search", "offset": len(videos), "total": total, "page_size": SEARCH_PAGE_SIZE,
             "filters": {"q": query_text, **filters_map},
             "uid": update.effective_user.id,
             "owner": (update.effective_chat.id, update.effective_user.id)}
    context.chat_data["pager"] = pager
    await update.effective_message.reply_text(f"🔎 {total} result(s).")
    for item in videos:
        await _send_search_result(update, context, item)
    if total > len(videos):
        await update.effective_message.reply_text(pager_text(pager), reply_markup=pager_keyboard(pager))


async def recent_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    chat_id, user_id = update.effective_chat.id, update.effective_user.id
    total = db.count_videos_smart()
    if total == 0:
        await update.effective_message.reply_text("The shared library is empty.")
        return
    items = db.get_recent_videos(limit=RECENT_COUNT, offset=0)
    status = await update.effective_message.reply_text(f"🕒 Sending the {len(items)} most recent videos…")
    pager = {"kind": "recent", "offset": 0, "total": total, "page_size": RECENT_COUNT, "owner": (chat_id, user_id)}
    sent, failed = await _send_pager_page(update, context, pager, items)
    for uid in sent:
        db.mark_video_sent(uid)
    if sent:
        db.increment_stat("sent_videos", len(sent))
    pager["offset"] = len(items)
    context.chat_data["pager"] = pager
    text = pager_text(pager) + (f"\n⚠️ {len(failed)} failed to send." if failed else "")
    await status.edit_text(text, reply_markup=pager_keyboard(pager))


async def duplicates_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    groups = db.find_duplicates()
    if not groups:
        await update.effective_message.reply_text("♻️ No duplicate videos found in the library.")
        return
    total_extra = sum(len(g) - 1 for g in groups)
    context.chat_data["dup_groups"] = [[m["file_unique_id"] for m in g] for g in groups]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🗑 Remove {total_extra} extra copies", callback_data="dup_clean")],
        [InlineKeyboardButton("❌ Cancel", callback_data="menu")],
    ])
    await update.effective_message.reply_text(f"♻️ {len(groups)} duplicate groups ({total_extra} extra copies).", reply_markup=kb)


async def tags_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    tags = db.list_tags()
    if not tags:
        await update.effective_message.reply_text("No tags yet.")
        return
    await update.effective_message.reply_text("🏷 Tags:\n" + "\n".join(f"• {html.escape(t)}" for t in tags[:50]), parse_mode="HTML")


async def tag_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    uid = await resolve_video_uid(update, context)
    if not uid or len(context.args) < 2:
        await update.effective_message.reply_text("Usage: /tag <uid> <tag>")
        return
    db.add_tag(uid, " ".join(context.args[1:]))
    await update.effective_message.reply_text("🏷 Tag saved.")


async def untag_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    uid = await resolve_video_uid(update, context)
    if not uid or len(context.args) < 2:
        await update.effective_message.reply_text("Usage: /untag <uid> <tag>")
        return
    db.remove_tag(uid, context.args[-1])
    await update.effective_message.reply_text("Tag removed.")


async def caption_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    uid = await resolve_video_uid(update, context)
    if not uid or len(context.args) < 2:
        await update.effective_message.reply_text("Usage: /caption <uid> <text>")
        return
    db.set_caption(uid, " ".join(context.args[1:]))
    await update.effective_message.reply_text("✏️ Caption saved.")


async def favorites_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    videos = db.search_videos_smart("", limit=20, favorites_of=update.effective_user.id)
    if not videos:
        await update.effective_message.reply_text("You have no favorites yet.")
        return
    for item in videos:
        await _send_search_result(update, context, item)


async def random_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    tag = context.args[0] if context.args else None
    item = db.get_random_video(tag)
    if not item:
        await update.effective_message.reply_text("No videos found.")
        return
    uid = item["file_unique_id"]
    user_id = update.effective_user.id
    await context.bot.send_video(chat_id=update.effective_chat.id, video=item["file_id"],
                                 caption=db.get_caption(uid),
                                 reply_markup=sent_video_keyboard(uid, db.is_favorite(user_id, uid), user_id))
    db.increment_stat("sent_videos")


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    uid = await resolve_video_uid(update, context)
    if not uid:
        await update.effective_message.reply_text("Reply to a video or pass /delete <uid>.")
        return
    if db.delete_video(uid):
        db.increment_stat("deleted_videos")
        await update.effective_message.reply_text("🗑 Video deleted.")
    else:
        await update.effective_message.reply_text("Video not found.")


async def clean_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    chat_id = update.effective_chat.id
    if chat_id in SCAN_LOCKS:
        await update.effective_message.reply_text("⚠️ A scan is already running.")
        return
    videos = db.get_all_videos(limit=20000)
    photos = db.get_all_photo_refs(limit=20000)
    total = len(videos) + len(photos)
    if total == 0:
        await update.effective_message.reply_text("Database is empty.")
        return
    SCAN_LOCKS.add(chat_id)
    status_msg = await update.effective_message.reply_text(f"🧹 Scanning {total} entries…")
    dead_videos: List[str] = []
    dead_photos: List[str] = []
    sem = asyncio.Semaphore(CLEAN_CONCURRENCY)
    DEAD_MARKERS = ("file_id_invalid", "wrong file_id", "file is already deleted", "file not found", "bad file_id", "invalid file_id")

    async def check_one(kind: str, item: Dict[str, Any]) -> None:
        async with sem:
            try:
                await context.bot.get_file(item["file_id"])
            except BadRequest as exc:
                if any(m in str(exc).lower() for m in DEAD_MARKERS):
                    (dead_photos if kind == "photo" else dead_videos).append(item["file_unique_id"])
            except RetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after) + 1)
            except TelegramError:
                pass

    try:
        all_items = [("video", v) for v in videos] + [("photo", p) for p in photos]
        for i in range(0, total, CLEAN_CHUNK):
            await asyncio.gather(*(check_one(k, it) for k, it in all_items[i:i + CLEAN_CHUNK]))
            await asyncio.sleep(1.0)
    finally:
        SCAN_LOCKS.discard(chat_id)

    dead_total = len(dead_videos) + len(dead_photos)
    if dead_total == 0:
        await status_msg.edit_text("✅ Scan complete, no dead files found.", reply_markup=main_keyboard())
        return
    context.chat_data["clean_dead_videos"] = dead_videos
    context.chat_data["clean_dead_photos"] = dead_photos
    await status_msg.edit_text(
        f"Found {dead_total} dead entries. Remove them?",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(f"🗑 Remove {dead_total}", callback_data="clean_remove"),
            InlineKeyboardButton("❌ Keep", callback_data="clean_cancel"),
        ]]),
    )


async def addadmin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or not context.args:
        return
    new_id = int(context.args[0])
    ADMIN_IDS.add(new_id)
    db.add_admin(new_id)
    await update.effective_message.reply_text(f"✅ Added admin {new_id}.")


async def removeadmin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or not context.args:
        return
    rid = int(context.args[0])
    if rid != update.effective_user.id:
        ADMIN_IDS.discard(rid)
        db.remove_admin(rid)
        await update.effective_message.reply_text(f"✅ Removed admin {rid}.")


async def listadmins_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    admins = db.list_admins()
    await update.effective_message.reply_text("\n".join(str(a["user_id"]) for a in admins) or "None")


async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    payload = json.dumps(db.export_library(), indent=2, default=str)
    await update.effective_message.reply_document(document=io.BytesIO(payload.encode("utf-8")), filename="backup.json")


async def send_all_saved_videos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    total = db.count_videos_smart()
    if total == 0:
        await update.callback_query.edit_message_text("The shared library is empty.", reply_markup=main_keyboard())
        return
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, start sending", callback_data="send_all_confirm"),
        InlineKeyboardButton("❌ Cancel", callback_data="send_all_cancel"),
    ]])
    await update.callback_query.edit_message_text(f"Send all {total} videos in pages of {SEND_PAGE_SIZE}?", reply_markup=kb)


async def confirm_send_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id, chat_id = update.effective_user.id, update.effective_chat.id
    key = (chat_id, user_id)
    if key in flush_locks:
        await query.answer("Already sending.", show_alert=True)
        return
    total = db.count_videos_smart()
    first = db.get_all_videos(limit=SEND_PAGE_SIZE, offset=0)
    flush_locks.add(key)
    try:
        status = await query.edit_message_text(f"📤 Sending first {len(first)} of {total} videos…")
        pager = {"kind": "all", "offset": 0, "total": total, "page_size": SEND_PAGE_SIZE, "owner": (chat_id, user_id)}
        sent, failed = await _send_pager_page(update, context, pager, first)
        for uid in sent:
            db.mark_video_sent(uid)
        if sent:
            db.increment_stat("sent_videos", len(sent))
        pager["offset"] = len(first)
        context.chat_data["pager"] = pager
        await status.edit_text(pager_text(pager), reply_markup=pager_keyboard(pager))
    finally:
        flush_locks.discard(key)


async def auto_flush_job(context: ContextTypes.DEFAULT_TYPE):
    if settings.get("pause_auto_flush", False):
        return
    for admin_id in list(ADMIN_IDS):
        key = (admin_id, admin_id)
        if key in flush_locks:
            continue
        items = db.get_queue(admin_id, admin_id)
        if not items:
            continue
        flush_locks.add(key)
        try:
            sent_ids, _ = await _send_video_batches(context.bot, admin_id, items)
            if sent_ids:
                db.remove_queue_items(admin_id, admin_id, sent_ids)
                for uid in sent_ids:
                    db.mark_video_sent(uid)
                db.increment_stat("sent_videos", len(sent_ids))
        finally:
            flush_locks.discard(key)


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update):
        await query.answer("Access denied", show_alert=True)
        return
    await query.answer()
    data = query.data or ""
    if data == "menu":
        await query.edit_message_text("🎬 <b>Video Vault</b>", parse_mode="HTML", reply_markup=main_keyboard())
    elif data in ("help", "search_help"):
        await help_command(update, context)
    elif data == "send_all":
        await send_all_saved_videos(update, context)
    elif data == "send_all_confirm":
        await confirm_send_all(update, context)
    elif data == "send_all_cancel":
        await query.edit_message_text("Cancelled.", reply_markup=main_keyboard())
    elif data == "random":
        await random_command(update, context)
    elif data == "recent":
        await recent_command(update, context)
    elif data == "duplicates":
        await duplicates_command(update, context)
    elif data == "dup_clean":
        groups = context.chat_data.pop("dup_groups", [])
        removed = sum(1 for g in groups for uid in g[1:] if db.delete_video(uid))
        await query.edit_message_text(f"🗑 Removed {removed} duplicates.", reply_markup=main_keyboard())
    elif data == "clean":
        await clean_command(update, context)
    elif data == "vault":
        await vault_status(update, context)
    elif data == "pgnext":
        await pager_next(update, context)
    elif data == "pgstop":
        await pager_stop(update, context)
    elif data == "clean_remove":
        dv = context.chat_data.pop("clean_dead_videos", [])
        dp = context.chat_data.pop("clean_dead_photos", [])
        removed = sum(1 for u in dv if db.delete_video(u)) + sum(1 for u in dp if db.delete_photo(u))
        await query.edit_message_text(f"🗑 Removed {removed} dead entries.", reply_markup=main_keyboard())
    elif data == "clean_cancel":
        context.chat_data.pop("clean_dead_videos", None)
        context.chat_data.pop("clean_dead_photos", None)
        await query.edit_message_text("Cancelled.", reply_markup=main_keyboard())
    elif data == "tags":
        await tags_command(update, context)
    elif data == "favorites":
        await favorites_command(update, context)
    elif data.startswith("favsent:"):
        _, uid, owner_raw = data.split(":")
        now_fav = db.toggle_favorite(update.effective_user.id, uid)
        await query.edit_message_reply_markup(reply_markup=sent_video_keyboard(uid, now_fav, int(owner_raw)))
    elif data.startswith("delsent:"):
        uid = data.split(":", 1)[1]
        await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Confirm delete", callback_data=f"delsentconfirm:{uid}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"delsentback:{uid}"),
        ]]))
    elif data.startswith("delsentconfirm:"):
        uid = data.split(":", 1)[1]
        db.delete_video(uid)
        await query.message.delete()
    elif data.startswith("delsentback:"):
        uid = data.split(":", 1)[1]
        user_id = update.effective_user.id
        await query.edit_message_reply_markup(reply_markup=sent_video_keyboard(uid, db.is_favorite(user_id, uid), user_id))
    elif data.startswith("favorite:"):
        uid = data.split(":", 1)[1]
        now_fav = db.toggle_favorite(update.effective_user.id, uid)
        await query.edit_message_reply_markup(reply_markup=video_result_keyboard(uid, now_fav))
    elif data.startswith("tag:"):
        context.user_data["awaiting_tag_for"] = data.split(":", 1)[1]
        await query.edit_message_text("Send the tag as a normal message.")
    elif data.startswith("caption:"):
        context.user_data["awaiting_caption_for"] = data.split(":", 1)[1]
        await query.edit_message_text("Send the caption as a normal message.")
    elif data.startswith("del:"):
        uid = data.split(":", 1)[1]
        await query.edit_message_text(f"Delete {uid}?", reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Yes", callback_data=f"delconfirm:{uid}"),
            InlineKeyboardButton("❌ Cancel", callback_data="menu"),
        ]]))
    elif data.startswith("delconfirm:"):
        db.delete_video(data.split(":", 1)[1])
        await query.edit_message_text("🗑 Deleted.", reply_markup=main_keyboard())
    elif data == "settings":
        await settings_command(update, context)
    elif data == "toggle_photos":
        settings["accept_photos"] = not bool(settings.get("accept_photos", False))
        db.set_setting("accept_photos", settings["accept_photos"])
        await query.edit_message_reply_markup(reply_markup=settings_keyboard())
    elif data == "toggle_pause":
        settings["pause_auto_flush"] = not bool(settings.get("pause_auto_flush", False))
        db.set_setting("pause_auto_flush", settings["pause_auto_flush"])
        await query.edit_message_reply_markup(reply_markup=settings_keyboard())
    elif data == "toggle_strip":
        settings["strip_metadata"] = not bool(settings.get("strip_metadata", True))
        db.set_setting("strip_metadata", settings["strip_metadata"])
        await query.edit_message_reply_markup(reply_markup=settings_keyboard())
    elif data == "queue_status":
        await queue_status(update, context, callback=True)
    elif data == "flush":
        await flush_queue(update, context, callback=True)
    elif data == "stats":
        await stats_command(update, context)
    elif data.startswith("sendone:"):
        _, kind, uid = data.split(":", 2)
        item = db.get_photo(uid) if kind == "photo" else db.get_video(uid)
        if item:
            await context.bot.send_video(chat_id=update.effective_chat.id, video=item["file_id"])


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    tag_target = context.user_data.pop("awaiting_tag_for", None)
    if tag_target:
        db.add_tag(tag_target, update.effective_message.text.strip())
        await update.effective_message.reply_text("🏷 Tag saved.")
        return
    cap_target = context.user_data.pop("awaiting_caption_for", None)
    if cap_target:
        db.set_caption(cap_target, update.effective_message.text.strip())
        await update.effective_message.reply_text("✏️ Caption saved.")
        return
    await update.effective_message.reply_text("Send videos/photos or use /help.", reply_markup=main_keyboard())


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Unhandled Telegram update error", exc_info=context.error)


async def on_shutdown(application: Application) -> None:
    await asyncio.to_thread(db.close)


async def post_init(application: Application):
    for user_id in ADMIN_IDS:
        try:
            db.add_admin(user_id)
        except Exception:
            logger.exception("Could not sync admin ID %s", user_id)
    commands = [
        BotCommand("start", "Open menu"),
        BotCommand("finish", "Send queued videos"),
        BotCommand("search", "Search videos"),
        BotCommand("random", "Random video"),
        BotCommand("recent", "Recent videos"),
        BotCommand("clean", "Clean dead files"),
        BotCommand("stats", "Show stats"),
        BotCommand("settings", "Settings"),
        BotCommand("help", "Help"),
    ]
    try:
        await application.bot.set_my_commands(commands)
    except TelegramError:
        logger.warning("Could not update bot commands on startup")
    if application.job_queue:
        interval = max(30, int(settings.get("auto_flush_seconds", 120)))
        application.job_queue.run_repeating(auto_flush_job, interval=interval, first=interval)


async def main_async():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing.")
    if not ADMIN_IDS:
        raise RuntimeError("ADMIN_IDS is missing.")
    application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(on_shutdown)
        .build()
    )
    application.add_handler(CommandHandler(["start", "menu"], start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("search", search_command))
    application.add_handler(CommandHandler("random", random_command))
    application.add_handler(CommandHandler("recent", recent_command))
    application.add_handler(CommandHandler("duplicates", duplicates_command))
    application.add_handler(CommandHandler("clean", clean_command))
    application.add_handler(CommandHandler("tags", tags_command))
    application.add_handler(CommandHandler("tag", tag_command))
    application.add_handler(CommandHandler("untag", untag_command))
    application.add_handler(CommandHandler("caption", caption_command))
    application.add_handler(CommandHandler("favorites", favorites_command))
    application.add_handler(CommandHandler("delete", delete_command))
    application.add_handler(CommandHandler("export", export_command))
    application.add_handler(CommandHandler("addadmin", addadmin_command))
    application.add_handler(CommandHandler("removeadmin", removeadmin_command))
    application.add_handler(CommandHandler("listadmins", listadmins_command))
    application.add_handler(CommandHandler(["finish", "get"], flush_queue))
    application.add_handler(CallbackQueryHandler(callback_handler))
    application.add_handler(MessageHandler(filters.VIDEO, video_handler))
    application.add_handler(MessageHandler(filters.PHOTO, photo_handler))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    application.add_error_handler(error_handler)

    health_server = None
    if RENDER_URL:
        webhook_url = f"{RENDER_URL}/telegram"
        logger.info("Starting webhook listener on port %s", PORT)
        await application.initialize()
        await application.start()
        await application.updater.start_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path="telegram",
            webhook_url=webhook_url,
            secret_token=WEBHOOK_SECRET or None,
            drop_pending_updates=False,
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        from health_server import start_health_server
        health_server = start_health_server()
        logger.warning("Polling mode enabled; starting long polling")
        await application.initialize()
        await application.start()
        await application.updater.start_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
        if health_server:
            health_server.shutdown()


def main():
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        logger.info("Bot stopped")
    except Exception:
        logger.exception("Bot startup or runtime failed")
        raise


if __name__ == "__main__":
    main()
