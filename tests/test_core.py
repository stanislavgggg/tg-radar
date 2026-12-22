import asyncio, os, sqlite3, time
import httpx, pytest
from app import collect, config, db, jobs, parser, security, stats, telegram
from telethon import errors
from conftest import msg, page, src
run = asyncio.run
Real = httpx.AsyncClient


def web(monkeypatch, fn):
    monkeypatch.setattr(collect, "http_client", lambda: Real(transport=httpx.MockTransport(fn)))


def test_parser_details():
    h = '''<div class="tgme_channel_info"></div><div class="tgme_widget_message" data-post="abcd/7"><a class="tgme_widget_message_forwarded_from_name" href="https://t.me/Other_Chan/5">O</a>
    <a class="tgme_widget_message_reply"><div class="tgme_widget_message_text">QUOTED</div></a><div class="tgme_widget_message_text">a<br/>b <a href="https://t.me/fifthch/1">x</a> @sixthch @own_bot</div>
    <span class="tgme_reaction"><i class="emoji"><b>👍</b></i>12</span><span class="tgme_reaction"><i class="emoji"><b>🔥</b></i>1.1K</span><a class="tgme_widget_message_date"><time datetime="2026-12-20T10:00:00+00:00"></time></a></div>'''
    x = parser.parse_page(h, "abcd")["posts"][0]
    assert x["text"].startswith("a\nb") and x["reactions"] == 1112 and x["fwd_from"] == "other_chan" and x["mentions"] == ["sixthch", "fifthch"]
    for bad in ("t.me/+secret", "t.me/joinchat/abc", "a b", ""):
        with pytest.raises(ValueError): parser.clean_handle(bad)


def test_migration_runs_once_and_backup_opens():
    db.init(); s = src(); db.save_messages(s, [msg(1)])
    p = db.backup(); assert sqlite3.connect(p).execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    assert db.backup() == p


def test_search_follows_edits_and_is_injection_safe():
    s = src(); db.save_messages(s, [msg(1, "Новые правила Meta для казино"), msg(2, "nothing here at all")])
    assert len(stats.search("market", "казин meta")) == 1
    db.save_messages(s, [msg(1, "совсем другой текст")])
    assert not stats.search("market", "казино") and len(stats.search("market", "другой")) == 1
    for q in ('" OR 1', "NEAR(", "a* -b ^", "***"): stats.search("market", q)
    db.run("DELETE FROM sources"); assert not stats.search("market", "другой")


def test_cleanup_keeps_cited_messages():
    s = src(); db.save_messages(s, [msg(1, age_h=24 * 300), msg(2, age_h=24 * 300), msg(3)])
    i = db.run("INSERT INTO insights(project,source_id,ts) VALUES('market',?,1)", (s,))
    db.run("INSERT INTO insight_sources SELECT ?,id FROM messages WHERE msg_id=1", (i,)); db.cleanup()
    assert [r["msg_id"] for r in db.rows("SELECT msg_id FROM messages ORDER BY 1")] == [1, 3]


def test_pagination_and_incremental(monkeypatch):
    calls = []
    def h(r):
        b = int(r.url.params.get("before", 100)); calls.append(b); return httpx.Response(200, text=page("chan", range(max(1, b - 10), b)))
    web(monkeypatch, h); src(); monkeypatch.setattr(config, "BACKFILL_PAGES", 3)
    assert run(collect.collect_all())["new"] == 30; calls.clear()
    assert run(collect.collect_all()) == {"sources": 1, "new": 0, "failed": 0} and calls == [100]
    assert db.val("SELECT members FROM sources") == 32100


def test_no_preview_without_account_is_explained(monkeypatch):
    web(monkeypatch, lambda r: httpx.Response(200, text="<html>Contact</html>")); src()
    with pytest.raises(RuntimeError, match="None of the 1"): run(jobs.do_collect())
    assert "Connect a Telegram account" in db.val("SELECT last_error FROM sources")


class FakeTg:
    def __init__(self): self.closed = False
    async def disconnect(self): self.closed = True


def account(name="acc"):
    return db.run("INSERT INTO tg_accounts(name,who,session) VALUES(?,?,?)", (name, "w", security.encrypt("sess")))


