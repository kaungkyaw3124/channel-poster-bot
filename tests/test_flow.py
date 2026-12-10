import asyncio, json, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bot"))
os.environ.update(BOT_TOKEN="123:ABC", OWNER_ID="42", ADS_CHANNEL_ID="-1001", PREMIUM_CHANNEL_ID="-1002", DB_PATH=tempfile.mktemp(), CHECK_EVERY_SECONDS="1", BATCH_WAIT_SECONDS="1")
import main, poster
from telegram import Update
from telegram.request import BaseRequest

calls = []
U = {"id": 42, "is_bot": False, "first_name": "J"}
CHAT = {"id": 42, "type": "private"}
def msg(mid=1, **extra): return {"message_id": mid, "date": int(time.time()), "chat": CHAT, **extra}

class FakeReq(BaseRequest):
    @property
    def read_timeout(self): return 5
    async def initialize(self): pass
    async def shutdown(self): pass
    async def do_request(self, url, method, request_data=None, **kw):
        ep = url.rsplit("/", 1)[1]
        params = request_data.parameters if request_data else {}
        calls.append((ep, params))
        if ep == "sendMediaGroup":
            params = dict(params)
        if ep == "getMe": r = {"id": 1, "is_bot": True, "first_name": "B", "username": "b"}
        elif ep == "sendMediaGroup": r = [msg(i) for i in range(len(params["media"]))]
        elif ep in ("answerCallbackQuery", "deleteWebhook"): r = True
        elif ep == "getChat": r = {"id": int(params["chat_id"]), "type": "channel", "title": "Snow Premium", "accent_color_id": 0, "max_reaction_count": 11}
        else: r = msg(99, text="x")
        return 200, json.dumps({"ok": True, "result": r}).encode()

poster.asyncio.sleep.__module__  # noop
n = [100]
def upd(**m):
    n[0] += 1
    return {"update_id": n[0], "message": msg(n[0], **{"from": U}, **m)}
def text(t):
    d = {"text": t}
    if t.startswith("/"): d["entities"] = [{"type": "bot_command", "offset": 0, "length": len(t.split()[0])}]
    return upd(**d)
def photo(i, cap=None, g=None):
    d = {"photo": [{"file_id": f"P{i}", "file_unique_id": f"p{i}", "width": 1, "height": 1}]}
    if cap: d["caption"] = cap
    if g: d["media_group_id"] = g
    return upd(**d)
def video(i, g=None):
    d = {"video": {"file_id": f"V{i}", "file_unique_id": f"v{i}", "width": 1, "height": 1, "duration": 1}}
    if g: d["media_group_id"] = g
    return upd(**d)
def cb(data):
    n[0] += 1
    return {"update_id": n[0], "callback_query": {"id": str(n[0]), "from": U, "chat_instance": "c", "data": data, "message": msg(5, **{"from": U}, text="x")}}

def sent(): 
    out = [(e, p.get("chat_id"), p.get("text") or "") for e, p in calls if e not in ("getMe",)]
    calls.clear(); return out

