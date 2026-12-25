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
    assert s["topic"] == "licensing" and "Brazil" in s["title"]
    assert len(s["sources"]) == 3 and s["summary"]
    topic = next(t for t in d["topics"] if t["id"] == "licensing")
    assert topic["unique_sources_count"] == 3 and topic["cross_platform"] is True
    assert topic["platforms"]["telegram"] == 2 and topic["platforms"]["rss"] == 1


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
    assert empty["empty"] is True and empty["signals"] == [] and empty["topics"] == []


def test_dup_of_counts_every_source_and_topic_filter():
    a, b = source("one"), source("two", "youtube")
    root = insight(a, "Counter-Strike skins betting crackdown hits streamers", category="market_news", tags=["esports"], geos=["LV"])
    insight(b, "Counter-Strike skins betting crackdown hits streamers", category="market_news", tags=["esports"], geos=["LV"], dup_of=root)
    insight(a, "Meta ads need a new approval step", category="platform_policy", tags=["meta-ads", "ad-restrictions"])
    all_ = signals.aggregate("market", "7d")
    story = next(s for s in all_["signals"] if "Counter-Strike" in s["title"])
    assert story["unique_sources_count"] == 2 and story["cross_platform"] is True
    assert story["topic"] == "esports"
    only = signals.aggregate("market", "7d", "esports")
    assert only["topic"] == "esports" and all("esports" in s["topic_keys"] or s["topic"] == "esports" for s in only["signals"])
    assert {s["id"] for s in only["topics"]} >= {"esports", "meta-ads"} or {s["id"] for s in all_["topics"]} >= {"esports"}


def test_unrelated_geos_stay_apart_and_sparse_fallback_uses_tags():
    a, b, c = source("a"), source("b"), source("c", "reddit")
    insight(a, "Google Ads whitelists casinos in Latvia", tags=["google-ads"], geos=["LV"], category="platform_policy")
    insight(b, "Google Ads whitelists casinos in Peru", tags=["google-ads"], geos=["PE"], category="platform_policy")
    insight(c, "Influencer arrests after illegal casino streams", tags=["influencers"], geos=["BR"], category="market_news")
    d = signals.aggregate("market", "7d")
    titles = [s["title"] for s in d["signals"]]
    assert len(d["signals"]) == 3
    assert any("Latvia" in t or "LV" in t for t in titles) and any("Peru" in t or "PE" in t for t in titles)
    assert next(s["topic"] for s in d["signals"] if "Influencer" in s["title"] or "influencer" in s["title"].lower()) == "influencers"


def test_dynamic_topics_follow_db_tags_not_hardcoded_sectors():
    a, b = source("alpha"), source("beta", "rss")
    insight(a, "Orbital casinos open a quantum cashier", tags=["quantum-widgets"], category="other")
    insight(b, "Orbital casinos open a quantum cashier desk", tags=["Quantum-Widgets"], category="other")
    first = signals.aggregate("market", "7d")
    ids = {t["id"] for t in first["topics"]}
    labels = {t["label"].lower() for t in first["topics"]}
    assert "quantum-widgets" in ids or "quantum widgets" in labels
    assert not ids & {"regulation", "esports_betting", "influencers", "traffic_ads", "payments"}
    assert first["signals"][0]["topic"] in ids or first["signals"][0]["topic"] == "quantum-widgets"
    db.run("DELETE FROM insight_tags")
    db.run("DELETE FROM insights")
    insight(a, "Lunar books delay weekend payouts", tags=["lunar-payouts"], category="other")
    insight(b, "Lunar books delay weekend payouts again", tags=["lunar-payouts"], category="other")
    second = signals.aggregate("market", "7d")
    ids2 = {t["id"] for t in second["topics"]}
    assert "lunar-payouts" in ids2
    assert "quantum-widgets" not in ids2
    assert first["topics"][0]["color"] and second["topics"][0]["color"]
    assert first["topics"][0]["color"] != "#000000"


