import asyncio, json, sqlite3
import httpx, pytest
from fastapi.testclient import TestClient
from app import collect, config, db, external, jobs, main, stats
from conftest import msg, src
from test_api import H, sign
from test_core import web
run = asyncio.run
Real = httpx.AsyncClient

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>iGaming Daily</title>
<item><title>Meta tightens gambling ads</title><link>https://news.example/meta-ads</link>
<guid>https://news.example/meta-ads</guid><pubDate>Wed, 23 Dec 2026 10:00:00 GMT</pubDate>
<description>&lt;p&gt;Buyers now need a new approval step for casino offers.&lt;/p&gt;</description></item>
<item><title>Second story about traffic</title><link>https://news.example/two</link>
<guid>guid-2</guid><pubDate>Wed, 23 Dec 2026 12:00:00 GMT</pubDate>
<description>A long enough article about buying traffic for casino offers.</description></item>
</channel></rss>"""

ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<title>Substack Notes</title>
<entry><id>tag:example,2026:1</id><title>Offer terms changed</title>
<link href="https://blog.example/offer"/>
<updated>2026-12-23T09:00:00Z</updated>
<summary>Affiliates report a new CPA hold in Spain this week.</summary></entry></feed>"""

YT = """<?xml version="1.0"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">
<title>Tips Channel</title>
<entry><id>yt:video:dQw4w9wg</id><yt:videoId>dQw4w9wgXXX</yt:videoId>
<title>New bonus mechanics explained</title>
<link rel="alternate" href="https://www.youtube.com/watch?v=dQw4w9wgXXX"/>
<published>2026-12-22T15:00:00+00:00</published>
<media:group><media:description>A walkthrough of the new VIP funnel and bonus rules.</media:description>
<media:community><media:statistics views="18400"/></media:community></media:group></entry></feed>"""

YT_PAGE = '<html><script>var ytInitialPlayerResponse = {"externalId":"UCabcdefghijklmnopqrstuv"};</script></html>'

REDDIT_JSON = {"data": {"children": [
    {"data": {"id": "abc123", "title": "Push traffic still converting in LATAM", "selftext": "Numbers from last week.",
              "permalink": "/r/affiliatemarketing/comments/abc123/push/", "created_utc": 1798012800, "score": 88,
              "ups": 88, "num_comments": 12, "subreddit_subscribers": 54000, "stickied": False}},
    {"data": {"id": "stick", "title": "Rules", "permalink": "/r/affiliatemarketing/comments/stick/rules/",
              "created_utc": 1798010000, "stickied": True}}]}}