async def run():
    app = main.build_app(main.Application.builder().token("123:ABC").request(FakeReq()).get_updates_request(FakeReq()))
    await app.initialize(); await app.start()
    async def feed(u): await app.process_update(Update.de_json(u, app.bot))

    # stranger is ignored
    await feed({"update_id": 1, "message": msg(1, **{"from": {"id": 7, "is_bot": False, "first_name": "X"}}, text="hi")})
    assert sent() == [], "stranger got a reply"

    def caps():
        out = []
        for e, p in calls:
            if e == "sendMediaGroup":
                m = p["media"]; m = json.loads(m) if isinstance(m, str) else m
                out.append((p["chat_id"], m[0].get("caption") if isinstance(m[0], dict) else m[0].caption))
        return out

    # fast flow: /new, free album, auto done, premium batch, auto done, time
    await feed(text("/new"))
    print("new:", sent()[-1][2].splitlines()[0])
    for i in range(4): await feed(photo(i, g="A"))
    await feed(video(0, g="A"))
    await asyncio.sleep(1.6)
    s = sent(); print("auto 1:", s[-1][2].splitlines()[0]); assert "Free post done" in s[-1][2] and "Code 101" in s[-1][2]
    for i in range(12): await feed(video(10 + i, g="B" if i < 10 else "C"))
    await asyncio.sleep(1.6)
    s = sent(); print("auto 2:", s[-1][2].splitlines()[0]); assert "Premium done" in s[-1][2] and "12 videos (2 albums)" in s[-1][2]
    await feed(text("tomorrow 19:00"))
    s = sent(); assert s[-1][2].startswith("<b>Ready to schedule"), s[-1]
    await feed(cb("c:ok")); print(sent()[-1][2].splitlines()[0])

    posts = main.db.queued(); assert len(posts) == 1; pid = posts[0]["id"]
    assert posts[0]["data"]["code"] == "101"
    # edit time via list
    await feed(text("/list")); sent()
    await feed(cb(f"v:{pid}")); sent()
    await feed(cb(f"e:{pid}:time")); sent()
    await feed(text("+1m")); print("edit saved:", sent()[-1][2].splitlines()[0])
    # edit premium videos
    await feed(cb(f"e:{pid}:premium_media")); sent()
    for i in range(3): await feed(video(50 + i, g="E"))
    await asyncio.sleep(1.6)  # saves by itself, no /done
    assert "Saved post" in sent()[-1][2]
    assert len(main.db.get(pid)["data"]["premium_media"]) == 3
    # post now and let scheduler run
    await feed(cb(f"n:{pid}")); calls.clear()
    await asyncio.sleep(4)
    c = caps(); print("publish captions:", c)
    assert c[0] == (-1002, "Code 101")
    assert c[1][0] == -1001 and c[1][1].startswith("Code 101\n\n👉 Premium: https://t.me/c/2/")
    assert main.db.get(pid)["status"] == "posted"
    calls.clear()
    # next post gets 102; /new 205 sets the code; /skip premium; free text caption kept
    await feed(text("/new")); assert "Code 102" in sent()[-1][2]
    await feed(text("/new 205")); assert "Code 205" in sent()[-1][2]
    await feed(photo(9, cap="Promo text")); await asyncio.sleep(1.6)
    assert "Free post done" in sent()[-1][2]
    await feed(text("/skip")); assert "No premium" in sent()[-1][2]
    await feed(text("now")); await feed(cb("c:ok")); sent()
    p2 = main.db.queued()[-1]
    assert p2["data"]["code"] == "205" and p2["data"]["ad_text"] == "Promo text" and not p2["data"]["premium_media"]
    # edit code
    await feed(cb(f"e:{p2['id']}:code")); await feed(text("300")); sent()
    assert main.db.get(p2["id"])["data"]["code"] == "300"
    await asyncio.sleep(3)
    photos = [p for e, p in calls if e == "sendPhoto"]
    print("no-premium post caption:", repr(photos[0]["caption"]))
    assert photos[0]["chat_id"] == -1001 and photos[0]["caption"] == "Promo text\n\nCode 300"
    assert main.db.get(p2["id"])["status"] == "posted"
    # 20 premium videos sent as two albums of 10
    calls.clear()
    await feed(text("/new 400")); sent()
    for i in range(2): await feed(photo(70 + i, g="F"))
    await asyncio.sleep(1.6); assert "Free post done" in sent()[-1][2]
    for i in range(10): await feed(video(100 + i, g="G"))
    await asyncio.sleep(1.6)
    s = sent(); print("after 10:", s[-1][2]); assert "Send the second album" in s[-1][2]
    for i in range(10): await feed(video(200 + i, g="H"))
    await asyncio.sleep(1.6)
    s = sent(); print("after 20:", s[-1][2].splitlines()[0]); assert "20 videos (2 albums)" in s[-1][2]
    await feed(text("now")); await feed(cb("c:ok")); calls.clear()
    await asyncio.sleep(3)
    c = caps(); print("20-video captions:", c)
    assert c[0] == (-1002, "Code 400") and c[1] == (-1002, "Code 400") and c[2][0] == -1001
    # exactly 10 premium videos: tap "That's all" instead of waiting
    await feed(text("/new 401")); await feed(photo(80)); await asyncio.sleep(1.6)
    for i in range(10): await feed(video(300 + i, g="I"))
    await asyncio.sleep(1.6); sent()
    await feed(cb("b:done")); s = sent()
    print("button:", s[-1][2].splitlines()[0]); assert "10 videos (1 album)" in s[-1][2]
    await feed(text("/cancel")); sent()
    await app.stop(); await app.shutdown()
    print("FLOW OK")

asyncio.run(run())
