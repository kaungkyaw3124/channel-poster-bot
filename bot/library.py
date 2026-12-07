"""Movie & series library.

Owner: /movie <name> or /series <name>, then send the videos. The bot replies
✅ about 2 seconds after an album arrives. Episodes are numbered in order (or
from S01E05-style names in the caption or file name).

Members: /library (or /start). The bot checks they are in an access channel,
then they browse with buttons: Movies, or Series > Season > Episode. Videos are
sent with protect_content, so they can't be forwarded or saved.

Only Telegram file_ids are stored. Telegram keeps the files.
"""

import html
import logging
import os
import re
import sqlite3
import threading
import time

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

log = logging.getLogger("library")


def _chat(value: str):
    value = (value or "").strip()
    return int(value) if re.fullmatch(r"-?\d+", value) else value


OWNER_ID = int(os.environ.get("OWNER_ID") or 0)
DB_PATH = os.environ.get("DB_PATH", "/data/posts.db")
BATCH_WAIT = float(os.environ.get("BATCH_WAIT_SECONDS", "2"))
JOIN_URL = os.environ.get("LIBRARY_JOIN_URL", "").strip()
PAGE = 10      # titles per page
EP_PAGE = 40   # episode buttons per page
UPLOAD = "lib_upload"  # conversation state
ALL = frozenset({"movie", "series"})


def parse_access(raw: str, fallback):
    """'-100111=all, -100222=movies' -> [(chat, {"movie","series"}), (chat, {"movie"})]"""
    rules = []
    for part in re.split(r"[,\s]+", (raw or "").strip()):
        if not part:
            continue
        chat, _, scope = part.partition("=")
        kinds = {"movies": frozenset({"movie"}), "series": frozenset({"series"})}.get(scope.strip().lower(), ALL)
        rules.append((_chat(chat), kinds))
    if not rules and fallback:
        rules = [(fallback, ALL)]
    return rules


RULES = parse_access(os.environ.get("LIBRARY_ACCESS", ""), _chat(os.environ.get("PREMIUM_CHANNEL_ID", "")))


# ---------- storage ----------

