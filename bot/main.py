"""Scheduled channel posting bot.

Flow: /new -> ad photos/videos + ad text -> premium videos -> premium caption
-> time -> preview -> confirm. At the time, the premium lessons go to the
Premium channel (protected), then the ad goes to the Ads channel with a link
to that premium post.
"""

import html
import logging
import os
import re
import time
import warnings
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import BotCommand, BotCommandScopeChat, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

import library
import poster
from db import DB

warnings.filterwarnings("ignore", category=PTBUserWarning)
logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")


def _chat(value: str):
    value = (value or "").strip()
    return int(value) if re.fullmatch(r"-?\d+", value) else value


BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ.get("OWNER_ID") or 0)
ADS_CHANNEL = _chat(os.environ.get("ADS_CHANNEL_ID", ""))
PREMIUM_CHANNEL = _chat(os.environ.get("PREMIUM_CHANNEL_ID", ""))
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Yangon"))
DB_PATH = os.environ.get("DB_PATH", "/data/posts.db")
CHECK_EVERY = int(os.environ.get("CHECK_EVERY_SECONDS", "20"))
PREMIUM_MAX = 50  # safety cap per post
CODE_START = int(os.environ.get("CODE_START", "101"))
# One album = one batch. Telegram delivers an album as separate messages a few
# milliseconds apart, so we wait just long enough to catch them all.
BATCH_WAIT = float(os.environ.get("BATCH_WAIT_SECONDS", "2"))

db = DB(DB_PATH)

AD_MEDIA, AD_TEXT, PREM_MEDIA, PREM_TEXT, TIME, CONFIRM, COLLECT, CODE = range(8)
END = ConversationHandler.END


# ---------- small helpers ----------

def new_draft():
    return {
        "ad_media": [], "ad_text": None, "ad_entities": None,
        "premium_media": [], "premium_text": None, "premium_entities": None,
    }


def media_of(msg):
    if msg.photo:
        return {"type": "photo", "file_id": msg.photo[-1].file_id}
    if msg.video:
        return {"type": "video", "file_id": msg.video.file_id}
    return None


def ents(entities):
    return [e.to_dict() for e in entities] if entities else None


def fmt_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%a %d %b %Y, %H:%M")


def count_media(items) -> str:
    if not items:
        return "none"
    p = sum(1 for i in items if i["type"] == "photo")
    v = len(items) - p
    parts = []
    if p:
        parts.append(f"{p} photo{'s' if p != 1 else ''}")
    if v:
        parts.append(f"{v} video{'s' if v != 1 else ''}")
    return ", ".join(parts)


def short(text, n=60):
    if not text:
        return "none"
    text = text.replace("\n", " ")
    return text if len(text) <= n else text[: n - 1] + "…"


def parse_time(s: str):
    """Myanmar-time input -> unix ts. Returns None if not understood."""
    s = s.strip().lower()
    now = datetime.now(TZ)
    if s == "now":
        return int(now.timestamp())
    m = re.fullmatch(r"\+\s*(\d+)\s*(m|min|h|hr|d)", s)
    if m:
        n, unit = int(m[1]), m[2][0]
        delta = {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n)}[unit]
        return int((now + delta).timestamp())
    day = None
    if s.startswith("today "):
        day, s = now.date(), s[6:].strip()
    elif s.startswith("tomorrow "):
        day, s = (now + timedelta(days=1)).date(), s[9:].strip()
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})\s*(am|pm)?", s)
    if m:
        h, mi = int(m[1]), int(m[2])
        if m[3] == "pm" and h < 12:
            h += 12
        if m[3] == "am" and h == 12:
            h = 0
        if h > 23 or mi > 59:
            return None
        base = day or now.date()
        dt = datetime(base.year, base.month, base.day, h, mi, tzinfo=TZ)
        if day is None and dt <= now:
            dt += timedelta(days=1)  # "19:00" means the next 19:00
        return int(dt.timestamp())
    for f in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M"):
        try:
            return int(datetime.strptime(s, f).replace(tzinfo=TZ).timestamp())
        except ValueError:
            pass
    return None


