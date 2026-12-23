"""Rules added after watching the live service: footers, one story from several channels, tags, our markets."""
import asyncio, sqlite3
from app import analyze, clean, config, db, jobs, stats, vet
from conftest import msg, src
from test_ai_repost import claude
from test_api import H, c, sign  # noqa: F401
run = asyncio.run
BODY = "Meta changed the approval step for gambling pages, and buyers report a new review form number {} this week."
SIGN = "🟪 LuckyCards — virtual cards, promo CODE\nAll our channels | #news"


def idea(title, refs, **k): return {"title": title, "summary": "S", "details": "D", "evidence": "news", "usefulness": 3, "refs": refs, **k}


def ins(s, title, geo=None, ts=None, tag=None):
    i = db.run("INSERT INTO insights(project,source_id,ts,title,summary,details,usefulness) VALUES('market',?,?,?,'s','d',3)", (s, ts or db.now() - 60, title))
    for k, v in (("geo", geo), ("tag", tag)):
        if v: db.run("INSERT INTO insight_tags VALUES(?,?,?)", (i, k, v))
    return i


def test_footer_is_removed_only_from_the_end():
    texts = [BODY.format(i) + "\n" + SIGN for i in range(10)]
    f = clean.footer(texts); assert f == set(SIGN.split("\n"))
    assert clean.strip_footer(texts[0], f) == BODY.format(0)
    middle = "Start\n" + SIGN + "\nEnd"; assert clean.strip_footer(middle, f) == middle
    assert clean.footer(texts[:7]) == set() and clean.footer([BODY.format(i) for i in range(10)]) == set()


def test_ai_does_not_pay_for_footers_and_useful_post_stays(monkeypatch):
    s = src(); db.save_messages(s, [msg(i, BODY.format(i) + "\n" + SIGN) for i in range(1, 11)]); seen = []
    m = [r["id"] for r in db.rows("SELECT id FROM messages ORDER BY id")]
    claude(monkeypatch, {"insights": [idea("Meta adds a review form", [f"m{m[0]}"], tags=["meta-ads", "spain"])],
                         "ads": [{"advertiser": "LuckyCards", "refs": ["footer"]}, {"advertiser": "Seller", "refs": [f"m{m[0]}", f"m{m[1]}"]}]}, seen)
    run(analyze.analyze_new()); sent = seen[0]["messages"][0]["content"]
    assert sent.count("LuckyCards") == 1 and "repeated_under_every_post" in sent
    label = {r["id"]: r["label"] for r in db.rows("SELECT id,label FROM messages")}
    assert label[m[0]] == "signal" and label[m[1]] == "ads" and label[m[-1]] == "chatter"      # sponsor line alone does not make an ad
    assert {a["advertiser"] for a in stats.ads("market")} == {"LuckyCards", "Seller"}
    assert stats.insights("market")[0]["tags"] == ["meta-ads"]


def test_same_story_from_two_channels_is_one_insight(monkeypatch):
    a, b, d = src("one"), src("two"), src("three")
    x = ins(a, "Brazil sues Meta and TikTok over illegal betting ads", "BR")
    db.kv_set("tidy", 0)
    ins(b, "Brazil sues Meta and TikTok for illegal betting ads by influencers", "BR"); ins(d, "Spain sues Meta and TikTok over illegal betting ads", "ES")
    ins(d, "Brazil sues Meta and TikTok over illegal betting ads", "BR", db.now() - 9 * 86400)
    analyze.tidy_old(); got = {i["title"]: i for i in stats.insights("market", days=7)}
    assert len(got) == 2 and [z["source"] for z in got["Brazil sues Meta and TikTok over illegal betting ads"]["also"]] == ["two"]
    assert len(stats.insights("market", days=7, source_id=b)) == 1                    # the channel page still shows its own copy
    db.run("DELETE FROM insights WHERE id=?", (x,)); assert len(stats.insights("market", days=7)) == 2       # the copy takes over


