import asyncio
import json
import logging
import time
from datetime import timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError


LOG = logging.getLogger(__name__)
MEDIA = ("animation", "document", "video", "audio", "voice", "video_note", "sticker")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def markup(rows):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=data) for label, data in row] for row in rows
    ]) if rows else None


def pack(message):
    if message.text:
        return {"kind": "text", "body": message.text}
    if message.photo:
        return {"kind": "photo", "file": message.photo[-1].file_id, "body": message.caption or ""}
    for kind in MEDIA:
        media = getattr(message, kind)
        if media:
            return {"kind": kind, "file": media.file_id, "body": message.caption or ""}
    return None


async def send_payload(bot, chat, payload, heading=""):
    kind, body = payload["kind"], payload["body"]
    text = f"{heading}\n{body}".strip() if heading else body
    messages = []
    if kind == "text":
        if heading and len(text.encode("utf-16-le")) // 2 > 4096:
            messages.append(await bot.send_message(chat, heading, link_preview_options=NO_PREVIEW))
            text = body
        messages.append(await bot.send_message(chat, text, link_preview_options=NO_PREVIEW))
    else:
        send = getattr(bot, f"send_{kind}")
        if kind in {"video_note", "sticker"}:
            if heading:
                messages.append(await bot.send_message(chat, heading))
            messages.append(await send(chat, payload["file"]))
        else:
            if heading and len(text.encode("utf-16-le")) // 2 > 1024:
                messages.append(await bot.send_message(chat, heading))
                text = body
            messages.append(await send(chat, payload["file"], caption=text or None))
    return [message.message_id for message in messages]


async def deliver_notices(bot, store):
    while True:
        now = int(time.time())
        notice = store.one("""
            SELECT n.* FROM notices n WHERE n.next_at<=?
            AND NOT EXISTS(SELECT 1 FROM notices earlier WHERE earlier.chat=n.chat AND earlier.id<n.id)
            ORDER BY n.id LIMIT 1
        """, now)
        if not notice:
            await asyncio.sleep(1)
            continue
        try:
            buttons = json.loads(notice["buttons"]) if notice["buttons"] else None
            await bot.send_message(notice["chat"], notice["text"], reply_markup=markup(buttons),
                                   link_preview_options=NO_PREVIEW)
        except (Forbidden, BadRequest) as error:
            LOG.warning("Telegram rejected notification %s: %s", notice["id"], type(error).__name__)
        except TelegramError as error:
            delay = min(300, 2 ** min(notice["attempts"] + 1, 9))
            if isinstance(error, RetryAfter):
                wait = error.retry_after
                delay = int(wait.total_seconds() if isinstance(wait, timedelta) else wait) + 1
            store.write("UPDATE notices SET attempts=attempts+1,next_at=? WHERE id=?",
                        now + delay, notice["id"])
            continue
        store.write("DELETE FROM notices WHERE id=?", notice["id"])
        await asyncio.sleep(0.06)