class Store:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock, self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lib_titles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,              -- 'movie' or 'series'
                    name TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lib_episodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title_id INTEGER NOT NULL REFERENCES lib_titles(id) ON DELETE CASCADE,
                    season INTEGER NOT NULL,         -- 0 for movies
                    number INTEGER NOT NULL,         -- episode number, or movie part
                    file_id TEXT NOT NULL,
                    file_type TEXT NOT NULL,         -- 'video' or 'document'
                    UNIQUE (title_id, season, number)
                );
                """
            )

    def _q(self, sql, args=(), one=False):
        with self.lock:
            cur = self.conn.execute(sql, args)
            return cur.fetchone() if one else cur.fetchall()

    def _w(self, sql, args=()):
        with self.lock, self.conn:
            return self.conn.execute(sql, args)

    def find_or_create(self, kind, name):
        r = self._q("SELECT id FROM lib_titles WHERE kind=? AND lower(name)=lower(?)", (kind, name), one=True)
        if r:
            return r["id"], False
        cur = self._w("INSERT INTO lib_titles (kind, name, created_at) VALUES (?,?,?)", (kind, name, int(time.time())))
        return cur.lastrowid, True

    def title(self, tid):
        return self._q("SELECT * FROM lib_titles WHERE id=?", (tid,), one=True)

    def count(self, kind):
        return self._q(
            "SELECT COUNT(*) FROM lib_titles t WHERE kind=? AND EXISTS "
            "(SELECT 1 FROM lib_episodes e WHERE e.title_id=t.id)", (kind,), one=True)[0]

    def titles(self, kind, offset, limit):
        return self._q(
            "SELECT * FROM lib_titles t WHERE kind=? AND EXISTS "
            "(SELECT 1 FROM lib_episodes e WHERE e.title_id=t.id) "
            "ORDER BY lower(name) LIMIT ? OFFSET ?", (kind, limit, offset))

    def seasons(self, tid):
        return self._q("SELECT season, COUNT(*) n FROM lib_episodes WHERE title_id=? GROUP BY season ORDER BY season", (tid,))

    def episodes(self, tid, season):
        return self._q("SELECT * FROM lib_episodes WHERE title_id=? AND season=? ORDER BY number", (tid, season))

    def episode(self, eid):
        return self._q("SELECT * FROM lib_episodes WHERE id=?", (eid,), one=True)

    def next_after(self, ep):
        return self._q(
            "SELECT * FROM lib_episodes WHERE title_id=? AND (season>? OR (season=? AND number>?)) "
            "ORDER BY season, number LIMIT 1", (ep["title_id"], ep["season"], ep["season"], ep["number"]), one=True)

    def next_number(self, tid, season):
        return (self._q("SELECT MAX(number) FROM lib_episodes WHERE title_id=? AND season=?", (tid, season), one=True)[0] or 0) + 1

    def last_season(self, tid):
        return self._q("SELECT MAX(season) FROM lib_episodes WHERE title_id=?", (tid,), one=True)[0]

    def put(self, tid, season, number, file_id, file_type):
        """Save an episode. Returns True if it replaced an existing one."""
        old = self._q("SELECT id FROM lib_episodes WHERE title_id=? AND season=? AND number=?", (tid, season, number), one=True)
        if old:
            self._w("UPDATE lib_episodes SET file_id=?, file_type=? WHERE id=?", (file_id, file_type, old["id"]))
        else:
            self._w("INSERT INTO lib_episodes (title_id, season, number, file_id, file_type) VALUES (?,?,?,?,?)",
                    (tid, season, number, file_id, file_type))
        return bool(old)

    def delete_title(self, tid):
        self._w("DELETE FROM lib_episodes WHERE title_id=?", (tid,))
        self._w("DELETE FROM lib_titles WHERE id=?", (tid,))

    def delete_season(self, tid, season):
        self._w("DELETE FROM lib_episodes WHERE title_id=? AND season=?", (tid, season))


store = Store(DB_PATH)


# ---------- access ----------

_cache = {}  # user_id -> (kinds, expires)


def is_owner(user_id):
    return bool(OWNER_ID) and user_id == OWNER_ID


async def allowed(bot, user_id):
    """Which kinds ('movie', 'series') this user may watch."""
    if is_owner(user_id):
        return ALL
    hit = _cache.get(user_id)
    if hit and hit[1] > time.time():
        return hit[0]
    kinds = set()
    for chat, ks in RULES:
        if ks <= kinds:
            continue
        try:
            m = await bot.get_chat_member(chat, user_id)
            if m.status in ("creator", "administrator", "member") or (
                m.status == "restricted" and getattr(m, "is_member", False)
            ):
                kinds |= ks
        except Exception as e:
            log.warning("Membership check in %s failed: %s", chat, e)
    kinds = frozenset(kinds)
    _cache[user_id] = (kinds, time.time() + (300 if kinds else 20))
    return kinds


_join = {"url": JOIN_URL or None, "checked": bool(JOIN_URL)}


async def join_url(bot):
    if not _join["checked"] and RULES:
        _join["checked"] = True
        try:
            c = await bot.get_chat(RULES[0][0])
            _join["url"] = f"https://t.me/{c.username}" if c.username else getattr(c, "invite_link", None)
        except Exception as e:
            log.warning("Could not get join link: %s", e)
    return _join["url"]


def is_member_update(update: Update) -> bool:
    """Updates that anyone (not only the owner) may send: library commands and buttons."""
    if update.callback_query:
        return (update.callback_query.data or "").startswith("L:")
    msg = update.message
    if msg and msg.chat.type == "private" and msg.text:
        cmd = msg.text.split()[0].split("@")[0].lower()
        return cmd in ("/start", "/library")
    return False


# ---------- member browsing ----------

def _pages(total, size):
    return max(1, (total + size - 1) // size)


async def home(bot, user_id):
    kinds = await allowed(bot, user_id)
    if not kinds:
        rows = []
        url = await join_url(bot)
        if url:
            rows.append([Btn("⭐ Join to get access", url=url)])
        rows.append([Btn("🔄 I joined, check again", callback_data="L:chk")])
        return ("🔒 <b>The library is for members.</b>\nJoin the channel, then tap “I joined”.", Kb(rows))
    rows = []
    if "movie" in kinds:
        rows.append([Btn(f"🎬 Movies ({store.count('movie')})", callback_data="L:m:0")])
    if "series" in kinds:
        rows.append([Btn(f"📺 Series ({store.count('series')})", callback_data="L:s:0")])
    return "🍿 <b>Library</b>\nWhat do you want to watch?", Kb(rows)


def list_view(kind, page):
    total = store.count(kind)
    pages = _pages(total, PAGE)
    page = min(max(page, 0), pages - 1)
    k = "m" if kind == "movie" else "s"
    rows = [[Btn(t["name"], callback_data=f"L:t:{t['id']}:{page}")] for t in store.titles(kind, page * PAGE, PAGE)]
    nav = []
    if page > 0:
        nav.append(Btn("◀️ Prev", callback_data=f"L:{k}:{page - 1}"))
    if page < pages - 1:
        nav.append(Btn("Next ▶️", callback_data=f"L:{k}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([Btn("⬅️ Back", callback_data="L:home")])
    head = "🎬 <b>Movies</b>" if kind == "movie" else "📺 <b>Series</b>"
    text = f"{head} · {total}" + (f" · page {page + 1}/{pages}" if pages > 1 else "")
    if not total:
        text += "\nNothing here yet."
    return text, Kb(rows)


def movie_view(t, page, owner):
    parts = store.episodes(t["id"], 0)
    rows = [[Btn("▶️ Play" if len(parts) == 1 else f"▶️ Part {p['number']}", callback_data=f"L:p:{p['id']}")] for p in parts]
    if owner:
        rows.append([Btn("🗑 Delete movie", callback_data=f"L:dt:{t['id']}")])
    rows.append([Btn("⬅️ Back", callback_data=f"L:m:{page}")])
    return f"🎬 <b>{html.escape(t['name'])}</b>", Kb(rows)


def seasons_view(t, page):
    rows = [[Btn(f"Season {s['season']} · {s['n']} ep", callback_data=f"L:se:{t['id']}:{s['season']}:0")]
            for s in store.seasons(t["id"])]
    rows.append([Btn("⬅️ Back", callback_data=f"L:s:{page}")])
    return f"📺 <b>{html.escape(t['name'])}</b>\nPick a season:", Kb(rows)


def episodes_view(t, season, epage, owner):
    eps = store.episodes(t["id"], season)
    pages = _pages(len(eps), EP_PAGE)
    epage = min(max(epage, 0), pages - 1)
    shown = eps[epage * EP_PAGE:(epage + 1) * EP_PAGE]
    rows = [[Btn(f"E{e['number']}", callback_data=f"L:p:{e['id']}") for e in shown[i:i + 5]] for i in range(0, len(shown), 5)]
    nav = []
    if epage > 0:
        nav.append(Btn("◀️ Prev", callback_data=f"L:se:{t['id']}:{season}:{epage - 1}"))
    if epage < pages - 1:
        nav.append(Btn("Next ▶️", callback_data=f"L:se:{t['id']}:{season}:{epage + 1}"))
    if nav:
        rows.append(nav)
    if owner:
        rows.append([Btn(f"🗑 Delete season {season}", callback_data=f"L:ds:{t['id']}:{season}"),
                     Btn("🗑 Delete series", callback_data=f"L:dt:{t['id']}")])
    one_season = len(store.seasons(t["id"])) <= 1
    rows.append([Btn("⬅️ Back", callback_data="L:s:0" if one_season else f"L:t:{t['id']}:0")])
    return f"📺 <b>{html.escape(t['name'])}</b> · Season {season}\nPick an episode:", Kb(rows)


def ep_label(t, ep):
    if t["kind"] == "movie":
        n = len(store.episodes(t["id"], 0))
        return t["name"] + (f" · Part {ep['number']}" if n > 1 else "")
    return f"{t['name']} · S{ep['season']} E{ep['number']}"


async def play(bot, chat_id, ep):
    t = store.title(ep["title_id"])
    icon = "🎬" if t["kind"] == "movie" else "📺"
    nxt = store.next_after(ep)
    kb = None
    if nxt:
        label = f"Part {nxt['number']}" if t["kind"] == "movie" else f"S{nxt['season']} E{nxt['number']}"
        kb = Kb([[Btn(f"⏭ Next: {label}", callback_data=f"L:p:{nxt['id']}")]])
    send = bot.send_video if ep["file_type"] == "video" else bot.send_document
    key = "video" if ep["file_type"] == "video" else "document"
    await send(chat_id=chat_id, **{key: ep["file_id"]}, caption=f"{icon} {ep_label(t, ep)}",
               protect_content=True, reply_markup=kb)


async def cmd_library(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, kb = await home(context.bot, update.effective_user.id)
    await update.message.reply_html(text, reply_markup=kb)


async def _show(q, text, kb):
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def library_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user_id = update.effective_user.id
    owner = is_owner(user_id)
    parts = q.data.split(":")[1:]
    action, args = parts[0], [int(a) for a in parts[1:]]

    if action == "chk":
        _cache.pop(user_id, None)
    if action in ("home", "chk"):
        await q.answer()
        return await _show(q, *await home(context.bot, user_id))

    kinds = await allowed(context.bot, user_id)
    if not kinds:
        await q.answer()
        return await _show(q, *await home(context.bot, user_id))

    if action in ("m", "s"):
        kind = "movie" if action == "m" else "series"
        if kind not in kinds:
            return await q.answer("You don't have access to this.", show_alert=True)
        await q.answer()
        return await _show(q, *list_view(kind, args[0]))

    if action == "p":
        ep = store.episode(args[0])
        t = ep and store.title(ep["title_id"])
        if not t:
            return await q.answer("This video was removed.", show_alert=True)
        if t["kind"] not in kinds:
            return await q.answer("You don't have access to this.", show_alert=True)
        await q.answer("▶️ Sending…")
        return await play(context.bot, q.message.chat_id, ep)

    t = store.title(args[0])
    if not t:
        return await q.answer("This title was removed.", show_alert=True)
    if t["kind"] not in kinds:
        return await q.answer("You don't have access to this.", show_alert=True)

    if action == "t":
        page = args[1] if len(args) > 1 else 0
        if t["kind"] == "movie":
            partlist = store.episodes(t["id"], 0)
            if len(partlist) == 1 and not owner:
                await q.answer("▶️ Sending…")
                return await play(context.bot, q.message.chat_id, partlist[0])
            await q.answer()
            return await _show(q, *movie_view(t, page, owner))
        seasons = store.seasons(t["id"])
        await q.answer()
        if len(seasons) == 1:
            return await _show(q, *episodes_view(t, seasons[0]["season"], 0, owner))
        return await _show(q, *seasons_view(t, page))

    if action == "se":
        await q.answer()
        return await _show(q, *episodes_view(t, args[1], args[2] if len(args) > 2 else 0, owner))

    # owner-only deletes
    if not owner:
        return await q.answer()
    await q.answer()
    name = html.escape(t["name"])
    if action == "dt":
        kb = Kb([[Btn("Yes, delete", callback_data=f"L:dty:{t['id']}"), Btn("No", callback_data=f"L:t:{t['id']}:0")]])
        return await _show(q, f"Delete <b>{name}</b> and all its videos from the library?", kb)
    if action == "dty":
        store.delete_title(t["id"])
        back = "L:m:0" if t["kind"] == "movie" else "L:s:0"
        return await _show(q, f"🗑 Deleted <b>{name}</b>.", Kb([[Btn("⬅️ Back", callback_data=back)]]))
    if action == "ds":
        s = args[1]
        kb = Kb([[Btn("Yes, delete", callback_data=f"L:dsy:{t['id']}:{s}"), Btn("No", callback_data=f"L:se:{t['id']}:{s}:0")]])
        return await _show(q, f"Delete <b>{name}</b> season {s}?", kb)
    if action == "dsy":
        store.delete_season(t["id"], args[1])
        return await _show(q, f"🗑 Deleted <b>{name}</b> season {args[1]}.",
                           Kb([[Btn("⬅️ Back", callback_data=f"L:t:{t['id']}:0")]]))


# ---------- owner upload ----------

def _stop_posting_flow(context, chat_id):
    """Switching to the library ends any half-made post, so its timer can't fire later."""
    for k in ("draft", "edit", "post_at", "phase"):
        context.user_data.pop(k, None)
    for name in (f"batch:{chat_id}", f"editsave:{chat_id}"):
        for j in context.job_queue.get_jobs_by_name(name):
            j.schedule_removal()


