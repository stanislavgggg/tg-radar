# TG Radar

Reads Telegram channels and chats, finds what is useful for the marketing team, and turns betting channels' posts into
original posts for our own channels. Two separate spaces: **iGaming and marketing**, and **Betting**.

| Page | What it answers |
|---|---|
| Today | What happened in 24 hours, plus the morning digest with an archive |
| Weekly report | What is moving and what to test next week |
| Insights | Separate findings with category, evidence, usefulness 1-5 and links to the messages |
| Trends | Topics and GEOs against last week, over 8 weeks, and in how many chats |
| Posts | Posts that beat their own channel's usual views |
| Advertisers | Who buys attention in these chats and with what offer |
| Search | Full text of all messages and comments |
| Reposts | Drafts to approve, and routes from a source to our channel |
| Sources | Size, activity, value of each channel, and new channels found through forwards |
| Settings | Telegram accounts, editable prompts with history, people and roles, system state |

## Deploy on Railway

1. Push this folder to a private repo and create a service from it.
2. Attach a **volume mounted at `/data`**. The database, sessions and backups live there.
3. Set `SECRET_KEY`, `ADMIN_LOGIN`, `ADMIN_PASSWORD`, `ANTHROPIC_API_KEY`. The rest is in `.env.example`.
4. Open the public domain, sign in, go to **Settings → System → Check connections**. It makes real calls to Telegram,
   Claude and the bot, and names whatever is wrong.
5. Create logins for the team in **Settings → People**.

Keep exactly one replica. Locally: `pip install -r requirements-dev.txt`, `python -m pytest`, then set the variables plus
`COOKIE_SECURE=off` and run `uvicorn app.main:app`.

## Sources

Public channels are read from the `t.me/s/` web preview, without an account. Comments, group chats and private channels
need an account: **Settings → Telegram accounts**, enter the phone and the code, then tick the chats. The account must
already be a member of private ones. The service never joins, writes, reacts or marks as read; private conversations are
not listed; authors of comments are not stored. Sessions are encrypted. When Telegram asks an account to slow down, the
service rests it.

## Reposts

A route takes only posts published after it was created or resumed. The AI writes the draft, then code checks it:

| Check | Result |
|---|---|
| A number that is not in the source (odds, line, time) | Flagged, never goes out automatically |
| Link, @handle or site; promise of a win; 12 words in a row copied | Flagged, never goes out automatically |
| Same story in this channel within 24 hours; match already started | Skipped |
| Daily limit reached | Not published |

Automatic publishing needs an admin to set the route to Automatic **and** `AUTO_PUBLISH=on`. Images are not taken over.
The win-promise check covers EN, ES, LT, LV, HR/SR and RU wording, and is a safety net, not a guarantee.

## Roles

Viewer reads. Editor also manages sources, prompts, drafts and approval routes. Admin also manages people, Telegram
accounts and automatic routes. Changes are logged in Settings → System.

## Numbers

- **Usual views**: median of the channel's last 40 posts older than a day; needs at least 5.
- **ER**: average reactions ÷ views of posts older than a day.
- **Views trend**: median of 7 mature days against the 7 before; needs 3 posts in each.
- **Usefulness and evidence** are the AI's judgement. The source link is there to check it.

## Operations

- A backup is made nightly in `/data/backups`, the last 7 are kept. They are on the same volume, so copy one elsewhere from
  time to time. To restore: stop the service, replace `/data/radar.db`, delete `radar.db-wal` and `radar.db-shm`, start.
- Raw messages older than `RETENTION_DAYS` are removed, except those an insight cites.
- A job that fails 3 times in a row is reported to `ALERT_CHAT_ID`.
- If web channels suddenly fail, Telegram has probably changed its page: see `app/parser.py`.
- New columns or tables: append a migration to `MIGRATIONS` in `app/db.py`, never edit an old one.
