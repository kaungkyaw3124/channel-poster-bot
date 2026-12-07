"""Library: owner uploads a movie and a series, members browse and play, strangers are locked out."""
import asyncio, json, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bot"))
os.environ.update(BOT_TOKEN="123:ABC", OWNER_ID="42", ADS_CHANNEL_ID="-1001", PREMIUM_CHANNEL_ID="-1002",
                  DB_PATH=tempfile.mktemp(), BATCH_WAIT_SECONDS="0.5", CHECK_EVERY_SECONDS="60",
                  LIBRARY_ACCESS="-1002=all,-1003=movies", LIBRARY_JOIN_URL="https://t.me/+join")
import main, library
from telegram import Update
from telegram.request import BaseRequest

calls = []
MEMBERS = {(-1002, 7), (-1003, 8)}  # 7: premium (all), 8: basic (movies only), 9: nobody


def chat(uid): return {"id": uid, "type": "private"}
def user(uid): return {"id": uid, "is_bot": False, "first_name": "U"}
def msg(mid, uid=42, **extra): return {"message_id": mid, "date": int(time.time()), "chat": chat(uid), **extra}


class FakeReq(BaseRequest):
    @property
    def read_timeout(self): return 5
    async def initialize(self): pass
    async def shutdown(self): pass
    async def do_request(self, url, method, request_data=None, **kw):
        ep = url.rsplit("/", 1)[1]
        params = request_data.parameters if request_data else {}
        calls.append((ep, params))
        if ep == "getMe": r = {"id": 1, "is_bot": True, "first_name": "B", "username": "b"}
        elif ep == "getChatMember":
            uid, ch = int(params["user_id"]), int(params["chat_id"])
            st = "member" if (ch, uid) in MEMBERS else "left"
            r = {"status": st, "user": user(uid)}
        elif ep in ("answerCallbackQuery", "deleteWebhook"): r = True
        else: r = msg(99, text="x")
        return 200, json.dumps({"ok": True, "result": r}).encode()


n = [100]
def upd(uid=42, **m):
    n[0] += 1
    return {"update_id": n[0], "message": msg(n[0], uid, **{"from": user(uid)}, **m)}
def text(t, uid=42):
    d = {"text": t}
    if t.startswith("/"): d["entities"] = [{"type": "bot_command", "offset": 0, "length": len(t.split()[0])}]
    return upd(uid, **d)
def video(i, g=None, cap=None, name=None):
    v = {"file_id": f"V{i}", "file_unique_id": f"v{i}", "width": 1, "height": 1, "duration": 1}
    if name: v["file_name"] = name
    d = {"video": v}
    if g: d["media_group_id"] = g
    if cap: d["caption"] = cap
    return upd(**d)
def doc(i, name):
    return upd(document={"file_id": f"D{i}", "file_unique_id": f"d{i}", "file_name": name})
def cb(data, uid=42):
    n[0] += 1
    return {"update_id": n[0], "callback_query": {"id": str(n[0]), "from": user(uid), "chat_instance": "c",
            "data": data, "message": msg(5, uid, **{"from": user(1)}, text="x")}}


def last(ep=None):
    for e, p in reversed(calls):
        if ep is None and e in ("sendMessage", "editMessageText") or e == ep:
            return p
    return {}


def buttons(p):
    kb = p.get("reply_markup")
    kb = json.loads(kb) if isinstance(kb, str) else (kb.to_dict() if hasattr(kb, "to_dict") else kb)
    return [(b["text"], b.get("callback_data") or b.get("url")) for row in kb["inline_keyboard"] for b in row]