REDDIT_RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>r/affiliatemarketing</title>
<item><title>SEO thread for casino reviews</title><link>https://www.reddit.com/r/affiliatemarketing/comments/zz9/seo/</link>
<guid>zz9</guid><pubDate>Wed, 23 Dec 2026 08:00:00 GMT</pubDate>
<description>Looking at organic traffic for review sites.</description></item></channel></rss>"""

THREADS_HTML = """<html><head><title>@zuck • Threads</title></head><body>
<script type="application/json">{"thread_items":[{"post":{"pk":"111","code":"AbCdEf","taken_at":1798012800,
"user":{"username":"zuck","full_name":"Mark"},"caption":{"text":"Public post about product rules and ads."},
"image_versions2":{"candidates":[{"url":"https://img.example/1.jpg"}]}}}]}</script></body></html>"""

X_SYN = """<html><script>{"id_str":"1999","full_text":"Platform policy update for gambling ads this week.","created_at":"Wed Dec 23 10:00:00 +0000 2026",
"user":{"screen_name":"igamingnews"},"favorite_count":4,"reply_count":1}</script></html>"""

X_GRAPH_USER = {"data": {"user": {"result": {"rest_id": "42"}}}}
X_GRAPH_TWEETS = {"data": {"user": {"result": {"timeline": {"timeline": {"instructions": [{"entries": [
    {"content": {"itemContent": {"tweet_results": {"result": {"rest_id": "2001",
        "legacy": {"full_text": "Cookie timeline post about media buying.", "created_at": "Wed Dec 23 11:00:00 +0000 2026",
                   "favorite_count": 9, "reply_count": 2}}}}}}]}]}}}}}}


def add_ext(handle, platform, project="market", feed_url=""):
    return db.run("INSERT INTO sources(handle,title,project,kind,platform,feed_url,created) VALUES(?,?,?,?,?,?,?)",
                  (handle, handle, project, "channel", platform, feed_url, db.now()))


def test_clean_inputs():
    assert external.clean_rss("https://news.example/feed.xml") == "https://news.example/feed.xml"
    assert external.clean_youtube("@mkbhd") == "@mkbhd"
    assert external.clean_youtube("https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv") == "UCabcdefghijklmnopqrstuv"
    assert external.clean_youtube("UCabcdefghijklmnopqrstuv") == "UCabcdefghijklmnopqrstuv"
    assert external.clean_reddit("r/Affiliatemarketing") == "affiliatemarketing"
    assert external.clean_reddit("https://www.reddit.com/r/sportsbook/new") == "sportsbook"
    assert external.clean_x("@NASA") == "nasa"
    assert external.clean_x("https://x.com/NASA") == "nasa"
    assert external.clean_threads("https://www.threads.net/@zuck") == "zuck"
    for plat, bad in (("rss", "not-a-url"), ("youtube", "??"), ("reddit", "r/"), ("x", "home"), ("threads", "")):
        with pytest.raises(ValueError):
            external.clean_input(plat, bad)
    with pytest.raises(external.FetchError):
        external.check_url("http://127.0.0.1/feed")


def test_parse_rss_atom_youtube_reddit_threads_x():
    rss = external.parse_feed(RSS)
    assert rss["title"] == "iGaming Daily" and len(rss["items"]) == 2
    assert rss["items"][0]["url"] == "https://news.example/meta-ads" and "approval step" in rss["items"][0]["text"]
    atom = external.parse_feed(ATOM)
    assert atom["items"][0]["url"] == "https://blog.example/offer" and "CPA hold" in atom["items"][0]["text"]
    yt = external.parse_feed(YT)
    assert yt["items"][0]["url"].endswith("dQw4w9wgXXX") and yt["items"][0]["views"] == 18400 and yt["items"][0]["media"] == "video"
    rd = external.parse_reddit_json(REDDIT_JSON, "affiliatemarketing")
    assert rd["members"] == 54000 and rd["items"][0]["url"].startswith("https://www.reddit.com/r/") and rd["items"][0]["replies"] == 12
    th = external.parse_threads_html(THREADS_HTML, "zuck")
    assert th[0]["url"] == "https://www.threads.com/@zuck/post/AbCdEf" and "product rules" in th[0]["text"]
    xs = external.parse_x_syndication(X_SYN, "igamingnews")
    assert xs[0]["url"] == "https://x.com/igamingnews/status/1999"
    xg = external.parse_x_graphql(X_GRAPH_TWEETS, "igamingnews")
    assert xg[0]["url"] == "https://x.com/igamingnews/status/2001"


def test_migration_from_telegram_only_db(tmp_path, monkeypatch):
    p = str(tmp_path / "old.db")
    o = sqlite3.connect(p)
    o.executescript("".join(db.MIGRATIONS[:4]) + "PRAGMA user_version=4;")
    o.executescript("""INSERT INTO sources(id,handle,title,project,kind,created) VALUES(1,'chan','Chan','market','channel',1);
        INSERT INTO messages(id,source_id,msg_id,ts,text) VALUES(1,1,7,strftime('%s','now')-99,'kept telegram post about traffic');""")
    o.close()
    monkeypatch.setattr(config, "DB_PATH", p)
    db.init()
    db.init()
    row = db.one("SELECT platform,handle,title FROM sources WHERE id=1")
    assert row == {"platform": "telegram", "handle": "chan", "title": "Chan"}
    assert db.val("SELECT text FROM messages WHERE id=1").startswith("kept telegram")
    assert stats.msg_url("chan", None, 7) == "https://t.me/chan/7"
    add_ext("https://news.example/feed.xml", "rss")
    add_ext("chan", "reddit")  # same handle, different platform
    assert db.val("SELECT COUNT(*) FROM sources") == 3


def test_collect_external_and_isolation(monkeypatch):
    def h(r):
        u = str(r.url)
        if "news.example/feed" in u:
            return httpx.Response(200, text=RSS)
        if "feeds/videos.xml" in u:
            return httpx.Response(200, text=YT)
        if "youtube.com/@" in u:
            return httpx.Response(200, text=YT_PAGE)
        if "reddit.com/r/affiliatemarketing/.json" in u:
            return httpx.Response(200, json=REDDIT_JSON)
        if "reddit.com/r/blocked" in u:
            return httpx.Response(403, text="no")
        if "threads.com/@" in u or "threads.net/@" in u:
            return httpx.Response(200, text=THREADS_HTML)
        if "syndication.twitter.com" in u:
            return httpx.Response(200, text=X_SYN)
        if "nitter.example" in u:
            return httpx.Response(200, text=RSS.replace("iGaming Daily", "@news"))
        return httpx.Response(404, text="missing")
    web(monkeypatch, h)
    rss, yt, rd, th, x, bad = (add_ext("https://news.example/feed.xml", "rss"), add_ext("@tips", "youtube"),
                               add_ext("affiliatemarketing", "reddit"), add_ext("zuck", "threads"),
                               add_ext("igamingnews", "x"), add_ext("blocked", "reddit"))
    r = run(collect.collect_all())
    assert r["sources"] == 6 and r["new"] >= 6 and r["failed"] == 1
    assert db.val("SELECT last_error FROM sources WHERE id=?", (bad,))
    assert "Reddit" in db.val("SELECT last_error FROM sources WHERE id=?", (bad,))
    assert db.val("SELECT url FROM messages WHERE source_id=?", (rss,)).startswith("https://news.example/")
    assert "youtube.com/watch" in db.val("SELECT url FROM messages WHERE source_id=?", (yt,))
    assert db.val("SELECT feed_url FROM sources WHERE id=?", (yt,)) == "UCabcdefghijklmnopqrstuv"
    found = stats.search("market", "approval")
    assert found and found[0]["url"].startswith("https://news.example/") and found[0]["platform"] == "rss"
    assert stats.search("market", "VIP")[0]["platform"] == "youtube"
    # a second pass does not duplicate
    assert run(collect.collect_all())["new"] == 0


def test_x_cookies_and_bridge(monkeypatch):
    calls = []
    def h(r):
        calls.append(str(r.url))
        u = str(r.url)
        if "UserByScreenName" in u:
            return httpx.Response(200, json=X_GRAPH_USER)
        if "UserTweets" in u:
            return httpx.Response(200, json=X_GRAPH_TWEETS)
        if "nitter.example" in u:
            return httpx.Response(200, text=RSS)
        return httpx.Response(403, text="no")
    web(monkeypatch, h)
    s = add_ext("igamingnews", "x")
    external.save_settings(x_auth_token="tok", x_ct0="csrf")
    assert run(collect.collect_all())["new"] == 1
    assert "Cookie timeline" in db.val("SELECT text FROM messages WHERE source_id=?", (s,))
    assert "auth_token" not in json.dumps(external.public_settings())
    db.run("DELETE FROM messages"); db.run("UPDATE sources SET last_ok=NULL, fails=0")
    external.save_settings(clear_x=True, x_rss_bridge="https://nitter.example")
    assert run(collect.collect_all())["new"] == 2
    assert any("nitter.example" in c for c in calls)


def test_reddit_falls_back_to_rss(monkeypatch):
    def h(r):
        u = str(r.url)
        if u.endswith(".json") or ".json?" in u:
            return httpx.Response(403, text="no")
        if ".rss" in u:
            return httpx.Response(200, text=REDDIT_RSS)
        return httpx.Response(404)
    web(monkeypatch, h)
    add_ext("affiliatemarketing", "reddit")
    assert run(collect.collect_all())["new"] == 1
    assert "organic traffic" in db.val("SELECT text FROM messages")


def test_threads_bridge_when_page_blocked(monkeypatch):
    def h(r):
        u = str(r.url)
        if "threads." in u:
            return httpx.Response(403, text="no")
        if "rsshub.example/threads/zuck" in u:
            return httpx.Response(200, text=ATOM)
        return httpx.Response(404)
    web(monkeypatch, h)
    external.save_settings(threads_rss_bridge="https://rsshub.example/threads")
    add_ext("zuck", "threads")
    assert run(collect.collect_all())["new"] == 1
    assert stats.search("market", "CPA")[0]["url"] == "https://blog.example/offer"


def test_api_add_external_and_settings(monkeypatch):
    async def quiet(ids=None): return ""
    monkeypatch.setattr(jobs, "do_collect", quiet)
    with TestClient(main.app) as c:
        sign(c)
        r = c.post("/api/sources", headers=H, json={"handles": "https://news.example/feed.xml", "project": "market", "platform": "rss"}).json()
        assert r["added"] == 1
        r = c.post("/api/sources", headers=H, json={"handles": "@NASA not-a-handle!!!", "project": "market", "platform": "x"}).json()
        assert r["added"] == 1 and r["bad"]
        r = c.post("/api/sources", headers=H, json={"handles": "https://www.reddit.com/r/sportsbook/", "project": "betting", "platform": "reddit"}).json()
        assert r["added"] == 1
        assert {s["platform"] for s in c.get("/api/sources?project=market").json()} >= {"rss", "x"}
        assert c.put("/api/external", headers=H, json={"x_auth_token": "secret-token", "x_ct0": "secret-ct0", "x_rss_bridge": "https://nitter.example"}).status_code == 200
        body = c.get("/api/external").json()
        assert body["x_cookies"] is True and body["x_rss_bridge"] == "https://nitter.example"
        assert "secret-token" not in json.dumps(body) and "secret-ct0" not in json.dumps(body)
        c.post("/api/users", headers=H, json={"login": "ed", "role": "editor", "password": "0123456789"})
        sign(c, "ed", "0123456789")
        assert c.put("/api/external", headers=H, json={"x_rss_bridge": "https://other.example"}).status_code == 403
        assert c.get("/api/external").status_code == 200
        assert "TG Radar" in c.get("/").text and "External sources" in c.get("/static/app.js").text
        assert "plat.youtube" in c.get("/static/style.css").text


def test_existing_telegram_collect_still_works(monkeypatch):
    from conftest import page
    web(monkeypatch, lambda r: httpx.Response(200, text=page("chan", [1, 2, 3])))
    src()
    add_ext("https://news.example/feed.xml", "rss")
    def h(r):
        if "t.me" in str(r.url):
            return httpx.Response(200, text=page("chan", [1, 2, 3]))
        return httpx.Response(200, text=RSS)
    web(monkeypatch, h)
    r = run(collect.collect_all())
    assert r["failed"] == 0 and r["new"] == 5
    assert stats.search("market", "approval")[0]["url"].startswith("https://")
    assert any(x["url"].startswith("https://t.me/chan/") for x in stats.search("market", "Meta"))