def cancel_upload(context, chat_id):
    context.user_data.pop("lib", None)
    for j in context.job_queue.get_jobs_by_name(f"libbatch:{chat_id}"):
        j.schedule_removal()


async def _start(update, context, kind):
    name = " ".join(context.args or []).strip()[:100]
    if not name:
        example = "/movie Inception (2010)" if kind == "movie" else "/series Breaking Bad"
        await update.message.reply_html(f"Add the name after the command, like <code>{example}</code>")
        return None
    chat_id = update.message.chat_id
    _stop_posting_flow(context, chat_id)
    cancel_upload(context, chat_id)
    tid, created = store.find_or_create(kind, name)
    season = 0 if kind == "movie" else (store.last_season(tid) or 1)
    context.user_data["lib"] = {"tid": tid, "kind": kind, "name": name, "season": season, "next": None, "pending": []}
    n = html.escape(name)
    if kind == "movie":
        have = len(store.episodes(tid, 0))
        extra = "" if not have else f"\nIt already has {have} video(s). New ones are added as the next part."
        await update.message.reply_html(f"🎬 <b>{n}</b>{extra}\nSend the movie video now. I'll reply ✅.")
    else:
        have = len(store.episodes(tid, season))
        start = f"E{store.next_number(tid, season)}"
        extra = f" (has {have} episodes, next is {start})" if have else ""
        await update.message.reply_html(
            f"📺 <b>{n}</b> · Season {season}{extra}\n"
            "Send the episodes in order. Albums are fine. I'll reply ✅.\n"
            "/season 2 to switch season · /ep 5 to start at episode 5"
        )
    return UPLOAD


