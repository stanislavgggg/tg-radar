# TG Radar

Reads Telegram channels and chats, plus public RSS/Atom feeds, YouTube channels, subreddits, X accounts and Threads
profiles, finds what is useful for the marketing team, and turns betting channels' posts into original posts for our own
channels. Two separate spaces: **iGaming and marketing**, and **Betting**.

| Page | What it answers |
|---|---|
| Today | What happened in 24 hours, plus the morning digest with an archive |
| Signals | Stories that several independent sources covered, grouped by the topics in that window |
| Weekly report | What is moving and what to test next week |
| Insights | Separate findings with category, evidence, usefulness 1-5 and links to the messages |
| Trends | Topics and GEOs against last week, over 8–26 weeks or all stored history, and in how many chats |
| Posts | Posts that beat their own channel's usual views |
| Advertisers | Who buys attention in these chats and with what offer |
| Search | Full text of all messages and comments |
| Reposts | Drafts to approve, and routes from a source to our channel |
| Sources | Size, activity, value of each channel, and new channels found through forwards |
| Find channels | Any list of channels, checked and sorted automatically |
| Settings | Telegram accounts, editable prompts with history, people and roles, system state |

## Deploy on Railway

1. Push this folder to a private repo and create a service from it.
2. Attach a **volume mounted at `/data`**. The database, sessions and backups live there. Without that volume a Railway redeploy wipes the database; Settings shows a warning and an admin can download a backup.
3. Set `SECRET_KEY`, `ADMIN_LOGIN`, `ADMIN_PASSWORD`, `ANTHROPIC_API_KEY`. Optional X/Threads values are listed under Sources.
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

External sources need no paid API keys. Add them on **Sources** by picking the type:

| Type | What to paste |
|---|---|
| RSS / Atom | Any feed URL, including Substack, blogs and custom RSS bridges |
| YouTube | `@handle`, a channel URL, or a `UC...` id. Handles are resolved to the channel Atom feed |
| Reddit | `r/subreddit`, `subreddit`, or a subreddit URL. Public `.json` is tried first, then `.rss` |
| Threads | `@handle` or `threads.net/@handle`. Public profile first; optional RSS bridge in Settings |
| X | `@handle` or `x.com/handle`. Optional cookies (`auth_token` + `ct0`, or a Cookie header) and/or an RSS/Nitter bridge |

X cookies and bridge URLs live in **Settings → External sources**, or in `X_AUTH_TOKEN`, `X_CT0`, `X_COOKIE`,
`X_RSS_BRIDGE` and `THREADS_RSS_BRIDGE`. Secrets are encrypted with `SECRET_KEY` and are not shown again. If X or Threads
cannot be read, that source records the error and the rest of the collection run continues. "Open message" goes to the
original article, video, thread or post.

## Hundreds of channels

`app/seed_candidates.json` holds over 200 addresses collected from public catalogues. They are **not verified by hand**: the
service checks them itself after the first start, up to `VET_PER_RUN` (60) at a time.

1. Rules: has a public page, a post within 21 days, 200+ subscribers, enough text.
2. The AI reads recent posts and rates the fit. 4-5 is added, 3 waits for a person in **Find channels**, 1-2 is rejected.

Paste more lists on the same page. Every night, channels that at least two of our sources forward or mention are queued
too. Automatic adding stops at `MAX_SOURCES` (400). What counts as a good channel is the prompt "Choosing channels".

Sources with an active repost route are read every `COLLECT_EVERY_MIN` (20), the rest every `SLOW_EVERY_MIN` (60), and a
channel that failed 5 times in a row once a day. AI work runs in its own loop, so it never delays reposts. Bulk reading may
use 80% of `AI_DAILY_TOKENS`; the rest is kept for reposts and digests. After a large import the first analysis can take
several days to catch up within that limit: Settings → System shows how many messages are waiting.

## Languages

Sources can be in any language; the team doesn't have to read them. Insights, ads, digests and reports are written
straight in the team language (Settings → Prompts, English by default), at no extra cost. The **Posts** page is
translated automatically: the job after each analysis prepares the week and the month, anything else is translated on opening. In
Search and under insights a reader presses Translate. Each text is translated once and then shown to everybody from the database. Search can
also look for Russian equivalents of the query. The interface is in English and Russian, each person chooses.

## Quality rules

- **Channel footers.** Lines repeated under a channel's posts are cut before analysis. A sponsor in the footer is counted once.
- **One story, several channels.** Similar headlines within 5 days become one insight with "also in". It is a word comparison, so a
  heavily reworded copy can still appear separately.
- **Our markets** (Settings → Prompts): news about any other single country scores 2 at most. Default: LV, LT, HR, ES, RS.
- **Hidden markets** (same place, default RU): posts, insights, trends and digests skip news about these countries' home markets. Anything that also
  names another country or a platform stays. Search and the advertisers list still show everything. For Russia a word rule works on old and new
  posts at once; for other countries it relies on what the AI tagged.
- **Posts** shows only posts with at least 1.2 times the channel's usual views. **Trends** hides topics one chat raised once in **Active now**. **All history** keeps a topic that hit that bar in any week of the selected window, with its peak week.
- **Signals** builds topics from the tags, categories, GEOs and title terms already stored for the selected Space and dates. Nothing is hardcoded, and the page does not call the AI.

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
- Raw messages older than `RETENTION_DAYS` are removed, except those an insight cites. Insights, tags and digests stay, so past themes remain available.
- A job that fails 3 times in a row is reported to `ALERT_CHAT_ID`.
- If web channels suddenly fail, Telegram has probably changed its page: see `app/parser.py`.
- New columns or tables: append a migration to `MIGRATIONS` in `app/db.py`, never edit an old one.