def test_numbers_are_not_the_same_story():
    assert not clean.same_story("Payout delays at a mid-size programme", "Payout delays reported in Kenya by three buyers")
    assert not clean.same_story("Google Ads whitelists casinos in Latvia", "Google Ads whitelists casinos in Peru", ["LV"], ["PE"])


def test_trends_hide_one_offs():
    a, b = src("one"), src("two")
    ins(a, "A1", tag="lonely"); ins(a, "B1", tag="shared"); ins(b, "C1", tag="shared")
    assert [t["tag"] for t in stats.trends("market")] == ["shared"]


def test_posts_page_has_only_better_than_usual():
    s = src(); db.save_messages(s, [msg(i, views=100, age_h=40 + i) for i in range(1, 20)] + [msg(50, "Strong post that travelled far", 300, 40), msg(51, "", 900, 40)])
    assert [p["text"] for p in stats.top_posts("market")] == ["Strong post that travelled far"]


def test_search_merges_copies_and_marks_words():
    a, b = src("one"), src("two"); t = "Long intro. " * 60 + "Players report payout delays at one casino."
    db.save_messages(a, [msg(1, t)]); db.save_messages(b, [msg(1, t)]); db.save_messages(a, [msg(2, "payout " + "x " * 40 + "delays")])
    r = stats.search("market", "payout delay"); assert len(r) == 1 and "\x02payout\x03" in r[0]["hit"] and len(r[0]["copies"]) == 1


def test_markets_setting(c, monkeypatch):
    sign(c); h = H
    r = c.put("/api/markets", json={"markets": "lt, lv; es"}, headers=h); assert r.status_code == 200 and r.json()["markets"] == ["LT", "LV", "ES"]
    assert c.put("/api/markets", json={"markets": "??"}, headers=h).status_code == 422
    s = src(); db.save_messages(s, [msg(1)]); seen = []; claude(monkeypatch, {"insights": []}, seen); run(analyze.analyze_new())
    assert "Our markets: LT, LV, ES" in seen[0]["system"]


def test_new_channels_do_not_wait_for_analysis(monkeypatch):
    done = []
    async def slow(): done.append("start"); await asyncio.sleep(.2); done.append("end")
    async def v(): done.append("vet"); return {"checked": 1, "added": 0, "review": 0, "rejected": 0}
    monkeypatch.setattr(jobs, "do_analyze", slow); monkeypatch.setattr(vet, "waiting", lambda: 1); monkeypatch.setattr(vet, "run", v)
    async def both(): await asyncio.gather(jobs.think_cycle(), jobs.vet_cycle())
    run(both()); assert done.index("vet") < done.index("end")


def test_update_from_2_2_keeps_data_and_repairs_labels(tmp_path, monkeypatch):
    p = str(tmp_path / "v22.db"); o = sqlite3.connect(p); o.executescript("".join(db.MIGRATIONS[:3]) + "PRAGMA user_version=3;")
    o.executescript("""INSERT INTO sources(id,handle,title,project,kind,created) VALUES(1,'chan','Chan','market','channel',1);
        INSERT INTO messages(id,source_id,msg_id,ts,text,label,analyzed) VALUES(1,1,1,strftime('%s','now')-99,'useful with sponsor','ads',1),(2,1,2,strftime('%s','now')-99,'pure advert','ads',1);
        INSERT INTO insights(id,project,source_id,ts,title,summary,details,usefulness) VALUES(1,'market',1,strftime('%s','now')-99,'T','s','d',3);
        INSERT INTO insight_sources VALUES(1,1); INSERT INTO insight_tags VALUES(1,'tag','spain'),(1,'tag','seo');"""); o.close()
    monkeypatch.setattr(config, "DB_PATH", p); db.init(); analyze.tidy_old()
    assert [r["label"] for r in db.rows("SELECT label FROM messages ORDER BY id")] == ["signal", "ads"]
    assert stats.insights("market")[0]["tags"] == ["seo"] and len(stats.search("market", "sponsor")) == 1


