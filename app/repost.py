"""Betting route: source post -> own-words draft -> checks in code -> approval (or auto) -> Telegram."""
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from . import analyze, config, db

log = logging.getLogger("repost")
NUM = re.compile(r"\d+(?:[.,:/]\d+)*")
LINK = re.compile(r"https?://|www\.|t\.me/|(?<!\w)@\w{4,}|\b[\w-]+\.(?:com|bet|casino|io|net|org|me|lt|lv|es|hr|ru|gg)\b", re.I)
PROMISE = re.compile(
    r"\bguarante|\b100\s?%|\bsure ?(?:bet|win|thing)|\brisk[- ]free|\bfixed match|\bgarantiz|\bgarantid|\bsin riesgo|"
    r"\bapuesta segura|\bgarantuo|\bgarantē|\bbe rizikos|\bbez riska|\bbez rizika|\bzagarantiran|\bгарант|\bбез риска", re.I)


def norm_nums(text):
    out = set()
    for n in NUM.findall(text or ""):
        n = n.replace(",", ".")
        out.add(n)
        if re.fullmatch(r"\d+\.\d+", n):
            out.add(n.rstrip("0").rstrip("."))
    return out


def problems(source, text, footer=""):
    """Hard checks that don't rely on the model's own word. The footer is ours, so it is not checked."""
    out = []
    extra = {n for n in norm_nums(text) if n not in norm_nums(source)}
    if extra:
        out.append("Numbers not in the source: " + ", ".join(sorted(extra)))
    if LINK.search(text):
        out.append("Contains a link or @handle")
    if PROMISE.search(text):
        out.append("Promises a win")
    if len(text) + len(footer) > 4000:
        out.append("Too long for Telegram")
    if len(text.strip()) < 20:
        out.append("Too short")
    if copied(source, text):
        out.append("Too close to the original wording")
    return out


def words(t):
    return re.findall(r"\w+", (t or "").lower())


def copied(source, text, run=12):
    """True if 12 words in a row are the same as in the source."""
    a, b = words(source), words(text)
    grams = {tuple(a[i:i + run]) for i in range(len(a) - run + 1)}
    return any(tuple(b[i:i + run]) in grams for i in range(len(b) - run + 1))


def same_story(a, b):
    x, y = ({w for w in words(t) if len(w) > 3 or w.isdigit()} for t in (a, b))
    return bool(x and y) and len(x & y) / min(len(x), len(y)) >= 0.6


def day_start():
    z = ZoneInfo(config.TZ)
    return int(datetime.now(z).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def published_today(target):
    return db.val("SELECT COUNT(*) FROM drafts d JOIN routes r ON r.id=d.route_id WHERE r.target=? AND "
                  "d.status IN('published','sending') AND d.published_at>=?", (target, day_start()))


async def make_drafts(limit=20):
    """Takes only posts published after the route was created, so switching a route on never floods a channel."""
    made, auto = 0, 0
    for r in db.rows("SELECT r.*,s.title source FROM routes r JOIN sources s ON s.id=r.source_id WHERE r.active=1 AND s.active=1"):
        for p in db.rows("SELECT m.id,m.text FROM messages m WHERE m.source_id=? AND m.is_comment=0 AND m.ts>? AND length(m.text)>=40 "
                         "AND COALESCE(m.label,'') NOT IN('ads','spam') AND NOT EXISTS(SELECT 1 FROM drafts d WHERE d.message_id=m.id AND d.route_id=?) "
                         "ORDER BY m.ts LIMIT ?", (r["source_id"], max(r["created"], db.now() - r["max_age_h"] * 3600), r["id"], limit)):
            try:
                a = await analyze.rewrite(p["text"], r["lang"], datetime.now(ZoneInfo(config.TZ)).isoformat(timespec="minutes"))
            except analyze.AIUnavailable:
                raise
            except analyze.AIError as e:
                a = {"usable": False, "reason": str(e)}
            text, event = str(a.get("text") or "").strip(), event_ts(a.get("event_time"))
            if a.get("usable") is not True:
                status, note = "skipped", str(a.get("reason") or "Not suitable")[:300]
            elif event and event <= db.now():
                status, note = "skipped", "The match has already started"
            elif any(same_story(text, d["text"]) for d in db.rows(
                    "SELECT d.text FROM drafts d JOIN routes r ON r.id=d.route_id WHERE r.target=? AND d.created>? "
                    "AND d.status IN('pending','published','sending')", (r["target"], db.now() - 86400))):
                status, note = "skipped", "The same story is already queued or published in this channel"
            else:
                status, note = "pending", "; ".join(problems(p["text"], text, r["footer"]))
            did = db.run("INSERT OR IGNORE INTO drafts(message_id,route_id,status,kind,text,note,event_at,created) VALUES(?,?,?,?,?,?,?,?)",
                         (p["id"], r["id"], status, str(a.get("kind") or "")[:20], text, note, event, db.now()))
            if status != "pending" or not did:
                continue
            made += 1
            if r["mode"] == "auto" and config.AUTO_PUBLISH and not note:
                try:
                    await publish(did, "auto")
                    auto += 1
                except PublishError as e:
                    log.warning("auto publish %s: %s", did, e)
    waiting = made - auto
    if waiting and config.ALERT_CHAT_ID:
        try:
            await bot("sendMessage", chat_id=config.ALERT_CHAT_ID, text=f"TG Radar: {waiting} new betting drafts to approve\n{config.PUBLIC_URL}/#reposts")
        except PublishError as e:
            log.warning("draft notice: %s", e)
    return made, auto


def event_ts(v):
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return int(d.timestamp()) if d.tzinfo else None
    except ValueError:
        return None


class PublishError(Exception):
    pass


async def bot(method, **kw):
    if not config.BOT_TOKEN:
        raise PublishError("PUBLISH_BOT_TOKEN is not set")
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"https://api.telegram.org/bot{config.BOT_TOKEN}/{method}", json=kw)
    except httpx.TransportError as e:
        # The URL carries the bot token, so it must never reach an error message.
        raise PublishError(f"No answer from Telegram ({type(e).__name__}). Check the channel before retrying.")
    d = r.json() if "json" in r.headers.get("content-type", "") else {}
    if not d.get("ok"):
        raise PublishError("Telegram: " + (d.get("description") or str(r.status_code)))
    return d["result"]


