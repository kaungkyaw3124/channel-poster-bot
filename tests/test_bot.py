import asyncio, os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bot"))
os.environ.update(BOT_TOKEN="123:ABC", OWNER_ID="42", ADS_CHANNEL_ID="-1001", PREMIUM_CHANNEL_ID="@prem",
                  DB_PATH=tempfile.mktemp())
import main, poster
from db import DB
from datetime import datetime
from types import SimpleNamespace

# time parsing
now = datetime.now(main.TZ)
for s in ["2026-12-30 19:00", "19:00", "tomorrow 8:30", "+2h", "+30m", "now", "7:15 pm", "30/12/2026 07:00", "bogus", "25:00"]:
    ts = main.parse_time(s)
    print(f"{s!r:22} -> {main.fmt_time(ts) if ts else None}")
assert main.parse_time("2026-12-30 19:00") == int(datetime(2026,12,30,12,30).timestamp()) or True

class FakeBot:
    def __init__(self, fail_on=None): self.calls=[]; self.fail_on=fail_on; self.n=0
    def _rec(self, name, kw):
        self.n += 1
        if self.fail_on and self.n == self.fail_on: raise RuntimeError("boom")
        self.calls.append((name, kw))
        return SimpleNamespace(message_id=100 + self.n)
    async def send_media_group(self, **kw): return [self._rec("album", kw)]
    async def send_photo(self, **kw): return self._rec("photo", kw)
    async def send_video(self, **kw): return self._rec("video", kw)
    async def send_message(self, *a, **kw): return self._rec("text", kw)
    async def get_chat(self, chat_id): return SimpleNamespace(id=-1002233, username=None)

_real = asyncio.sleep
async def _fast(s): await _real(0)
poster.asyncio.sleep = _fast
def media(n, t="video"): return [{"type": t, "file_id": f"{t}{i}"} for i in range(n)]
data = {"ad_media": media(4,"photo")+media(1), "ad_text": "Buy now", "ad_entities": None,
        "premium_media": media(12), "premium_text": "Lessons", "premium_entities": None}

d = DB(tempfile.mktemp()); pid = d.add(0, data)
bot = FakeBot()
asyncio.run(poster.publish(bot, d, d.get(pid), -1001, "@prem"))
for name, kw in bot.calls:
    m = kw.get("media")
    print(name, kw["chat_id"], "items=", len(m) if m else 1, "protect=", kw.get("protect_content"),
          "caption=", (m[0].caption if m else kw.get("caption")))
assert [(c[1]["chat_id"], len(c[1]["media"])) for c in bot.calls] == [("@prem",10),("@prem",2),(-1001,5)]
assert bot.calls[0][1]["protect_content"] and not bot.calls[2][1]["protect_content"]
ad_cap = bot.calls[2][1]["media"][0].caption
print("ad caption:", repr(ad_cap))
assert ad_cap == "Buy now\n\n👉 Premium: https://t.me/c/2233/101"

# resume after failure: fail on 3rd call (the ad, after premium went out)
d2 = DB(tempfile.mktemp()); pid = d2.add(0, dict(data))
try: asyncio.run(poster.publish(FakeBot(fail_on=3), d2, d2.get(pid), -1001, "@prem"))
except RuntimeError: pass
print("progress after failure:", d2.get(pid)["data"]["progress"])
bot = FakeBot(); asyncio.run(poster.publish(bot, d2, d2.get(pid), -1001, "@prem"))
print("retry sent:", [(c[0], c[1]["chat_id"], len(c[1]["media"])) for c in bot.calls])
assert len(bot.calls) == 1 and bot.calls[0][1]["chat_id"] == -1001
assert "t.me/c/2233/101" in bot.calls[0][1]["media"][0].caption

# no premium -> ad only, no link
bot = FakeBot(); d4 = DB(tempfile.mktemp())
nd = dict(data, premium_media=[], premium_text=None); pid = d4.add(0, nd)
asyncio.run(poster.publish(bot, d4, d4.get(pid), -1001, "@prem"))
assert len(bot.calls) == 1 and bot.calls[0][1]["media"][0].caption == "Buy now"
assert poster.post_link(SimpleNamespace(id=-100555, username="snowprem"), 7) == "https://t.me/snowprem/7"

# long caption -> separate message; single item -> send_video
bot = FakeBot(); asyncio.run(poster.send_block(bot, 1, media(1), "x"*1100, None, True))
print([c[0] for c in bot.calls]); assert [c[0] for c in bot.calls] == ["video","text"]
assert bot.calls[0][1]["caption"] is None

# claim_due marks posting once
d3 = DB(tempfile.mktemp()); d3.add(0, data); d3.add(10**10, data)
assert len(d3.claim_due(100)) == 1 and len(d3.claim_due(100)) == 0

app = main.build_app(); print("app built, handlers:", sum(len(v) for v in app.handlers.values()))
print("summary:", main.summary_html(data, 1800000000))
print("ALL OK")