def test_selection_uses_one_space_and_ignores_footers(monkeypatch):
    from app import collect
    vet.add(["goodone"], "market", "list"); seen = []
    async def fetch(web, h, after, pages):
        return {"title": "Good", "members": 5000, "items": [msg(i, BODY.format(i) + "\n" + SIGN) for i in range(1, 12)]}
    monkeypatch.setattr(collect, "fetch_web", fetch)
    claude(monkeypatch, {"channels": [{"handle": "goodone", "fit": 4, "reason": "Useful"}]}, seen)
    assert run(vet.run())["added"] == 1 and "LuckyCards" not in seen[0]["messages"][0]["content"] and "for the market space" in seen[0]["system"]


HIDE = ["🥇 Госдума отклонила оба законопроекта против скрытого продвижения нелегальных казино — штрафов до 7 млн не будет\n\nПомните, как в прошлом году мы рассказывали",
        "В Госдуме выступили за отмену запрета рекламы онлайн-гемблинга в России\n\nДепутаты комитета по экономической политике в российском парламенте решили",
        "В России хотят запретить иностранные QR-коды из-за оплаты нелегальных БК\n\nДепутат российского парламента Андрей Луговой предложил запретить механизм",
        "Букмекер попробовал вернуть с игрока выигрыши, но суд отказал ему\n\nЛюбопытный кейс завирусился в гемблинг-среде: один из российских буков подал в суд иск",
        "Russia's State Duma rejects the gambling advertising bill\n\nThe committee voted against it"]
KEEP = ["Лили гемблинг на Латвию через Telegram Ads\n\nКоманда из России рассказала о связке", "Как снизить цену депа в два раза\n\nТестировали квиз перед каналом",
        "Facebook меняет правила для гемблинга (Meta признана экстремистской организацией и запрещена в РФ)\n\nНовая форма проверки", "Бразилия подала в суд на Meta\n\nВ России такого пока нет",
        "Новый антидетект вышел\n\nРаботает быстро\n*компания признана экстремистской в России"]


def test_russian_home_news_is_hidden_everywhere_but_search(c, monkeypatch):
    assert [clean.russia_only(t) for t in HIDE] == [True] * 5 and [clean.russia_only(t) for t in KEEP] == [False] * 5
    s, b = src(), src("bets", "betting"); base = [msg(i, views=100, age_h=40 + i) for i in range(1, 20)]
    for x in (s, b): db.save_messages(x, base + [msg(50, HIDE[1], 900, 40), msg(51, KEEP[0], 300, 40)])
    assert [p["text"] for p in stats.top_posts("market")] == [KEEP[0]] and len(stats.top_posts("betting")) == 2
    ins(s, "Home news", "RU", tag="x1"); ins(s, "More home news", "RU", tag="x1"); both = ins(s, "Two countries", "RU"); db.run("INSERT INTO insight_tags VALUES(?,'geo','LV')", (both,)); ins(s, "No country")
    assert {i["title"] for i in stats.insights("market")} == {"Two countries", "No country"} and stats.today("market")["insights"] == 2
    assert stats.trends("market") == [] and len(stats.insights("market", geo="RU")) == 3 and stats.search("market", "Госдуме")
    sign(c); assert c.put("/api/markets", json={"markets": "LV", "skip": ""}, headers=H).json()["skip"] == []
    assert len(stats.insights("market")) == 4 and len(stats.top_posts("market")) == 2


def test_ai_marks_skipped_market(monkeypatch):
    s = src(); db.save_messages(s, [msg(i, views=100, age_h=40 + i) for i in range(1, 20)] + [msg(50, "Local bookmaker changes its board of directors", 900, 40)]); seen = []
    db.kv_set("skip_markets", ["KZ"]); m = db.val("SELECT id FROM messages WHERE msg_id=50")
    claude(monkeypatch, {"insights": [], "skip_refs": [f"m{m}"]}, seen); run(analyze.analyze_new())
    assert "Skip: KZ" in seen[0]["system"] and stats.top_posts("market") == []