def summary_html(data, post_at=None) -> str:
    lines = []
    if data.get("code"):
        lines.append(f"🔢 {html.escape(poster.CODE_LABEL)} <b>{html.escape(str(data['code']))}</b>")
    if post_at:
        lines.append(f"🕒 <b>{fmt_time(post_at)}</b> (Myanmar time)")
    lines.append(f"📣 Ad: {count_media(data['ad_media'])} · text: {html.escape(short(data.get('ad_text')))}")
    pm = data.get("premium_media", [])
    albums = (len(pm) + 9) // 10
    lines.append(
        f"🎓 Premium: {count_media(pm)}"
        + (f" ({albums} album{'s' if albums != 1 else ''})" if albums else "")
        + f" · caption: {html.escape(short(data.get('premium_text')))}"
    )
    if data.get("ad_text") and poster.tg_len(data["ad_text"]) > poster.CAPTION_MAX:
        lines.append("ℹ️ Ad text is over 1024 characters, so it will follow the album as its own message.")
    if data.get("premium_text") and poster.tg_len(data["premium_text"]) > poster.CAPTION_MAX:
        lines.append("ℹ️ Premium caption is over 1024 characters, so it will follow the albums as its own message.")
    return "\n".join(lines)


TIME_HELP = (
    "🕒 <b>When should I post?</b> (Myanmar time)\n"
    "Examples:\n"
    "<code>2026-11-30 19:00</code>\n"
    "<code>19:00</code> (the next 19:00)\n"
    "<code>tomorrow 8:30</code>\n"
    "<code>+2h</code> or <code>+30m</code>\n"
    "<code>now</code>"
)


# ---------- access control ----------

async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if OWNER_ID and user and user.id == OWNER_ID:
        return
    if OWNER_ID and library.is_member_update(update):
        return  # members may use /start, /library and the library buttons
    if not OWNER_ID and update.message and user:
        await update.message.reply_text(
            f"Your Telegram ID is {user.id}.\nPut it in .env as OWNER_ID=... and restart the bot."
        )
    raise ApplicationHandlerStop


# ---------- general commands ----------

