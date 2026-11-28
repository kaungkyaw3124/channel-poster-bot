"""Turns a stored post into Telegram messages."""

import asyncio
import logging

from telegram import InputMediaPhoto, InputMediaVideo, MessageEntity
from telegram.error import RetryAfter, TimedOut, NetworkError

log = logging.getLogger(__name__)

ALBUM_MAX = 10
CAPTION_MAX = 1024


def tg_len(text: str) -> int:
    """Telegram counts length in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def chunks(items, size=ALBUM_MAX):
    return [items[i : i + size] for i in range(0, len(items), size)]


async def _call(fn, *args, **kwargs):
    """Call the Bot API, waiting out flood limits and short network errors."""
    for attempt in range(5):
        try:
            return await fn(*args, **kwargs)
        except RetryAfter as e:
            ra = e.retry_after
            wait = (ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 1
            log.warning("Flood limit, waiting %.0fs", wait)
            await asyncio.sleep(wait)
        except (TimedOut, NetworkError) as e:
            if attempt == 4:
                raise
            log.warning("Network problem (%s), retrying", e)
            await asyncio.sleep(3 * (attempt + 1))
    raise RuntimeError("Gave up after retries")


def _entities(bot, raw):
    if not raw:
        return None
    return [MessageEntity.de_json(e, bot) for e in raw]


async def send_block(bot, chat_id, media, text=None, entities=None, protect=False):
    """Send one media list (any length) with an optional text.

    - Media is split into albums of 10.
    - The text becomes the caption of the first album if it fits in 1024
      characters. Otherwise the albums go without caption and the text
      follows as its own message.
    """
    ents = _entities(bot, entities)
    caption_fits = bool(text) and tg_len(text) <= CAPTION_MAX
    groups = chunks(media) if media else []

    for gi, group in enumerate(groups):
        cap = text if (caption_fits and gi == 0) else None
        cap_ents = ents if cap else None
        if len(group) == 1:
            item = group[0]
            send = bot.send_photo if item["type"] == "photo" else bot.send_video
            key = "photo" if item["type"] == "photo" else "video"
            await _call(
                send, chat_id=chat_id, **{key: item["file_id"]},
                caption=cap, caption_entities=cap_ents, protect_content=protect,
            )
        else:
            album = []
            for i, item in enumerate(group):
                cls = InputMediaPhoto if item["type"] == "photo" else InputMediaVideo
                if i == 0 and cap:
                    album.append(cls(item["file_id"], caption=cap, caption_entities=cap_ents))
                else:
                    album.append(cls(item["file_id"]))
            await _call(bot.send_media_group, chat_id=chat_id, media=album, protect_content=protect)
        await asyncio.sleep(1)  # be gentle with channel flood limits

    if text and not caption_fits:
        await _call(
            bot.send_message, chat_id=chat_id, text=text, entities=ents, protect_content=protect
        )


def build_steps(data, ads_channel, premium_channel):
    """The ordered list of sends for one post. Each has a stable key for resume."""
    steps = [
        ("ads:ad", ads_channel, data["ad_media"], data.get("ad_text"), data.get("ad_entities"), False),
        ("premium:ad", premium_channel, data["ad_media"], data.get("ad_text"), data.get("ad_entities"), True),
    ]
    if data.get("premium_media") or data.get("premium_text"):
        steps.append(
            ("premium:lessons", premium_channel, data.get("premium_media", []),
             data.get("premium_text"), data.get("premium_entities"), True)
        )
    return steps


async def publish(bot, db, post, ads_channel, premium_channel):
    """Run every step not yet done. Progress is saved after each step,
    so a retry after a failure never posts the same part twice."""
    data = post["data"]
    done = set(data.get("progress", []))
    for key, chat, media, text, ents, protect in build_steps(data, ads_channel, premium_channel):
        if key in done:
            continue
        await send_block(bot, chat, media, text, ents, protect)
        done.add(key)
        data["progress"] = sorted(done)
        db.update(post["id"], data=data)


async def preview(bot, chat_id, data):
    """Show the owner exactly what each channel will get."""
    await bot.send_message(chat_id, "👀 Preview: Ads channel")
    await send_block(bot, chat_id, data["ad_media"], data.get("ad_text"), data.get("ad_entities"))
    if data.get("premium_media") or data.get("premium_text"):
        await bot.send_message(chat_id, "👀 Preview: Premium channel (after the ad above, protected)")
        await send_block(bot, chat_id, data.get("premium_media", []),
                         data.get("premium_text"), data.get("premium_entities"))
