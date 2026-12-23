import asyncio
from fastapi.testclient import TestClient
from app import analyze, config, db, jobs, main, stats
from conftest import msg, src
from test_api import H, sign
run = asyncio.run


def test_translated_once_and_dropped_on_edit(monkeypatch):
    s = src(); db.save_messages(s, [msg(1, "Льём гемблу"), msg(2, "Крео умерли"), msg(3, "")]); ids = [r["id"] for r in db.rows("SELECT id FROM messages")]; calls = []
    async def ask(m, sy, d, *a, **k):
        calls.append([x["id"] for x in d]); assert k["urgent"] and "into natural English" in sy
        return {"items": [{"id": x["id"], "text": "EN " + x["text"]} for x in d] + [{"id": 999, "text": "x"}]}
    monkeypatch.setattr(analyze, "ask", ask)
    assert run(analyze.translate(ids)) == {ids[0]: "EN Льём гемблу", ids[1]: "EN Крео умерли"}
    run(analyze.translate(ids)); assert len(calls) == 1
    db.save_messages(s, [msg(1, "Новый текст")]); run(analyze.translate(ids)); assert calls[1] == [ids[0]]
    db.kv_set("content_lang", "Lithuanian"); assert db.val("SELECT COUNT(*) FROM translations WHERE lang='Lithuanian'") == 0


def test_long_list_is_split(monkeypatch):
    s = src(); db.save_messages(s, [msg(i, "я" * 3000) for i in range(1, 8)]); sizes = []
    async def ask(m, sy, d, *a, **k): sizes.append(len(d)); return {"items": []}
    monkeypatch.setattr(analyze, "ask", ask); run(analyze.translate([r["id"] for r in db.rows("SELECT id FROM messages")])); assert sizes == [3, 3, 1]


def test_reader_can_search_and_translate(monkeypatch):
    calls = []
    async def ask(m, sy, d, *a, **k):
        calls.append(d); return {"queries": ["задержк выплат", '" OR ('], "items": []}
    monkeypatch.setattr(analyze, "ask", ask)
    with TestClient(main.app) as c:
        sign(c); c.post("/api/users", headers=H, json={"login": "eva", "role": "viewer", "password": "0123456789"}); sign(c, "eva", "0123456789")
        s = src("abcd"); db.save_messages(s, [msg(1, "Опять задержки выплат у партнёрки"), msg(2, "payout delay again")])
        assert len(c.get("/api/search?project=market&q=payout%20delay").json()["items"]) == 1
        for _ in range(2): assert len(c.get("/api/search?project=market&q=payout%20delay&ru=true").json()["items"]) == 2
        assert len(calls) == 1 and c.post("/api/translate", headers=H, json={"ids": [1]}).status_code == 200
        async def down(*a, **k): raise analyze.AIUnavailable("limit")
        monkeypatch.setattr(analyze, "ask", down); r = c.get("/api/search?project=market&q=payout&ru=true").json(); assert len(r["items"]) == 1 and r["note"] == "limit"


def test_posts_page_is_translated_in_advance_and_only_once(monkeypatch):
    calls = []
    async def ask(m, sy, d, *a, **k):
        await asyncio.sleep(.01); calls.append([x["id"] for x in d]); return {"items": [{"id": x["id"], "text": "Cheap deposits"} for x in d]}
    monkeypatch.setattr(analyze, "ask", ask)
    s = src(); db.save_messages(s, [msg(i, views=100, age_h=40 + i) for i in range(1, 20)] + [msg(50, "Дешёвые депы на Латвии", 900, 40), msg(51, "English post that did well", 900, 40)])
    async def two(): return await asyncio.gather(analyze.translate_posts(), analyze.translate_posts())
    run(two()); assert run(analyze.translate_posts()) == 0
    assert len(calls) == 1 and len(calls[0]) == 1                          # one Russian post, one payment
    with TestClient(main.app) as c:
        sign(c); got = {p["text"]: p["tr"] for p in c.get("/api/posts?project=market").json()}
    assert got == {"Дешёвые депы на Латвии": "Cheap deposits", "English post that did well": None}
    db.kv_set("content_lang", "Russian"); assert run(analyze.translate_posts()) == 0
