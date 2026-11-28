# Channel posting bot

A Telegram bot that you send photos, videos and text to. At the time you choose, it posts:

- **Premium channel:** the premium lesson videos in albums of 10 (12 videos become 10 + 2). Everything in Premium is protected, so it can't be forwarded or saved.
- **Ads channel:** the ad album (photos/videos + ad text), with a link to that premium post added at the end of the text.

Only you can use it. The bot stores only Telegram file IDs, texts and times in a small SQLite file. Telegram keeps the actual files.

## Setup (about 10 minutes)

1. **Create the bot.** In Telegram, open @BotFather, send `/newbot` and copy the token.
2. **Make it an admin in both channels.** In each channel: Settings → Administrators → Add admin → pick your bot and turn on **Post messages**.
3. **Put the code on your server** and create the settings file:
   ```bash
   cd channel-poster-bot
   cp .env.example .env
   nano .env          # paste BOT_TOKEN, leave the rest empty for now
   docker compose up -d --build
   ```
4. **Get your IDs.**
   - Send `/start` to your bot. It replies with your Telegram ID. Put it in `.env` as `OWNER_ID`.
   - Run `docker compose up -d` again so the bot knows it's you.
   - Forward one post from the Ads channel to the bot. It replies with the channel ID (like `-1001234567890`). Do the same for Premium. Put them in `.env` as `ADS_CHANNEL_ID` and `PREMIUM_CHANNEL_ID`.
   - Run `docker compose up -d` once more.
5. Send `/check`. You should see ✅ for both channels.

Keep `.env` private. Never paste the token in a chat.

## Making a post

1. `/new`
2. Send the ad photos and videos (up to 10, you can send them as one album). Then send the ad text, or `/done` if there's no text.
3. Send the premium lesson videos (any number). Then `/done`. Use `/skip` if this post has none.
4. Send a caption for the lessons, or `/skip`.
5. Send the time, in Myanmar time:
   - `2026-11-30 19:00`
   - `19:00` (the next 19:00)
   - `tomorrow 8:30`, `7:15 pm`
   - `+2h`, `+30m`
   - `now`
6. The bot shows you a preview of both channels. Tap **✅ Schedule**.

Bold, italic and links in your text are kept. A caption can be at most 1024 characters. If your text is longer, the bot posts it as a separate message right after the album.

The premium link line starts with `👉 Premium:`. To change that wording, set `PREMIUM_LINK_TEXT` in `.env`. For a private Premium channel, the link only opens for people who are members.

## Managing posts

`/list` shows everything queued. Tap a post to:

- 👀 Preview it again
- 🚀 Post now
- 🕒 Change the time, ✏️ the ad text or premium caption
- 🖼 Replace the ad media or 🎓 the premium videos
- 🗑 Cancel it

If a post fails (for example the bot was removed as admin), the bot messages you. Open the post and tap **🔁 Retry now**. Parts that already went out are not sent again.

`/cancel` stops whatever you're in the middle of.

## Useful commands on the server

```bash
docker compose logs -f        # watch what the bot is doing
docker compose restart        # restart after changing .env
docker compose down           # stop it
```

Your queue lives in `./data/posts.db`, so it survives restarts and updates.

## Notes

- The bot checks for due posts every 20 seconds, so a post can go out up to 20 seconds after its time.
- The server has to be running at the post time. If it's off, the post goes out as soon as the bot starts again.
- Videos must be sent as videos, not as files, so they can go in an album.
- Big videos are fine. The bot never downloads them. It reposts them by Telegram's file ID.

## Tests

```bash
pip install -r requirements.txt
python tests/test_bot.py      # time parsing, album splitting, retry without duplicates
python tests/test_flow.py     # a full /new → schedule → post run against a fake Telegram
```
