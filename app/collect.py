"""Public channels are read from the t.me/s web preview: no account, nothing to ban.
A Telegram account is used for what the preview can't show: comments, groups, private channels."""
import asyncio
import logging
from datetime import datetime, timezone

import httpx
from telethon import errors

from . import config, db, external, telegram
from .parser import NoPreview, parse_page

log = logging.getLogger("collect")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
_lock = asyncio.Lock()


def http_client():
    return httpx.AsyncClient(timeout=25, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "en"})


async def fetch_web(client, handle, known_max, pages):
    """Newest page first, then older ones until we meet a post we already have."""
    posts, meta, before = {}, None, None
    for n in range(max(1, pages)):
        for attempt in range(3):
            r = await client.get(f"https://t.me/s/{handle}", params={"before": before} if before else None)
            if r.status_code != 429 and r.status_code < 500:
                break
            wait = r.headers.get("retry-after", "")
            await asyncio.sleep(min(60, int(wait) if wait.isdigit() else 5 * (attempt + 1)))
        r.raise_for_status()
        try:
            page = parse_page(r.text, handle)
        except NoPreview:
            if n == 0:
                raise
            break
        meta = meta or page
        fresh = [p for p in page["posts"] if p["msg_id"] not in posts]
        posts.update({p["msg_id"]: p for p in fresh})
        if not fresh:
            break
        before = min(p["msg_id"] for p in fresh)
        if before <= max(known_max, 1):
            break
        await asyncio.sleep(config.REQUEST_DELAY_MS / 1000)
    return {"title": meta["title"], "members": meta["subs"], "items": sorted(posts.values(), key=lambda p: p["msg_id"])}


class Accounts:
    """Opens accounts lazily, one connection each. An account Telegram throttles is rested, never pushed."""

    def __init__(self):
        self.open = {}

    async def get(self, prefer=None):
        accs = db.rows("SELECT * FROM tg_accounts WHERE active=1 AND paused_until<? ORDER BY id=? DESC, id", (db.now(), prefer or 0))
        if prefer:
            accs = [a for a in accs if a["id"] == prefer]
        for a in accs:
            if a["id"] in self.open:
                return a["id"], self.open[a["id"]]
            try:
                self.open[a["id"]] = c = await telegram.connect(a)
                db.run("UPDATE tg_accounts SET last_ok=?, last_error=NULL WHERE id=?", (db.now(), a["id"]))
                return a["id"], c
            except Exception as e:
                db.run("UPDATE tg_accounts SET last_error=? WHERE id=?", (str(e)[:300], a["id"]))
        return None, None

    async def rest(self, aid, seconds):
        db.run("UPDATE tg_accounts SET paused_until=?, last_error=? WHERE id=?",
               (db.now() + seconds + 60, f"Telegram asked to slow down, resting for {seconds // 60 + 1} min", aid))
        c = self.open.pop(aid, None)
        if c:
            await c.disconnect()

    async def close(self):
        for c in self.open.values():
            await c.disconnect()


async def collect_external(web, src):
    page = await external.fetch(web, src)
    new = db.save_messages(src["id"], page["items"])
    with db.conn() as c:
        c.execute("UPDATE sources SET title=COALESCE(NULLIF(?,''),title), members=COALESCE(?,members), last_ok=?, last_error=NULL, fails=0, "
                  "feed_url=COALESCE(NULLIF(?,''),feed_url) WHERE id=?",
                  (page.get("title") or "", page.get("members"), db.now(), page.get("feed_url") or "", src["id"]))
        if page.get("members"):
            c.execute("INSERT INTO members_history VALUES(?,?,?) ON CONFLICT DO UPDATE SET members=excluded.members",
                      (src["id"], datetime.now(timezone.utc).strftime("%Y-%m-%d"), page["members"]))
    return new


async def collect_one(web, accounts, src):
    if (src.get("platform") or "telegram") != "telegram":
        return await collect_external(web, src)
    known = db.val("SELECT COALESCE(MAX(msg_id),0) FROM messages WHERE source_id=? AND is_comment=0", (src["id"],))
    aid = None
    try:
        page = None
        if src["kind"] == "channel" and src["handle"]:
            try:
                page = await fetch_web(web, src["handle"], known, config.BACKFILL_PAGES)
            except NoPreview:
                pass
        if page is None:
            aid, c = await accounts.get(src["account_id"])
            if not c:
                raise RuntimeError("This chat has no public preview. Connect a Telegram account that can see it.")
            page = await telegram.read(c, src, known)
        new = db.save_messages(src["id"], page["items"])
        if src["kind"] == "channel":
            aid, c = await accounts.get(src["account_id"])
            if c:
                try:
                    new += await telegram.comments(c, src)
                except errors.FloodWaitError:
                    raise
                except errors.RPCError as e:
                    log.info("comments for %s: %s", src["title"], type(e).__name__)
    except errors.FloodWaitError as e:
        if aid:
            await accounts.rest(aid, e.seconds)
        raise RuntimeError(telegram.human(e))
    with db.conn() as c:
        c.execute("UPDATE sources SET title=COALESCE(NULLIF(?,''),title), members=COALESCE(?,members), last_ok=?, last_error=NULL, fails=0 WHERE id=?",
                  (page["title"], page["members"], db.now(), src["id"]))
        if page["members"]:
            c.execute("INSERT INTO members_history VALUES(?,?,?) ON CONFLICT DO UPDATE SET members=excluded.members",
                      (src["id"], datetime.now(timezone.utc).strftime("%Y-%m-%d"), page["members"]))
    return new


def due(hot=None):
    """Sources to read now. Repost sources every time, the rest every SLOW_EVERY_MIN, broken ones once a day."""
    out = []
    for s in db.rows("SELECT s.id,s.last_ok,s.fails,s.last_try,EXISTS(SELECT 1 FROM routes r WHERE r.source_id=s.id AND r.active=1) hot "
                     "FROM sources s WHERE s.active=1"):
        if hot is not None and bool(s["hot"]) != hot:
            continue
        wait = 86400 if s["fails"] >= 5 else 0 if s["hot"] else config.SLOW_EVERY_MIN * 60 - 120
        if db.now() - (s["last_try"] or 0) >= wait:
            out.append(s["id"])
    return set(out)


async def collect_all(ids=None):
    async with _lock:
        srcs = [s for s in db.rows("SELECT * FROM sources WHERE active=1 ORDER BY COALESCE(last_ok,0)") if ids is None or s["id"] in ids]
        accounts, total, failed = Accounts(), 0, 0
        try:
            async with http_client() as web:
                for s in srcs:
                    db.run("UPDATE sources SET last_try=? WHERE id=?", (db.now(), s["id"]))
                    try:
                        total += await collect_one(web, accounts, s)
                    except Exception as e:
                        failed += 1
                        msg = telegram.human(e) if isinstance(e, errors.RPCError) else str(e) or type(e).__name__
                        if (s.get("platform") or "telegram") != "telegram":
                            msg = str(e) or type(e).__name__
                        log.warning("%s: %s", s["handle"] or s["title"], msg)
                        db.run("UPDATE sources SET last_error=?, fails=fails+1 WHERE id=?", (msg[:300], s["id"]))
                    await asyncio.sleep(config.REQUEST_DELAY_MS / 1000)
        finally:
            await accounts.close()
        return {"sources": len(srcs), "new": total, "failed": failed}