def test_account_group_and_flood_rest(monkeypatch):
    a = account(); g = src(None, kind="group", tg_id=-1001234567890, account_id=a); fake = FakeTg()
    async def connect(acc): assert security.decrypt(acc["session"]) == "sess"; return fake
    async def read(c, s, known): return {"title": "G", "members": 5, "items": [msg(9)]}
    monkeypatch.setattr(telegram, "connect", connect); monkeypatch.setattr(telegram, "read", read)
    assert run(collect.collect_all())["new"] == 1 and fake.closed
    assert stats.msg_url(None, -1001234567890, 9) == "https://t.me/c/1234567890/9"
    async def flood(*x): raise errors.FloodWaitError(None, 600)
    monkeypatch.setattr(telegram, "read", flood)
    assert run(collect.collect_all())["failed"] == 1
    assert db.val("SELECT paused_until FROM tg_accounts") > db.now() + 500
    monkeypatch.setattr(telegram, "connect", None)          # a resting account must not be opened at all
    run(collect.collect_all()); assert "Connect a Telegram account" in db.val("SELECT last_error FROM sources")


def test_comments_link_to_post(monkeypatch):
    web(monkeypatch, lambda r: httpx.Response(200, text=page("chan", [5]))); account(); src()
    async def connect(acc): return FakeTg()
    async def comments(c, s):
        return db.save_messages(s["id"], [msg(5, "a comment about the post")], db.val("SELECT id FROM messages WHERE msg_id=5 AND is_comment=0"), 1)
    monkeypatch.setattr(telegram, "connect", connect); monkeypatch.setattr(telegram, "comments", comments)
    assert run(collect.collect_all())["new"] == 2           # same number, post and comment, both kept
    assert stats.search("market", "comment")[0]["url"] == "https://t.me/chan/5?comment=5"


def test_tg_login_flow(monkeypatch):
    class C(FakeTg):
        class session: save = staticmethod(lambda: "NEWSESS")
        async def connect(self): pass
        async def send_code_request(self, p): return type("S", (), {"phone_code_hash": "h"})
        async def sign_in(self, phone=None, code=None, phone_code_hash=None, password=None):
            if password is None:
                if code != "12345": raise errors.PhoneCodeInvalidError(None)
                raise errors.SessionPasswordNeededError(None)
        async def get_me(self): return type("M", (), {"first_name": "A", "last_name": None, "username": "u"})
    c = C(); monkeypatch.setattr(telegram, "client", lambda s="": c)
    async def go():
        with pytest.raises(telegram.TgError): await telegram.login_start("x1", "12345")
        t = await telegram.login_start("work", "+37060000000")
        with pytest.raises(telegram.TgError, match="Wrong code"): await telegram.login_finish(t, "1")
        assert await telegram.login_finish(t, "123 45") == "password"
        return await telegram.login_finish(t, password="pw")
    run(go()); s = db.val("SELECT session FROM tg_accounts"); assert "NEWSESS" not in s and security.decrypt(s) == "NEWSESS" and c.closed


def test_lockout():
    security.bootstrap()
    for _ in range(8): assert security.login("admin", "bad", "1.1.1.1") is None
    with pytest.raises(PermissionError): security.login("admin", "admin-pass-1", "1.1.1.1")
    security._fails.clear(); assert security.user_for(security.login("admin", "admin-pass-1", "1.1.1.1"))["role"] == "admin"


def test_score_uses_own_channel():
    a, b = src("big1"), src("tiny")
    db.save_messages(a, [msg(i, views=10000, age_h=48) for i in range(1, 7)] + [msg(9, views=11000, age_h=30)])
    db.save_messages(b, [msg(i, views=100, age_h=48) for i in range(1, 7)] + [msg(9, views=500, age_h=30)])
    c = src("newc"); db.save_messages(c, [msg(1, views=999999)])
    t = stats.top_posts("market"); assert (t[0]["source"], t[0]["score"]) == ("tiny", 5.0) and not any(x["source"] == "newc" for x in t)


def test_trends_weeks():
    s = src()
    for age, k in ((1, 3), (9, 1), (50, 2)):
        for _ in range(k):
            i = db.run("INSERT INTO insights(project,source_id,ts) VALUES('market',?,?)", (s, db.now() - age * 86400)); db.run("INSERT INTO insight_tags VALUES(?,'tag','x')", (i,))
    x = stats.trends("market")[0]; assert (x["week"], x["prev"], x["delta"], x["chats"], x["weeks"]) == (3, 1, 2, 1, [2, 0, 0, 0, 0, 0, 1, 3])


def test_alert_after_three_failures(monkeypatch):
    sent = []; monkeypatch.setattr(config, "ALERT_CHAT_ID", "1")
    async def bot(m, **k): sent.append(k["text"])
    monkeypatch.setattr(jobs.repost, "bot", bot)
    async def bad(): raise RuntimeError("boom")
    for _ in range(5): run(jobs.job("collect", bad))
    assert len(sent) == 1 and "boom" in sent[0]
