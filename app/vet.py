"""Chooses channels from a long list, so nobody has to open hundreds of them by hand.
Plain rules first (public, alive, not tiny), then Claude reads recent posts and rates the fit."""
import asyncio
import json

import httpx

from . import analyze, clean, collect, config, db, stats
from .parser import NoPreview, clean_handle

MIN_MEMBERS, MAX_SILENCE_DAYS, MIN_TEXT_POSTS = 200, 21, 3


def add(handles, project, origin):
    """Returns (queued, already known, not recognised). A channel rejected earlier is checked again only if a person asks."""
    new, known, bad = 0, 0, []
    for raw in handles:
        try:
            h = clean_handle(raw)
            if h.lstrip("-").isdigit():
                raise ValueError
        except ValueError:
            bad.append(raw)
            continue
        if db.val("SELECT 1 FROM sources WHERE handle=?", (h,)):
            known += 1
            continue
        n = db.run("INSERT OR IGNORE INTO candidates(handle,project,origin,created) VALUES(?,?,?,?)", (h, project, origin, db.now()))
        if not n and origin == "list":
            n = db.run("UPDATE candidates SET status='new',project=?,tries=0 WHERE handle=? AND status='rejected'", (project, h))
        new, known = new + bool(n), known + (not n)
    return new, known, bad


def from_discovery():
    """Channels at least two of ours point to are checked automatically, so the list keeps growing by itself."""
    return sum(add([o["handle"] for o in stats.discover(p, limit=100) if len(o["by"]) >= 2], p, "found")[0] for p in ("market", "betting"))


def waiting():
    return db.val("SELECT COUNT(*) FROM candidates WHERE status='new'" + ("" if config.ANTHROPIC_API_KEY else " AND checked IS NULL"))


def settle(handle, status, reason="", fit=None):
    db.run("UPDATE candidates SET status=?,reason=?,fit=COALESCE(?,fit),checked=? WHERE handle=?", (status, reason[:300], fit, db.now(), handle))


def accept(handle):
    c = db.one("SELECT * FROM candidates WHERE handle=?", (handle,))
    if not c:
        return 0
    i = db.run("INSERT OR IGNORE INTO sources(handle,title,project,kind,members,created) VALUES(?,?,?,'channel',?,?)",
               (c["handle"], c["title"] or c["handle"], c["project"], c["members"], db.now()))
    db.run("UPDATE candidates SET status='added',checked=? WHERE handle=?", (db.now(), handle))
    return i


async def look(web, c):
    """One page of the public preview. Returns True if the channel passed the plain rules."""
    h = c["handle"]
    try:
        p = await collect.fetch_web(web, h, 0, 1)
    except NoPreview:
        settle(h, "rejected", "No public page: a chat, a private channel, a person, or the address doesn't exist")
        return False
    except httpx.HTTPError as e:
        db.run("UPDATE candidates SET tries=tries+1 WHERE handle=?", (h,))
        if c["tries"] >= 4:
            settle(h, "rejected", f"The page could not be opened ({type(e).__name__})")
        return False
    foot = clean.footer([x["text"] for x in p["items"]])       # a sponsor line under every post must not make a good channel look like an ad
    for x in p["items"]:
        x["text"] = clean.strip_footer(x["text"], foot)
    posts = [x for x in p["items"] if len(x["text"]) >= 40]
    last = max((x["ts"] for x in p["items"]), default=0)
    first = min((x["ts"] for x in p["items"]), default=0)
    week = round(len(p["items"]) / max((db.now() - first) / 604800, 1 / 7), 1) if first else 0
    db.run("UPDATE candidates SET title=?,members=?,last_post=?,per_week=?,sample=?,checked=? WHERE handle=?",
           (p["title"], p["members"], last or None, week, json.dumps([x["text"][:500] for x in posts[-8:]], ensure_ascii=False), db.now(), h))
    for bad, why in ((last < db.now() - MAX_SILENCE_DAYS * 86400, f"No posts for more than {MAX_SILENCE_DAYS} days"),
                     ((p["members"] or 0) < MIN_MEMBERS, f"Fewer than {MIN_MEMBERS} subscribers"), (len(posts) < MIN_TEXT_POSTS, "Almost no text in the posts")):
        if bad:
            settle(h, "rejected", why)
            return False
    return True