async def publish(draft_id, who):
    """who is 'auto' or the login of the person who pressed the button."""
    d = db.one("SELECT d.*,r.target,r.footer,r.daily_cap,r.max_age_h,m.text source,m.ts post_ts FROM drafts d JOIN routes r "
               "ON r.id=d.route_id JOIN messages m ON m.id=d.message_id WHERE d.id=?", (draft_id,))
    if not d:
        raise PublishError("Draft not found")
    if d["event_at"] and d["event_at"] <= db.now():
        db.run("UPDATE drafts SET status='skipped', note='The match has already started' WHERE id=? AND status IN('pending','failed')", (draft_id,))
        raise PublishError("The match has already started")
    if who == "auto":
        if problems(d["source"], d["text"], d["footer"]):
            raise PublishError("The draft did not pass the checks")
        if db.now() - d["post_ts"] > d["max_age_h"] * 3600:
            raise PublishError("The source post is too old")
    if not d["text"].strip() or len(d["text"]) + len(d["footer"]) > 4000:
        raise PublishError("The text is empty or too long for Telegram")
    # One statement checks the daily limit and claims the draft, so parallel clicks can't slip past either.
    if not db.run("UPDATE drafts SET status='sending', published_at=?, done_by=? WHERE id=? AND status IN('pending','failed') AND "
                  "(SELECT COUNT(*) FROM drafts x JOIN routes r ON r.id=x.route_id WHERE r.target=? AND x.status IN('published','sending') AND x.published_at>=?)<?",
                  (db.now(), who, draft_id, d["target"], day_start(), d["daily_cap"])):
        if published_today(d["target"]) >= d["daily_cap"]:
            raise PublishError(f"Daily limit for {d['target']} is reached ({d['daily_cap']})")
        raise PublishError("This draft has already been handled")
    try:
        m = await bot("sendMessage", chat_id=d["target"], text=d["text"] + (f"\n\n{d['footer']}" if d["footer"] else ""),
                      link_preview_options={"is_disabled": True})
    except Exception as e:
        db.run("UPDATE drafts SET status='failed', note=?, published_at=NULL WHERE id=?", (str(e)[:300], draft_id))
        raise e if isinstance(e, PublishError) else PublishError(type(e).__name__)
    db.run("UPDATE drafts SET status='published', note='', published_at=?, tg_msg_id=? WHERE id=?", (db.now(), m["message_id"], draft_id))
    db.audit(who, "publish", f"draft {draft_id} to {d['target']}")
    return m["message_id"]
