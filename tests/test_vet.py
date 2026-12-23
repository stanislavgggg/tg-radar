import asyncio
import httpx
from app import analyze, collect, config, db, jobs, vet
from conftest import page, src
from test_core import web
run = asyncio.run


def pages(monkeypatch, **special):
    def h(r):
        ch = r.url.path.split("/")[-1]
        if ch in special: return special[ch]
        return httpx.Response(200, text=page(ch, range(1, 9), "A long enough post about buying traffic for casino offers", ch))
    web(monkeypatch, h)


def test_filters_then_ai(monkeypatch):
    old = page("deadone", range(1, 9), "A long enough post about buying traffic for casino offers").replace("20", "19", 0)
    import re; old = re.sub(r'datetime="[^"]+"', 'datetime="2024-01-01T00:00:00+00:00"', old)
    pages(monkeypatch, deadone=httpx.Response(200, text=old), person=httpx.Response(200, text="<html>Contact</html>"), broken=httpx.Response(403))
    monkeypatch.setattr(collect.asyncio, "sleep", lambda *_: _none())
    async def ask(m, s, d, *a): return {"channels": [{"handle": "@GoodOne", "fit": 5, "reason": "r"}, {"handle": "meh1", "fit": 3}, {"handle": "jobs1", "fit": 1, "reason": "job board"}, {"handle": "odd1", "fit": "9"}]}
    monkeypatch.setattr(analyze, "ask", ask); src("known1")
    assert vet.add(["goodone", "@meh1", "t.me/jobs1", "odd1", "deadone", "person", "broken", "known1", "GOODONE", "t.me/+x"], "market", "list") == (7, 2, ["t.me/+x"])
    assert run(vet.run()) == {"checked": 7, "added": 1, "review": 2, "rejected": 3}
    st = {r["handle"]: r["status"] for r in db.rows("SELECT handle,status FROM candidates")}
    assert st == {"goodone": "added", "meh1": "review", "odd1": "review", "jobs1": "rejected", "deadone": "rejected", "person": "rejected", "broken": "new"}
    assert db.val("SELECT project FROM sources WHERE handle='goodone'") == "market"
    assert vet.add(["jobs1"], "market", "found")[0] == 0 and vet.add(["jobs1"], "market", "list")[0] == 1


async def _none(): return None


def test_outage_keeps_queue_and_no_key_goes_to_person(monkeypatch):
    pages(monkeypatch); vet.add(["one11", "two22"], "market", "list")
    async def down(*a): raise analyze.AIUnavailable("down")
    monkeypatch.setattr(analyze, "ask", down); run(jobs.job("check new channels", jobs.do_vet)); assert vet.waiting() == 2
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", ""); db.run("UPDATE candidates SET checked=NULL")
    assert run(vet.run())["review"] == 2 and vet.waiting() == 0


def test_cap(monkeypatch):
    pages(monkeypatch); monkeypatch.setattr(config, "MAX_SOURCES", 1); vet.add(["one11", "two22"], "market", "list")
    async def ask(m, s, d, *a): return {"channels": [{"handle": c["handle"], "fit": 5} for c in d["channels"]]}
    monkeypatch.setattr(analyze, "ask", ask); assert run(vet.run())["added"] == 1


def test_due():
    a, b, c = src("hot1", "betting"), src("slow"), src("bad1"); now = db.now()
    db.run("INSERT INTO routes(source_id,target,lang) VALUES(?,'@x','English')", (a,)); db.run("UPDATE sources SET last_try=?", (now - 600,))
    assert collect.due() == {a}; db.run("UPDATE sources SET last_try=?", (now - 7200,)); db.run("UPDATE sources SET fails=6 WHERE id=?", (c,))
    assert collect.due(False) == {b} and collect.due(True) == {a}


def test_hundreds_of_sources_in_parallel(monkeypatch):
    from conftest import msg
    for i in range(300): db.save_messages(src(f"ch{i:04}"), [msg(j) for j in range(1, 4)])
    live = peak = 0
    async def ask(m, s, d, *a):
        nonlocal live, peak; live += 1; peak = max(peak, live); await asyncio.sleep(0.001); live -= 1
        return {"insights": [{"title": "T", "summary": "S", "usefulness": 3, "refs": [d["messages"][0]["ref"]]}]}
    monkeypatch.setattr(analyze, "ask", ask); assert run(analyze.analyze_new()) == (900, 300) and peak == 4


def test_refusal_stops_without_rejecting(monkeypatch):
    web(monkeypatch, lambda r: httpx.Response(403)); vet.add([f"chan{i}" for i in range(9)], "market", "list")
    for _ in range(7): run(jobs.job("check new channels", jobs.do_vet))
    assert vet.waiting() == 9 and "refused 5 pages" in db.val("SELECT detail FROM jobs ORDER BY id DESC")


def test_upgrade_from_first_schema(tmp_path, monkeypatch):
    import sqlite3
    p = str(tmp_path / "old.db"); c = sqlite3.connect(p); c.executescript(db.MIGRATIONS[0] + "PRAGMA user_version=1;"); c.close()
    monkeypatch.setattr(config, "DB_PATH", p); db.init(); db.init()
    assert db.val("PRAGMA user_version") == len(db.MIGRATIONS) and vet.add(["abcd"], "market", "list")[0] == 1 and collect.due() == set()
