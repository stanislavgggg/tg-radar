"""Background work. Every run is logged with its result, and repeated failures are reported to Telegram."""
import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from . import analyze, collect, config, db, repost, vet

log = logging.getLogger("jobs")
running = {}
_tasks = set()


async def job(name, fn):
    if name in running:
        return None
    running[name] = db.now()
    jid = db.run("INSERT INTO jobs(name,started) VALUES(?,?)", (name, db.now()))
    try:
        r = await fn()
        db.run("UPDATE jobs SET finished=?, ok=1, detail=? WHERE id=?", (db.now(), str(r or "")[:400], jid))
        return r
    except Exception as e:
        log.exception("%s failed", name)
        db.run("UPDATE jobs SET finished=?, ok=0, detail=? WHERE id=?", (db.now(), (str(e) or type(e).__name__)[:400], jid))
        await alert(name, e)
        return None
    finally:
        running.pop(name, None)


async def alert(name, e):
    last = db.rows("SELECT ok FROM jobs WHERE name=? AND finished IS NOT NULL ORDER BY id DESC LIMIT 3", (name,))
    key = "alerted_" + name
    if not config.ALERT_CHAT_ID or len(last) < 3 or any(x["ok"] for x in last) or db.kv_get(key, 0) > db.now() - 12 * 3600:
        return
    try:
        await repost.bot("sendMessage", chat_id=config.ALERT_CHAT_ID, text=f"TG Radar: “{name}” failed 3 times in a row.\n{str(e)[:300]}")
        db.kv_set(key, db.now())
    except repost.PublishError as x:
        log.warning("alert not sent: %s", x)


async def do_collect(ids=None):
    r = await collect.collect_all(ids)
    if r["sources"] and r["failed"] == r["sources"] and (r["sources"] >= 3 or r["sources"] == db.val("SELECT COUNT(*) FROM sources WHERE active=1")):
        raise RuntimeError(f"None of the {r['sources']} sources could be read. See the errors in Sources.")
    return f"{r['new']} new messages from {r['sources']} sources" + (f", {r['failed']} failed" if r["failed"] else "")


async def do_analyze():
    n, f = await analyze.analyze_new()
    return f"{n} messages read, {f} insights"


async def do_drafts():
    m, a = await repost.make_drafts()
    return f"{m} drafts, {a} published automatically"


async def do_digest(project, kind="daily", send=True):
    b = await analyze.build_digest(project, kind)
    if not b:
        return "Not enough insights, skipped"
    if send and config.REPORT_CHAT_ID:
        await repost.bot("sendMessage", chat_id=config.REPORT_CHAT_ID, text=analyze.as_text(kind, project, b), link_preview_options={"is_disabled": True})
    return b["headline"]


async def do_nightly():
    n = await asyncio.to_thread(db.cleanup)
    await asyncio.to_thread(db.backup)
    return f"Backup made, {n} old messages removed"


async def do_vet():
    r = await vet.run()
    return f"{r['checked']} channels checked: {r['added']} added, {r['review']} to review, {r['rejected']} rejected"


async def collect_cycle(everything=False):
    """Repost sources first and drafts straight after them, because a betting post goes stale while the other channels are read."""
    hot = collect.due(True)
    if hot:
        await job("collect", lambda: do_collect(hot))
        if config.ANTHROPIC_API_KEY:
            await job("drafts", do_drafts)
    rest = {r["id"] for r in db.rows("SELECT id FROM sources WHERE active=1")} - hot if everything else collect.due(False)
    if rest:
        await job("collect", lambda: do_collect(rest))


async def do_translate():
    return f"{await analyze.translate_posts()} posts translated"


async def vet_cycle():
    if vet.waiting():
        await job("check new channels", do_vet)


async def think_cycle():
    if config.ANTHROPIC_API_KEY:
        await job("analyze", do_analyze)
        await job("translate", do_translate)
    z = datetime.now(ZoneInfo(config.TZ))
    day = z.strftime("%Y-%m-%d")
    if db.kv_get("nightly") != day and z.hour >= 3:
        db.kv_set("nightly", day)
        await job("backup", do_nightly)
        vet.from_discovery()
    if config.ANTHROPIC_API_KEY and z.hour >= config.DIGEST_HOUR:
        for p in ("market", "betting"):
            for kind, due in (("daily", True), ("weekly", z.weekday() == config.WEEKLY_WEEKDAY)):
                key = f"{kind}_{p}"
                if due and db.kv_get(key) != day:
                    db.kv_set(key, day)       # one automatic attempt a day; the button in the UI is the retry
                    await job(f"{kind} digest, {p}", lambda p=p, kind=kind: do_digest(p, kind))


async def cycle(everything=False):
    await collect_cycle(everything)
    await vet_cycle()
    await think_cycle()


async def loop(fn, minutes, delay=0):
    await asyncio.sleep(delay)
    while True:
        try:
            await fn()
        except Exception:
            log.exception("%s failed", fn.__name__)
        await asyncio.sleep(minutes * 60)


async def scheduler():
    """Independent loops: a long AI analysis must not delay collection, reposts or the queue of new channels."""
    await asyncio.gather(loop(collect_cycle, config.COLLECT_EVERY_MIN), loop(vet_cycle, 10, 45), loop(think_cycle, 10, 90))


def start(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