async def cmd_movie(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await _start(update, context, "movie")


async def cmd_series(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await _start(update, context, "series")


def _num_arg(context):
    try:
        n = int((context.args or [""])[0])
        return n if n > 0 else None
    except ValueError:
        return None


async def cmd_season(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lib = context.user_data.get("lib")
    n = _num_arg(context)
    if not lib or lib["kind"] != "series" or n is None:
        await update.message.reply_text("Use /series <name> first, then /season 2.")
        return None
    lib["season"], lib["next"] = n, None
    await update.message.reply_html(
        f"📺 <b>{html.escape(lib['name'])}</b> · Season {n}. Send the episodes, starting at E{store.next_number(lib['tid'], n)}."
    )
    return None


async def cmd_ep(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lib = context.user_data.get("lib")
    n = _num_arg(context)
    if not lib or lib["kind"] != "series" or n is None:
        await update.message.reply_text("Use /series <name> first, then /ep 5.")
        return None
    lib["next"] = n
    await update.message.reply_text(f"The next video will be E{n} (an existing E{n} gets replaced).")
    return None


async def upload_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lib = context.user_data.get("lib")
    msg = update.message
    if not lib:
        return None
    if msg.video:
        item = {"file_id": msg.video.file_id, "type": "video", "name": msg.video.file_name or ""}
    else:
        item = {"file_id": msg.document.file_id, "type": "document", "name": msg.document.file_name or ""}
    item.update(mid=msg.message_id, caption=msg.caption or "")
    lib["pending"].append(item)
    for j in context.job_queue.get_jobs_by_name(f"libbatch:{msg.chat_id}"):
        j.schedule_removal()
    context.job_queue.run_once(_flush_job, BATCH_WAIT, chat_id=msg.chat_id, user_id=msg.from_user.id,
                               name=f"libbatch:{msg.chat_id}")
    return None


async def upload_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Send the video itself (as a video or a file), not a photo.")
    return None


async def upload_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_html(
        "Send the videos now, or switch with /movie &lt;name&gt; or /series &lt;name&gt;. /cancel when you're finished."
    )
    return None


SE_RE = re.compile(r"[Ss](\d{1,2})\s*[ ._-]?\s*[Ee][Pp]?(\d{1,3})")
EP_RE = re.compile(r"(?:\b[Ee][Pp](?:isode)?|\b[Ee])[\s._-]?(\d{1,3})\b")


def guess_number(text):
    """'Show.S02E05.mkv' -> (2, 5); 'Episode 7' -> (None, 7); else (None, None)."""
    for t in text:
        if not t:
            continue
        m = SE_RE.search(t)
        if m:
            return int(m[1]), int(m[2])
    for t in text:
        if not t:
            continue
        m = EP_RE.search(t)
        if m:
            return None, int(m[1])
    return None, None


def _ranges(nums):
    nums = sorted(set(nums))
    out, start = [], None
    for i, n in enumerate(nums):
        if start is None:
            start = n
        if i == len(nums) - 1 or nums[i + 1] != n + 1:
            out.append(f"E{start}" if start == n else f"E{start}–E{n}")
            start = None
    return ", ".join(out)


async def _flush_job(context: ContextTypes.DEFAULT_TYPE):
    await flush(context, context.job.chat_id)


async def flush(context, chat_id):
    lib = context.user_data.get("lib")
    if not lib or not lib["pending"]:
        return
    items = sorted(lib["pending"], key=lambda i: i["mid"])
    lib["pending"] = []
    tid, name = lib["tid"], html.escape(lib["name"])
    if lib["kind"] == "movie":
        first = store.next_number(tid, 0)
        for i, it in enumerate(items):
            store.put(tid, 0, first + i, it["file_id"], it["type"])
        total = len(store.episodes(tid, 0))
        what = "1 video" if total == 1 else f"{total} parts"
        text = f"✅ <b>{name}</b> saved · {what}\nNext: /movie &lt;name&gt; or /series &lt;name&gt;"
    else:
        saved, replaced = {}, 0
        for it in items:
            season, number = guess_number([it["caption"], it["name"]])
            if season is not None:
                lib["season"] = season
            season = lib["season"]
            if number is None:
                number = lib["next"] or store.next_number(tid, season)
            lib["next"] = number + 1 if lib["next"] else None
            replaced += store.put(tid, season, number, it["file_id"], it["type"])
            saved.setdefault(season, []).append(number)
        lib["next"] = None
        lines = [f"✅ <b>{name}</b>"] + [f"Season {s}: {_ranges(n)} saved" for s, n in sorted(saved.items())]
        if replaced:
            lines.append(f"({replaced} replaced an existing episode)")
        lines.append(f"Send more for season {lib['season']}, or /season 2, /series &lt;name&gt;, /movie &lt;name&gt;.")
        text = "\n".join(lines)
    await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)


# ---------- wiring ----------

def entry_points():
    return [CommandHandler("movie", cmd_movie), CommandHandler("series", cmd_series)]


def states():
    return {
        UPLOAD: [
            MessageHandler(filters.VIDEO | filters.Document.ALL, upload_media),
            MessageHandler(filters.PHOTO, upload_photo),
            CommandHandler("season", cmd_season),
            CommandHandler("ep", cmd_ep),
            MessageHandler(filters.TEXT & ~filters.COMMAND, upload_text),
        ]
    }


def handlers():
    """Handlers that work outside the upload conversation (members included)."""
    return [
        CommandHandler("library", cmd_library),
        CallbackQueryHandler(library_cb, pattern=r"^L:"),
    ]
