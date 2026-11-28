import asyncio, json, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bot"))
os.environ.update(BOT_TOKEN="123:ABC", OWNER_ID="42", ADS_CHANNEL_ID="-1001", PREMIUM_CHANNEL_ID="-1002", DB_PATH=tempfile.mktemp(), CHECK_EVERY_SECONDS="1")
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

    await feed(text("/new"))
    for i in range(4): await feed(photo(i, g="A"))
    await feed(video(0, g="A"))
    await asyncio.sleep(2)  # debounced ack
    s = sent(); print("ack:", [x[2][:60] for x in s])
    await feed(text("Big sale https://example.com"))
    print("after ad text:", sent()[-1][2][:40])
    for i in range(12): await feed(video(10 + i))
    await asyncio.sleep(2); print("prem ack:", sent()[-1][2])
    await feed(text("/done")); print(sent()[-1][2][:40])
    await feed(text("Lesson pack 1"))
    await feed(text("tomorrow 19:00"))
    s = sent(); print("preview calls:", [(e, x[:30]) for e, c, x in s])
    await feed(cb("c:ok")); print(sent()[-1][2])

    posts = main.db.queued(); assert len(posts) == 1; pid = posts[0]["id"]
    # edit time via list
    await feed(text("/list")); sent()
    await feed(cb(f"v:{pid}")); sent()
    await feed(cb(f"e:{pid}:time")); sent()
    await feed(text("+1m")); print("edit saved:", sent()[-1][2][:40])
    # edit premium videos
    await feed(cb(f"e:{pid}:premium_media")); sent()
    for i in range(3): await feed(video(50 + i))
    await feed(text("/done")); sent()
    assert len(main.db.get(pid)["data"]["premium_media"]) == 3
    # post now and let scheduler run
    await feed(cb(f"n:{pid}")); sent()
    await asyncio.sleep(4)
    s = sent(); print("publish:", [(e, c) for e, c, _ in s])
    assert [(e, c) for e, c, _ in s if e == "sendMediaGroup"] == [("sendMediaGroup", -1002), ("sendMediaGroup", -1001)]
    assert main.db.get(pid)["status"] == "posted"
    # cancel flow
    await feed(text("/new")); await feed(photo(9)); await feed(text("/done")); await feed(text("/skip"))
    await feed(text("now")); await feed(cb("c:discard")); sent()
    assert len(main.db.queued()) == 0
    await app.stop(); await app.shutdown()
    print("FLOW OK")

asyncio.run(run())