async def rate(project, batch):
    """5 and 4 are added, 3 goes to a person, the rest is rejected."""
    data = {"space": project, "channels": [{"handle": c["handle"], "title": c["title"], "subscribers": c["members"], "posts": json.loads(c["sample"] or "[]")} for c in batch]}
    ans = await analyze.ask(config.MODEL_FAST, analyze.prompt("selection") + '\n\nReturn {"channels":[{"handle":"as given","fit":1-5,"reason":"one short sentence in '
                            + analyze.language() + '"}]}. 5 = read daily, 4 = clearly useful, 3 = unsure, 1-2 = not useful. Rate every channel. '
                            f'All of them are for the {project} space: use only that space\'s criteria. Sponsor mentions beside useful posts are normal here. '
                            f'A channel mostly about the home market of {", ".join(stats.skipped(project)) or "no country"} is at most 2; a language alone says nothing about the market.', data, 6000)
    got = {str(x.get("handle", "")).lower().lstrip("@"): x for x in analyze.lst(ans, "channels") if isinstance(x, dict)}
    out = {"added": 0, "review": 0, "rejected": 0}
    for c in batch:
        x = got.get(c["handle"].lower())
        fit = x.get("fit") if x else None
        if not isinstance(fit, int) or isinstance(fit, bool) or not 1 <= fit <= 5:
            fit, reason = 3, "The AI gave no clear answer"
        else:
            reason = analyze.txt(x.get("reason"), 300)
        full = db.val("SELECT COUNT(*) FROM sources WHERE active=1") >= config.MAX_SOURCES
        status = "rejected" if fit <= 2 else "review" if fit == 3 or full else "added"
        settle(c["handle"], status, reason, fit)
        if status == "added":
            accept(c["handle"])
        out[status] += 1
    return out


async def run():
    total = {"checked": 0, "added": 0, "review": 0, "rejected": 0}
    async with collect.http_client() as web:
        for project in ("market", "betting"):
            left, batch = config.VET_PER_RUN - total["checked"], []
            if left <= 0:
                break
            errors = 0
            for c in db.rows("SELECT * FROM candidates WHERE status='new' AND project=? ORDER BY tries,created LIMIT ?", (project, left)):
                total["checked"] += 1
                if await look(web, c):
                    batch.append(c["handle"])
                elif db.val("SELECT status FROM candidates WHERE handle=?", (c["handle"],)) == "rejected":
                    total["rejected"] += 1
                failed = db.val("SELECT tries FROM candidates WHERE handle=?", (c["handle"],)) > c["tries"]
                errors = errors + 1 if failed else 0
                if errors >= 5:            # it's Telegram or the network, not five bad channels in a row
                    db.run("UPDATE candidates SET status='new',tries=0 WHERE tries>0 AND checked IS NULL OR reason LIKE 'The page could not%'")
                    raise RuntimeError("Telegram refused 5 pages in a row. The check stopped and will continue later.")
                await asyncio.sleep(config.REQUEST_DELAY_MS / 1000)
            for i in range(0, len(batch), 8):
                part = [db.one("SELECT * FROM candidates WHERE handle=?", (h,)) for h in batch[i:i + 8]]
                if not config.ANTHROPIC_API_KEY:
                    for c in part:
                        settle(c["handle"], "review", "Alive and public. AI is off, so decide yourself")
                    total["review"] += len(part)
                    continue
                for k, v in (await rate(project, part)).items():     # an AI outage leaves the rest 'new' for the next run
                    total[k] += v
    return total
