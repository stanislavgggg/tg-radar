import pytest
from fastapi.testclient import TestClient
from app import config, db, jobs, main, repost
from conftest import msg, src
H = {"X-Radar": "1"}


@pytest.fixture
def c(monkeypatch):
    async def quiet(ids=None): return ""
    monkeypatch.setattr(jobs, "do_collect", quiet)
    async def bot(m, **k): return {"title": "Ours", "message_id": 1}
    monkeypatch.setattr(repost, "bot", bot)
    with TestClient(main.app) as x: yield x


def sign(c, u="admin", p="admin-pass-1"):
    c.cookies.clear(); return c.post("/api/login", headers=H, json={"login": u, "password": p})


def test_everything_needs_sign_in(c):
    for r in main.app.routes:
        for m in getattr(r, "methods", None) or []:
            if m in ("HEAD", "OPTIONS") or r.path in ("/", "/health", "/api/login"): continue
            path = r.path.replace("{name}", "digest").replace("{handle}", "abcd")
            for p in ("{sid}", "{iid}", "{did}", "{aid}", "{rid}", "{uid}"): path = path.replace(p, "1")
            assert c.request(m, path, headers=H).status_code == 401, (m, path)
    assert c.get("/").status_code == 200 and "TG Radar" in c.get("/static/app.js").text


def test_roles_and_csrf(c):
    assert sign(c, p="wrong").status_code == 401 and sign(c).status_code == 200
    assert "httponly" in sign(c).headers["set-cookie"].lower()
    assert c.post("/api/sources", json={"handles": "abcd", "project": "market"}).status_code == 403
    for r in ("viewer", "editor"): assert c.post("/api/users", headers=H, json={"login": r, "role": r, "password": "0123456789"}).status_code == 200
    assert c.patch("/api/users/1", headers=H, json={"active": False}).status_code == 422
    s = src("bets", "betting"); route = {"source_id": s, "target": "@Ours", "lang": "Spanish", "mode": "auto"}
    sign(c, "viewer", "0123456789"); assert c.get("/api/today?project=market").status_code == 200
    assert c.post("/api/sources", headers=H, json={"handles": "abcd", "project": "market"}).status_code == 403 and c.get("/api/system").status_code == 403
    sign(c, "editor", "0123456789"); assert c.get("/api/users").status_code == 403 and c.post("/api/routes", headers=H, json=route).status_code == 403
    assert c.post("/api/routes", headers=H, json={**route, "mode": "approve"}).json() == {"title": "Ours"}
    assert c.patch("/api/routes/1", headers=H, json={"mode": "auto"}).status_code == 403
    sign(c); assert c.patch("/api/routes/1", headers=H, json={"mode": "auto"}).status_code == 200
    cookie = dict(c.cookies); assert c.post("/api/logout", headers=H).status_code == 200
    c.cookies.update(cookie); assert c.get("/api/me").status_code == 401


def test_blocking_ends_sessions(c):
    sign(c); c.post("/api/users", headers=H, json={"login": "bob", "role": "editor", "password": "0123456789"}); admin = dict(c.cookies)
    sign(c, "bob", "0123456789"); bob = dict(c.cookies); c.cookies.clear(); c.cookies.update(admin)
    assert c.patch("/api/users/2", headers=H, json={"active": False}).status_code == 200
    c.cookies.clear(); c.cookies.update(bob); assert c.get("/api/me").status_code == 401 and sign(c, "bob", "0123456789").status_code == 401


def test_pages_answer(c):
    sign(c); r = c.post("/api/sources", headers=H, json={"handles": "@abcd, t.me/abcd t.me/+x", "project": "market"}).json(); assert (r["added"], r["bad"]) == (1, ["t.me/+x"])
    s = src(); db.save_messages(s, [msg(i, views=100 + i, age_h=30) for i in range(1, 9)])
    for p in ("today?project=market", "signals?project=market&period=24h", "weekly?project=market", "insights?project=market&q=50%25_", "trends?project=market", "posts?project=market", "ads?project=betting", "sources?project=market", f"sources/{s}",
              "discover?project=market", "search?project=market&q=traffic", "candidates?project=market&status=new", "accounts", "external", "routes", "drafts", "prompts", "users", "system", "me"):
        assert c.get("/api/" + p).status_code == 200, p
    assert c.get("/api/sources/999").status_code == 404 and c.get("/api/insights?project=nope").status_code == 422
    assert c.put("/api/prompts/digest", headers=H, json={"text": "x" * 30}).status_code == 200 and c.put("/api/prompts/evil", headers=H, json={"text": "x" * 30}).status_code == 404
    assert c.post("/api/accounts/start", headers=H, json={"name": "ab", "phone": "+37060000000"}).status_code == 422
    assert "session" not in c.get("/api/accounts").text
    assert c.post("/api/password", headers=H, json={"old": "no", "new": "0123456789a"}).status_code == 422