HELP = (
    "<b>Channel posting bot</b>\n\n"
    "/new – create a scheduled post (/new 205 to pick the code)\n"
    "/list – see, edit or cancel queued posts\n"
    "/check – check the bot can post in both channels\n\n"
    "<b>Library</b>\n"
    "/movie Inception (2010) – then send the movie video\n"
    "/series Breaking Bad – then send the episodes (/season 2, /ep 5)\n"
    "/library – browse it like a member does (delete from there)\n\n"
    "/cancel – stop what you're doing\n\n"
    "Forward any message from a channel to me and I'll tell you its ID."
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not library.is_owner(update.effective_user.id):
        return await library.cmd_library(update, context)
    await update.message.reply_html(HELP)


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = []
    for name, chat in (("Ads", ADS_CHANNEL), ("Premium", PREMIUM_CHANNEL)):
        if not chat:
            lines.append(f"❌ {name}: not set in .env")
            continue
        try:
            c = await context.bot.get_chat(chat)
            me = await context.bot.get_chat_member(chat, context.bot.id)
            ok = me.status == "administrator" and getattr(me, "can_post_messages", True)
            lines.append(f"{'✅' if ok else '❌'} {name}: {html.escape(c.title or str(chat))}"
                         + ("" if ok else " (make the bot an admin with 'Post messages')"))
        except Exception as e:
            lines.append(f"❌ {name}: {html.escape(str(e))}")
    await update.message.reply_html("\n".join(lines))


async def forwarded(update: Update, context: ContextTypes.DEFAULT_TYPE):
    origin = update.message.forward_origin
    chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
    if chat:
        await update.message.reply_html(
            f"<b>{html.escape(chat.title or '')}</b>\nID: <code>{chat.id}</code>"
        )


# ---------- create / edit conversation ----------

async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not ADS_CHANNEL or not PREMIUM_CHANNEL:
        await update.message.reply_text("Set ADS_CHANNEL_ID and PREMIUM_CHANNEL_ID in .env first. Forward a channel message to me to get its ID.")
        return END
    library.cancel_upload(context, update.message.chat_id)
    code = " ".join(context.args).strip()[:20] if context.args else str(db.next_code(CODE_START))
    d = new_draft()
    d["code"] = code
    context.user_data.update(draft=d, edit=None, phase="ad")
    await update.message.reply_html(
        f"📦 <b>New post · {html.escape(poster.CODE_LABEL)} {html.escape(code)}</b>\n\n"
        "<b>1. Free post</b>\nSend all the free photos/videos now (up to 10). "
        "You can add text too. I'll reply ✅ when I have them.\n\n"
        "<i>Want a different code? Send /new 205</i>"
    )
    return COLLECT


# --- fast batch flow: the bot says "done" by itself when a batch stops arriving ---

def _timer_name(chat_id):
    return f"batch:{chat_id}"


def _cancel_timer(context, chat_id):
    for j in context.job_queue.get_jobs_by_name(_timer_name(chat_id)):
        j.schedule_removal()


def _restart_timer(context, chat_id, wait=None):
    _cancel_timer(context, chat_id)
    context.job_queue.run_once(
        _batch_timer, BATCH_WAIT if wait is None else wait, chat_id=chat_id, user_id=chat_id, name=_timer_name(chat_id)
    )


async def _batch_timer(context: ContextTypes.DEFAULT_TYPE):
    await _advance(context, context.job.chat_id)


async def _advance(context, chat_id):
    """Close the current batch and move to the next step."""
    ud = context.user_data
    d = ud.get("draft")
    if not d or ud.get("edit"):
        return
    over = d.pop("_over", 0)
    warn = f"\n⚠️ {over} item(s) were over the limit and were skipped." if over else ""
    code = html.escape(f"{poster.CODE_LABEL} {d.get('code')}")
    phase = ud.get("phase")
    if phase == "ad":
        if not d["ad_media"]:
            return
        ud["phase"] = "premium"
        text = (
            f"✅ <b>Free post done:</b> {count_media(d['ad_media'])} · {code}{warn}\n\n"
            "<b>2. Premium</b>\nSend all the premium videos now. I'll reply ✅ when I have them.\n"
            "/skip if there's no premium this time."
        )
    elif phase == "premium":
        ud["phase"] = "time"
        n = len(d["premium_media"])
        albums = (n + 9) // 10
        text = (
            f"✅ <b>Premium done:</b> {n} video{'s' if n != 1 else ''} "
            f"({albums} album{'s' if albums != 1 else ''}) · {code}{warn}\n\n<b>3. Time</b>\n" + TIME_HELP
        )
    else:
        return
    await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)


async def batch_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    d = ud["draft"]
    msg = update.message
    phase = ud.get("phase")
    if phase == "time":
        await msg.reply_text("I already have both batches. Send the time, or /new to start over.")
        return None
    key, limit, text_key = (
        ("ad_media", poster.ALBUM_MAX, "ad_text") if phase == "ad"
        else ("premium_media", PREMIUM_MAX, "premium_text")
    )
    if len(d[key]) >= limit:
        d["_over"] = d.get("_over", 0) + 1
    else:
        d[key].append(media_of(msg))
    if msg.caption and not d.get(text_key):
        d[text_key] = msg.caption
        d[text_key.replace("text", "entities")] = ents(msg.caption_entities)
    _restart_timer(context, msg.chat_id)
    return None


async def batch_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    d = ud["draft"]
    phase = ud.get("phase")
    if phase == "time":
        return await set_time(update, context)
    key = "ad" if phase == "ad" else "premium"
    d[f"{key}_text"], d[f"{key}_entities"] = update.message.text, ents(update.message.entities)
    if d[f"{key}_media"]:
        _restart_timer(context, update.message.chat_id)
    else:
        await update.message.reply_text("Got the text. Now send the photos/videos.")
    return None