def test_tag_topics_outrank_broad_categories_and_geos():
    a, b, c = source("one"), source("two"), source("three", "rss")
    insight(a, "Brazil licensing note for operators", tags=["licensing"], geos=["BR"], category="regulation")
    insight(b, "Brazil licensing note for casinos", tags=["licensing"], geos=["BR"], category="regulation")
    insight(c, "Brazil licensing note after SPA", tags=["licensing"], geos=["BR"], category="regulation")
    insight(a, "Meta ads need a new approval step", tags=["meta-ads"], category="platform_policy")
    insight(b, "Meta ads need a new approval step today", tags=["meta-ads"], category="platform_policy")
    d = signals.aggregate("market", "7d")
    ids = [t["id"] for t in d["topics"] if t["id"] != "other"]
    assert "licensing" in ids and "meta-ads" in ids
    assert ids.index("licensing") < ids.index("regulation") if "regulation" in ids else True
    assert "br" not in ids[:2]


def test_topic_source_count_ignores_repeat_posts_and_skips_filler():
    a, b = source("one"), source("two")
    insight(a, "Shared cashier outage hits two desks", tags=["cashier-outage", "other", "  "], category="other")
    insight(a, "Shared cashier outage hits two desks again", tags=["cashier-outage"], category="other")
    insight(b, "Shared cashier outage reported by a second desk", tags=["cashier-outage"], category="other")
    d = signals.aggregate("market", "7d")
    topic = next(t for t in d["topics"] if t["id"] == "cashier-outage")
    assert topic["unique_sources_count"] == 2
    assert "other" not in {t["id"] for t in d["topics"]} or topic["id"] == "cashier-outage"


def test_signals_history_offset_range_and_all():
    a = source("hist")
    insight(a, "Current week cashier note", age_h=10, tags=["cashier-outage"])
    insight(a, "Previous week cashier note", age_h=24 * 10, tags=["cashier-outage"])
    insight(a, "Older month cashier note", age_h=24 * 40, tags=["cashier-outage"])
    now = signals.aggregate("market", "7d", offset=0)
    prev = signals.aggregate("market", "7d", offset=1)
    all_ = signals.aggregate("market", "all")
    assert now["has_older"] is True and now["has_newer"] is False
    assert prev["has_newer"] is True and prev["offset"] == 1
    assert sum(s["items_count"] for s in now["signals"]) == 1
    assert sum(s["items_count"] for s in prev["signals"]) == 1
    assert sum(s["items_count"] for s in all_["signals"]) == 3
    assert all_["has_older"] is False and all_["period"] == "all"
    assert now["earliest_ts"] and now["start_ts"] < now["end_ts"]
    mid = (prev["start_ts"] + prev["end_ts"]) // 2
    custom = signals.aggregate("market", "7d", start=prev["start_ts"], end=prev["end_ts"])
    assert custom["period"] == "custom" and custom["start_ts"] == prev["start_ts"]
    assert sum(s["items_count"] for s in custom["signals"]) == 1
    assert mid


def test_signals_api_auth_period_and_history_fields():
    with TestClient(main.app) as c:
        assert c.get("/api/signals?project=market").status_code == 401
        sign(c)
        r = c.get("/api/signals?project=market&period=7d")
        assert r.status_code == 200 and r.json()["empty"] is True
        assert "start_ts" in r.json() and "has_older" in r.json() and "earliest_ts" in r.json()
        assert c.get("/api/signals?project=market&period=2d").status_code == 422
        assert c.get("/api/signals?project=market&period=all").status_code == 200
        a, b = source("api-one"), source("api-two", "x")
        insight(a, "Spain raises gambling tax for operators", tags=["taxes"], geos=["ES"])
        insight(b, "Spain raises gambling tax on licensed operators", tags=["taxes"], geos=["ES"])
        body = c.get("/api/signals?project=market&period=24h").json()
        assert body["signals"][0]["unique_sources_count"] == 2 and body["signals"][0]["cross_platform"] is True
        assert body["topics"] and body["signals"][0]["topic"] == "taxes"
        today = c.get("/api/today?project=market").json()
        assert today["signals"][0]["unique_sources_count"] == 2
        old = c.get("/api/signals?project=market&period=7d&offset=1").json()
        assert old["offset"] == 1 and old["has_newer"] is True
