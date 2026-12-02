"""Turns a stored post into Telegram messages."""

import asyncio
import logging
import os

from telegram import InputMediaPhoto, InputMediaVideo, MessageEntity
from telegram.error import RetryAfter, TimedOut, NetworkError

log = logging.getLogger(__name__)

ALBUM_MAX = 10
CAPTION_MAX = 1024
LINK_LABEL = os.environ.get("PREMIUM_LINK_TEXT", "👉 Premium:")
CODE_LABEL = os.environ.get("CODE_LABEL", "Code")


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


async def send_block(bot, chat_id, media, text=None, entities=None, protect=False, later_caption=None):
    """Send one media list (any length) with an optional text.

    - Media is split into albums of 10. Albums after the first get
      later_caption (e.g. the post code), if given.
    - The text becomes the caption of the first album if it fits in 1024
      characters. Otherwise the albums go without caption and the text
      follows as its own message.
    """
    ents = _entities(bot, entities)
    first_id = None
    caption_fits = bool(text) and tg_len(text) <= CAPTION_MAX
    groups = chunks(media) if media else []

    for gi, group in enumerate(groups):
        if gi == 0:
            cap = text if caption_fits else None
            cap_ents = ents if cap else None
        else:
            cap, cap_ents = later_caption, None
        if len(group) == 1:
            item = group[0]
            send = bot.send_photo if item["type"] == "photo" else bot.send_video
            key = "photo" if item["type"] == "photo" else "video"
            sent = await _call(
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
            sent = await _call(bot.send_media_group, chat_id=chat_id, media=album, protect_content=protect)
            sent = sent[0]
        if first_id is None:
            first_id = sent.message_id
        await asyncio.sleep(1)  # be gentle with channel flood limits

    if text and not caption_fits:
        sent = await _call(
            bot.send_message, chat_id=chat_id, text=text, entities=ents, protect_content=protect
        )
        if first_id is None:
            first_id = sent.message_id
    return first_id


def post_link(chat, message_id):
    """Public channel -> t.me/name/123. Private -> t.me/c/<id>/123 (members only)."""
    if chat.username:
        return f"https://t.me/{chat.username}/{message_id}"
    internal = str(chat.id).removeprefix("-100")
    return f"https://t.me/c/{internal}/{message_id}"


def with_link(text, link):
    """Ad text + the premium link at the end. Existing formatting is untouched."""
    line = f"{LINK_LABEL} {link}"
    return f"{text}\n\n{line}" if text else line


def with_code(text, code):
    """Add the post code (e.g. 'Code 101') at the end, keeping formatting intact."""
    if not code:
        return text
    line = f"{CODE_LABEL} {code}"
    return f"{text}\n\n{line}" if text else line


def code_line(data):
    return f"{CODE_LABEL} {data['code']}" if data.get("code") else None


def ad_caption(data, link=None):
    text = with_code(data.get("ad_text"), data.get("code"))
    return with_link(text, link) if link else text


def premium_caption(data):
    return with_code(data.get("premium_text"), data.get("code"))


def has_premium(data):
    return bool(data.get("premium_media") or data.get("premium_text"))


async def publish(bot, db, post, ads_channel, premium_channel):
    """1) Premium content to the Premium channel (protected).
    2) Ad to the Ads channel, with a link to that premium post.

    Progress is saved after each step, so a retry after a failure never
    posts the same part twice."""
    data = post["data"]
    done = set(data.get("progress", []))

    def mark(key):
        done.add(key)
        data["progress"] = sorted(done)
        db.update(post["id"], data=data)

    if has_premium(data) and "premium" not in done:
        first_id = await send_block(bot, premium_channel, data.get("premium_media", []),
                                    premium_caption(data), data.get("premium_entities"), True,
                                    later_caption=code_line(data))
        chat = await _call(bot.get_chat, premium_channel)
        data["premium_link"] = post_link(chat, first_id)
        mark("premium")

    if "ads" not in done:
        text = ad_caption(data, data.get("premium_link"))
        await send_block(bot, ads_channel, data["ad_media"], text, data.get("ad_entities"), False)
        mark("ads")


async def preview(bot, chat_id, data):
    """Show the owner exactly what each channel will get."""
    if has_premium(data):
        await bot.send_message(chat_id, "👀 Preview: Premium channel (protected)")
        await send_block(bot, chat_id, data.get("premium_media", []),
                         premium_caption(data), data.get("premium_entities"),
                         later_caption=code_line(data))
    await bot.send_message(chat_id, "👀 Preview: Ads channel")
    text = ad_caption(data, "(link to the premium post goes here)" if has_premium(data) else None)
    await send_block(bot, chat_id, data["ad_media"], text, data.get("ad_entities"))
