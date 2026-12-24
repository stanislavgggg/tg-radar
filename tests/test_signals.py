from fastapi.testclient import TestClient
from app import db, main, signals
from conftest import src
from test_api import H, sign


def source(handle, platform="telegram", project="market"):
    i = src(handle, project)
    db.run("UPDATE sources SET platform=?, title=? WHERE id=?", (platform, handle, i))
    return i


def insight(sid, title, age_h=5, usefulness=3, category="regulation", tags=(), geos=(), summary=None, dup_of=None, project="market"):
    i = db.run("INSERT INTO insights(project,source_id,ts,title,summary,details,category,evidence,usefulness,dup_of,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (project, sid, db.now() - int(age_h * 3600), title, summary or f"{title} summary.", "d", category, "news", usefulness, dup_of, db.now()))
    for t in tags:
        db.run("INSERT INTO insight_tags VALUES(?,?,?)", (i, "tag", t))
    for g in geos:
        db.run("INSERT INTO insight_tags VALUES(?,?,?)", (i, "geo", g))
    return i


def test_unique_sources_dedupe_same_channel_and_detect_cross_platform():
    a, b, c = source("tg-one"), source("tg-two"), source("wire", "rss")
    insight(a, "Brazil tightens gambling regulation this week", tags=["licensing"], geos=["BR"])
    insight(a, "Brazil tightens gambling regulation again today", tags=["licensing"], geos=["BR"])  # same source, second post
    insight(b, "Brazil tightens gambling regulation for operators", tags=["licensing"], geos=["BR"])
    insight(c, "Brazil tightens gambling regulation after SPA note", tags=["licensing"], geos=["BR"])
    d = signals.aggregate("market", "24h")
    assert not d["empty"] and len(d["signals"]) == 1
    s = d["signals"][0]
    assert s["unique_sources_count"] == 3 and s["items_count"] == 4
    assert s["platforms"] == {"telegram": 2, "rss": 1} and s["cross_platform"] is True
    assert s["sector"] == "regulation" and "Brazil" in s["title"]
    assert len(s["sources"]) == 3 and s["summary"]


def test_period_filter_and_empty_state():
    a = source("chan")
    insight(a, "Fresh payout delay at a mid-size programme", age_h=3, category="payments", tags=["payout-delays"])
    insight(a, "Older payout delay from last week", age_h=80, category="payments", tags=["payout-delays"])
    insight(a, "Ancient payout delay from last month", age_h=24 * 20, category="payments", tags=["payout-delays"])
    day, week, month = (signals.aggregate("market", p) for p in ("24h", "7d", "30d"))
    assert [s["items_count"] for s in day["signals"]] == [1]
    assert sum(s["items_count"] for s in week["signals"]) == 2
    assert sum(s["items_count"] for s in month["signals"]) == 3
    empty = signals.aggregate("betting", "24h")
    assert empty["empty"] is True and empty["signals"] == [] and empty["sectors"] == []


def test_dup_of_counts_every_source_and_sector_filter():
    a, b = source("one"), source("two", "youtube")
    root = insight(a, "Counter-Strike skins betting crackdown hits streamers", category="market_news", tags=["esports"], geos=["LV"])
    insight(b, "Counter-Strike skins betting crackdown hits streamers", category="market_news", tags=["esports"], geos=["LV"], dup_of=root)
    insight(a, "Meta ads need a new approval step", category="platform_policy", tags=["meta-ads", "ad-restrictions"])
    all_ = signals.aggregate("market", "7d")
    story = next(s for s in all_["signals"] if "Counter-Strike" in s["title"])
    assert story["unique_sources_count"] == 2 and story["cross_platform"] is True
    assert story["sector"] == "esports_betting"
    only = signals.aggregate("market", "7d", "esports_betting")
    assert only["sector"] == "esports_betting" and all(s["sector"] == "esports_betting" for s in only["signals"])
    assert {s["id"] for s in only["sectors"]} >= {"esports_betting", "traffic_ads"}


def test_unrelated_geos_stay_apart_and_sparse_fallback_uses_tags():
    a, b, c = source("a"), source("b"), source("c", "reddit")
    insight(a, "Google Ads whitelists casinos in Latvia", tags=["google-ads"], geos=["LV"], category="platform_policy")
    insight(b, "Google Ads whitelists casinos in Peru", tags=["google-ads"], geos=["PE"], category="platform_policy")
    insight(c, "Influencer arrests after illegal casino streams", tags=["influencers"], geos=["BR"], category="market_news")
    d = signals.aggregate("market", "7d")
    titles = [s["title"] for s in d["signals"]]
    assert len(d["signals"]) == 3
    assert any("Latvia" in t or "LV" in t for t in titles) and any("Peru" in t or "PE" in t for t in titles)
    assert next(s["sector"] for s in d["signals"] if "Influencer" in s["title"] or "influencer" in s["title"].lower()) == "influencers"


def test_signals_api_auth_period_and_bad_sector():
    with TestClient(main.app) as c:
        assert c.get("/api/signals?project=market").status_code == 401
        sign(c)
        r = c.get("/api/signals?project=market&period=7d")
        assert r.status_code == 200 and r.json()["empty"] is True
        assert c.get("/api/signals?project=market&period=2d").status_code == 422
        assert c.get("/api/signals?project=market&sector=not-a-sector").status_code == 422
        a, b = source("api-one"), source("api-two", "x")
        insight(a, "Spain raises gambling tax for operators", tags=["taxes"], geos=["ES"])
        insight(b, "Spain raises gambling tax on licensed operators", tags=["taxes"], geos=["ES"])
        body = c.get("/api/signals?project=market&period=24h").json()
        assert body["signals"][0]["unique_sources_count"] == 2 and body["signals"][0]["cross_platform"] is True
        today = c.get("/api/today?project=market").json()
        assert today["signals"][0]["unique_sources_count"] == 2