async def run():
    app = main.build_app(main.Application.builder().token("123:ABC").request(FakeReq()).get_updates_request(FakeReq()))
    await app.initialize(); await app.start()
    async def feed(u): await app.process_update(Update.de_json(u, app.bot))
    wait = lambda: asyncio.sleep(0.9)

    # --- owner uploads a movie (sent as a file) ---
    await feed(text("/movie Inception (2010)")); assert "Inception" in last()["text"]
    await feed(doc(1, "Inception.2010.mkv")); await wait()
    assert "✅ <b>Inception (2010)</b> saved · 1 video" in last()["text"], last()["text"]

    # --- a series: album of 3, then a batch named S02E01..02, then /ep to replace E2 ---
    await feed(text("/series Breaking Bad")); assert "Season 1" in last()["text"]
    for i in (3, 1, 2): pass
    for i in range(3): await feed(video(10 + i, g="A"))
    await wait()
    assert "Season 1: E1–E3 saved" in last()["text"], last()["text"]
    await feed(video(20, name="Breaking.Bad.S02E01.mp4")); await feed(video(21, cap="S02E02"))
    await wait()
    assert "Season 2: E1–E2 saved" in last()["text"], last()["text"]
    await feed(text("/season 1")); await feed(text("/ep 2")); await feed(video(30)); await wait()
    assert "Season 1: E2 saved" in last()["text"] and "replaced" in last()["text"], last()["text"]
    t = library.store.find_or_create("series", "breaking bad")[0]
    assert [e["file_id"] for e in library.store.episodes(t, 1)] == ["V10", "V30", "V12"]
    await feed(text("/movie Up")); await feed(video(40)); await feed(video(41)); await wait()
    assert "saved · 2 parts" in last()["text"]
    await feed(text("/cancel")); calls.clear()

    # posting flow still works after the library (and vice versa)
    await feed(text("/new")); assert "Code 101" in last()["text"]
    await feed(text("/movie Cars")); await feed(video(50)); await wait()
    assert "Cars" in last()["text"] and main.db.queued() == []
    await feed(text("/cancel"))

    # --- stranger (9): locked, gets join + recheck buttons; can't send videos to the bot ---
    calls.clear()
    await feed(text("/start", uid=9))
    p = last(); assert "for members" in p["text"]
    assert ("⭐ Join to get access", "https://t.me/+join") in buttons(p)
    await feed(cb("L:m:0", uid=9)); assert "for members" in last()["text"]
    calls.clear(); await feed(text("/new", uid=9)); assert not [c for c in calls if c[0] == "sendMessage"]

    # --- basic member (8): movies only ---
    await feed(text("/library", uid=8))
    b = buttons(last()); assert [x[1] for x in b] == ["L:m:0"], b
    await feed(cb("L:s:0", uid=8)); assert last("answerCallbackQuery").get("show_alert")
    await feed(cb("L:m:0", uid=8))
    b = buttons(last()); assert ("Cars", ) == (b[0][0],) and b[-1] == ("⬅️ Back", "L:home"), b
    inc = [x for x in b if x[0] == "Inception (2010)"][0]
    calls.clear(); await feed(cb(inc[1], uid=8))  # single-part movie plays right away
    p = last("sendDocument"); assert p["document"] == "D1" and p["protect_content"] is True and p["caption"] == "🎬 Inception (2010)"
    ep_bb = library.store.episodes(t, 1)[0]["id"]
    await feed(cb(f"L:p:{ep_bb}", uid=8)); assert last("answerCallbackQuery").get("show_alert")

    # --- premium member (7): series > season > episode, next button ---
    await feed(text("/library", uid=7)); assert len(buttons(last())) == 2
    await feed(cb("L:s:0", uid=7)); b = buttons(last()); assert b[0][0] == "Breaking Bad"
    await feed(cb(b[0][1], uid=7)); b = buttons(last())
    assert [x[0] for x in b] == ["Season 1 · 3 ep", "Season 2 · 2 ep", "⬅️ Back"], b
    await feed(cb(b[0][1], uid=7)); b = buttons(last())
    assert [x[0] for x in b][:3] == ["E1", "E2", "E3"] and not any("Delete" in x[0] for x in b), b
    calls.clear(); await feed(cb(b[2][1], uid=7))
    p = last("sendVideo"); assert p["video"] == "V12" and p["caption"] == "📺 Breaking Bad · S1 E3" and p["protect_content"]
    assert buttons(p)[0][0] == "⏭ Next: S2 E1"
    await feed(cb("L:dty:%d" % t, uid=7)); assert library.store.title(t)  # members can't delete

    # --- owner deletes a season and a movie from the browser ---
    await feed(cb(f"L:se:{t}:2:0")); assert any("Delete season 2" in x[0] for x in buttons(last()))
    await feed(cb(f"L:dsy:{t}:2")); assert [s["season"] for s in library.store.seasons(t)] == [1]
    up = library.store.find_or_create("movie", "Up")[0]
    await feed(cb(f"L:t:{up}:0")); assert [x[0] for x in buttons(last())][:2] == ["▶️ Part 1", "▶️ Part 2"]
    await feed(cb(f"L:dty:{up}")); assert library.store.count("movie") == 2

    # paging: 25 movies -> 3 pages
    for i in range(23):
        tid, _ = library.store.find_or_create("movie", f"Film {i:02d}"); library.store.put(tid, 0, 1, f"F{i}", "video")
    await feed(cb("L:m:0", uid=8)); assert "page 1/3" in last()["text"] and buttons(last())[-2] == ("Next ▶️", "L:m:1")
    await feed(cb("L:m:2", uid=8)); assert "page 3/3" in last()["text"]

    await app.stop(); await app.shutdown()
    print("LIBRARY OK")


assert library.guess_number(["", "Show.S02E05.1080p.mkv"]) == (2, 5)
assert library.guess_number(["Episode 7", ""]) == (None, 7)
assert library.guess_number(["Season finale", "movie.mp4"]) == (None, None)
asyncio.run(run())