async def batch_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/done closes the current batch right away instead of waiting."""
    chat_id = update.message.chat_id
    _cancel_timer(context, chat_id)
    phase = context.user_data.get("phase")
    if phase == "ad" and not context.user_data["draft"]["ad_media"]:
        await update.message.reply_text("Send at least one photo or video for the free post.")
    elif phase == "time":
        await update.message.reply_html(TIME_HELP)
    else:
        await _advance(context, chat_id)
    return None


async def batch_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    if ud.get("phase") != "premium":
        await update.message.reply_text("Nothing to skip here.")
        return None
    _cancel_timer(context, update.message.chat_id)
    d = ud["draft"]
    d["premium_media"], d["premium_text"], d["premium_entities"] = [], None, None
    ud["phase"] = "time"
    await update.message.reply_html("No premium this time.\n\n<b>3. Time</b>\n" + TIME_HELP)
    return None


# --- replacing media from /list: saves by itself shortly after the album arrives ---

def _schedule_save(context, chat_id):
    name = f"editsave:{chat_id}"
    for j in context.job_queue.get_jobs_by_name(name):
        j.schedule_removal()
    context.job_queue.run_once(_auto_save, BATCH_WAIT, chat_id=chat_id, user_id=chat_id, name=name)


async def _auto_save(context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("edit") and context.user_data.get("draft"):
        await _store_edit(context, context.job.chat_id)


def collect(key, limit):
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        d = context.user_data.get("draft")
        if not d or not context.user_data.get("edit"):
            await update.message.reply_text("That edit is already saved. Use /new for a new post or /list to edit one.")
            return END
        if len(d[key]) >= limit:
            d["_over"] = d.get("_over", 0) + 1
        else:
            d[key].append(media_of(update.message))
        _schedule_save(context, update.message.chat_id)
        return None
    return handler


async def as_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Please send it as a photo or video, not as a file, so it can go in an album.")


async def text_in_edit_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get("edit"):
        return END
    await update.message.reply_text("Send the photos/videos as one album. I'll save them by myself.")
    return None


async def edit_media_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = context.user_data.get("draft")
    if not d or not context.user_data.get("edit"):
        return END
    for j in context.job_queue.get_jobs_by_name(f"editsave:{update.message.chat_id}"):
        j.schedule_removal()
    if context.user_data["edit"]["field"] == "ad_media" and not d["ad_media"]:
        await update.message.reply_text("Send at least one photo or video for the free post.")
        return None
    return await save_edit(update, context)


async def set_ad_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = context.user_data["draft"]
    if update.message.text == "/skip":
        d["ad_text"] = d["ad_entities"] = None
    else:
        d["ad_text"], d["ad_entities"] = update.message.text, ents(update.message.entities)
    return await save_edit(update, context)


async def set_prem_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = context.user_data["draft"]
    if update.message.text == "/skip":
        d["premium_text"] = d["premium_entities"] = None
    else:
        d["premium_text"], d["premium_entities"] = update.message.text, ents(update.message.entities)
    return await save_edit(update, context)


async def set_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["draft"]["code"] = update.message.text.strip()[:20]
    return await save_edit(update, context)


async def set_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ts = parse_time(update.message.text)
    if ts is None:
        await update.message.reply_html("I didn't understand that time.\n\n" + TIME_HELP)
        return None
    if ts < time.time() - 60 and update.message.text.strip().lower() != "now":
        await update.message.reply_text(f"{fmt_time(ts)} is in the past. Send a future time, or 'now'.")
        return None
    context.user_data["post_at"] = ts
    if context.user_data.get("edit"):
        return await save_edit(update, context)
    return await show_confirm(update, context)


async def show_confirm(update, context):
    d = context.user_data["draft"]
    chat_id = update.effective_chat.id
    try:
        await poster.preview(context.bot, chat_id, d)
    except Exception as e:
        log.exception("preview failed")
        await context.bot.send_message(chat_id, f"⚠️ Preview failed: {e}")
    kb = Kb([
        [Btn("✅ Schedule", callback_data="c:ok")],
        [Btn("🕒 Change time", callback_data="c:time"), Btn("🗑 Discard", callback_data="c:discard")],
    ])
    await context.bot.send_message(
        chat_id, "<b>Ready to schedule</b>\n" + summary_html(d, context.user_data["post_at"]),
        parse_mode=ParseMode.HTML, reply_markup=kb,
    )
    return CONFIRM


async def confirm_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    action = q.data.split(":")[1]
    if action == "time":
        await q.message.reply_html(TIME_HELP)
        return TIME
    if action == "discard":
        await q.edit_message_text("Discarded. Nothing was scheduled.")
        context.user_data.pop("draft", None)
        return END
    d = context.user_data.pop("draft")
    d.pop("_over", None)
    post_at = context.user_data.pop("post_at")
    post_id = db.add(post_at, d)
    await q.edit_message_text(
        f"✅ Post #{post_id} scheduled for <b>{fmt_time(post_at)}</b>.\nUse /list to edit or cancel it.",
        parse_mode=ParseMode.HTML,
    )
    return END


EDIT_PROMPTS = {
    "time": (TIME, TIME_HELP),
    "ad_text": (AD_TEXT, "Send the new ad text, or /skip to remove it."),
    "ad_media": (AD_MEDIA, "Send the new free photos/videos as one album (up to 10). They replace the old ones."),
    "premium_media": (PREM_MEDIA, "Send the new premium videos as one album. They replace the old ones. /skip for none."),
    "premium_text": (PREM_TEXT, "Send the new premium caption, or /skip to remove it."),
    "code": (CODE, "Send the new code, for example 205."),
}


async def edit_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, pid, field = q.data.split(":")
    post = db.get(int(pid))
    if not post or post["status"] not in ("scheduled", "failed"):
        await q.message.reply_text("That post can't be edited now.")
        return END
    d = post["data"]
    if field == "ad_media":
        d["ad_media"] = []
    if field == "premium_media":
        d["premium_media"] = []
    context.user_data["draft"] = d
    context.user_data["post_at"] = post["post_at"]
    context.user_data["edit"] = {"id": post["id"], "field": field}
    state, prompt = EDIT_PROMPTS[field]
    await q.message.reply_html(f"Editing post #{post['id']}.\n{prompt}\n/cancel to stop.")
    return state


async def save_edit(update, context):
    await _store_edit(context, update.effective_chat.id)
    return END


async def _store_edit(context, chat_id):
    e = context.user_data.pop("edit")
    d = context.user_data.pop("draft")
    over = d.pop("_over", 0)
    post_at = context.user_data.pop("post_at")
    extra = {"status": "scheduled", "error": None} if e["field"] == "time" else {}
    db.update(e["id"], data=d, post_at=post_at, **extra)
    post = db.get(e["id"])
    warn = f"⚠️ {over} item(s) were over the limit and were skipped.\n" if over else ""
    await context.bot.send_message(
        chat_id, f"💾 Saved post #{e['id']}.\n{warn}\n" + view_text(post),
        parse_mode=ParseMode.HTML, reply_markup=view_kb(post),
    )


async def skip_premium(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["draft"]["premium_media"] = []
    return await save_edit(update, context)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _cancel_timer(context, update.message.chat_id)
    library.cancel_upload(context, update.message.chat_id)
    for k in ("draft", "edit", "post_at", "phase"):
        context.user_data.pop(k, None)
    await update.message.reply_text("Stopped. Nothing was changed.")
    return END


# ---------- list / view / actions ----------

STATUS_ICON = {"scheduled": "🕒", "failed": "⚠️", "posting": "⏳"}


def list_markup():
    posts = db.queued()
    if not posts:
        return "Nothing queued. Send /new to create a post.", None
    rows = [
        [Btn(f"{STATUS_ICON.get(p['status'], '')} #{p['id']}"
             + (f" · {poster.CODE_LABEL} {p['data']['code']}" if p["data"].get("code") else "")
             + f" · {fmt_time(p['post_at'])}",
             callback_data=f"v:{p['id']}")]
        for p in posts
    ]
    return f"<b>Queued posts ({len(posts)})</b>\nTap one to see, edit or cancel it.", Kb(rows)


def view_text(post):
    status = post["status"]
    t = f"<b>Post #{post['id']}</b> · {status}\n" + summary_html(post["data"], post["post_at"])
    if status == "failed" and post.get("error"):
        t += f"\n\n⚠️ Error: <code>{html.escape(post['error'][:300])}</code>"
        if post["data"].get("progress"):
            t += f"\nAlready sent: {', '.join(post['data']['progress'])} (won't be sent again)"
    return t


def view_kb(post):
    pid = post["id"]
    if post["status"] not in ("scheduled", "failed"):
        return Kb([[Btn("⬅️ Back", callback_data="l")]])
    rows = [
        [Btn("👀 Preview", callback_data=f"p:{pid}"),
         Btn("🔁 Retry now" if post["status"] == "failed" else "🚀 Post now", callback_data=f"n:{pid}")],
        [Btn("🕒 Time", callback_data=f"e:{pid}:time"), Btn("✏️ Ad text", callback_data=f"e:{pid}:ad_text")],
        [Btn("🖼 Ad media", callback_data=f"e:{pid}:ad_media"), Btn("🎓 Premium videos", callback_data=f"e:{pid}:premium_media")],
        [Btn("✏️ Premium caption", callback_data=f"e:{pid}:premium_text"), Btn("🔢 Code", callback_data=f"e:{pid}:code")],
        [Btn("🗑 Cancel post", callback_data=f"x:{pid}"), Btn("⬅️ Back", callback_data="l")],
    ]
    return Kb(rows)


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, kb = list_markup()
    await update.message.reply_html(text, reply_markup=kb)


async def list_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    parts = q.data.split(":")
    action = parts[0]
    if action == "l":
        text, kb = list_markup()
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    pid = int(parts[1])
    post = db.get(pid)
    if not post:
        await q.edit_message_text("That post no longer exists.")
        return
    if action == "v":
        await q.edit_message_text(view_text(post), parse_mode=ParseMode.HTML, reply_markup=view_kb(post))
    elif action == "p":
        await poster.preview(context.bot, q.message.chat_id, post["data"])
        await q.message.reply_html(view_text(post), reply_markup=view_kb(post))
    elif action == "n":
        if post["status"] in ("scheduled", "failed"):
            db.update(pid, status="scheduled", post_at=int(time.time()), error=None)
            await q.edit_message_text(f"🚀 Post #{pid} will go out within {CHECK_EVERY} seconds.")
    elif action == "x":
        kb = Kb([[Btn("Yes, cancel it", callback_data=f"xy:{pid}"), Btn("No", callback_data=f"v:{pid}")]])
        await q.edit_message_text(f"Cancel post #{pid}? It won't be posted.", reply_markup=kb)
    elif action == "xy":
        if post["status"] in ("scheduled", "failed"):
            db.update(pid, status="cancelled")
            await q.edit_message_text(f"🗑 Post #{pid} cancelled.")
        else:
            await q.edit_message_text(f"Post #{pid} is already {post['status']}.")


# ---------- the scheduler ----------

async def tick(context: ContextTypes.DEFAULT_TYPE):
    for post in db.claim_due(int(time.time())):
        pid = post["id"]
        try:
            await poster.publish(context.bot, db, post, ADS_CHANNEL, PREMIUM_CHANNEL)
            db.update(pid, status="posted", posted_at=int(time.time()), error=None)
            log.info("Posted #%s", pid)
            await context.bot.send_message(OWNER_ID, f"✅ Post #{pid} is live in both channels.")
        except Exception as e:
            log.exception("Post #%s failed", pid)
            db.update(pid, status="failed", error=str(e)[:500])
            kb = Kb([[Btn("Open post", callback_data=f"v:{pid}")]])
            try:
                await context.bot.send_message(
                    OWNER_ID, f"⚠️ Post #{pid} failed: {e}\nOpen it to retry.", reply_markup=kb
                )
            except Exception:
                log.exception("Could not notify owner")


# ---------- wiring ----------

async def post_init(app: Application):
    """Command menus: members see /library, the owner sees everything."""
    try:
        await app.bot.set_my_commands([BotCommand("library", "Browse movies & series")])
        if OWNER_ID:
            await app.bot.set_my_commands([
                BotCommand("new", "Create a scheduled post"),
                BotCommand("list", "Queued posts"),
                BotCommand("movie", "Add a movie: /movie Name"),
                BotCommand("series", "Add episodes: /series Name"),
                BotCommand("library", "Browse the library"),
                BotCommand("check", "Check channel access"),
                BotCommand("cancel", "Stop what you're doing"),
            ], scope=BotCommandScopeChat(OWNER_ID))
    except Exception:
        log.exception("Could not set the command menu")


def build_app(builder=None) -> Application:
    app = (builder or Application.builder().token(BOT_TOKEN)).build()
    app.add_handler(TypeHandler(Update, gate), group=-1)

    media = filters.PHOTO | filters.VIDEO
    text = filters.TEXT & ~filters.COMMAND
    conv = ConversationHandler(
        entry_points=[
            CommandHandler("new", cmd_new),
            CallbackQueryHandler(edit_entry, pattern=r"^e:\d+:\w+$"),
            *library.entry_points(),
        ],
        states={
            COLLECT: [
                MessageHandler(media, batch_media),
                MessageHandler(filters.Document.ALL, as_file),
                MessageHandler(text, batch_text),
                CommandHandler("done", batch_done),
                CommandHandler("skip", batch_skip),
            ],
            AD_MEDIA: [
                MessageHandler(media, collect("ad_media", poster.ALBUM_MAX)),
                MessageHandler(filters.Document.ALL, as_file),
                MessageHandler(text, text_in_edit_media),
                CommandHandler("done", edit_media_done),
            ],
            AD_TEXT: [
                MessageHandler(text, set_ad_text),
                CommandHandler("skip", set_ad_text),
            ],
            PREM_MEDIA: [
                MessageHandler(media, collect("premium_media", PREMIUM_MAX)),
                MessageHandler(filters.Document.ALL, as_file),
                MessageHandler(text, text_in_edit_media),
                CommandHandler("done", edit_media_done),
                CommandHandler("skip", skip_premium),
            ],
            PREM_TEXT: [
                MessageHandler(text, set_prem_text),
                CommandHandler("skip", set_prem_text),
            ],
            CODE: [MessageHandler(text, set_code)],
            TIME: [MessageHandler(text, set_time)],
            CONFIRM: [CallbackQueryHandler(confirm_cb, pattern=r"^c:")],
            **library.states(),
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel), CommandHandler("new", cmd_new)],
        allow_reentry=True,
        per_message=False,
    )
    app.add_handler(conv)
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("check", cmd_check))
    for h in library.handlers():
        app.add_handler(h)
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(list_cb, pattern=r"^(l|v|p|n|x|xy)(:\d+)?$"))
    app.add_handler(MessageHandler(filters.FORWARDED, forwarded))

    app.job_queue.run_repeating(tick, interval=CHECK_EVERY, first=5)
    return app


if __name__ == "__main__":
    if not OWNER_ID:
        log.warning("OWNER_ID is not set. Send /start to the bot to learn your ID.")
    build_app(Application.builder().token(BOT_TOKEN).post_init(post_init)).run_polling(allowed_updates=Update.ALL_TYPES)
