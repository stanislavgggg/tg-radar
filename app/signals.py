"""Cross-source story signals. Counts independent sources, no extra AI on page load."""
import re
from collections import Counter, defaultdict

from . import analyze, clean, db, stats

DAY = 86400
PERIODS = {"24h": 1, "7d": 7, "30d": 30}
PLATFORMS = ("telegram", "rss", "youtube", "reddit", "x", "threads")

# Top-level groups the bubble map colours. Tags win over the AI category when they are specific.
SECTORS = {
    "market": (
        ("regulation", "Regulation"),
        ("payments", "Payments"),
        ("traffic_ads", "Traffic/Ads"),
        ("esports_betting", "Esports/Betting"),
        ("influencers", "Influencers/Arrests"),
        ("ai_tech", "AI/Tech"),
        ("creatives", "Creatives"),
        ("offers", "Offers"),
        ("telegram", "Telegram"),
        ("market_news", "Market news"),
        ("other", "Other"),
    ),
    "betting": (
        ("sports_events", "Sports events"),
        ("esports_betting", "Esports/Betting"),
        ("bookmaker_news", "Bookmaker news"),
        ("risk_scam", "Risks and scams"),
        ("formats", "Post formats"),
        ("bonuses", "Bonuses"),
        ("engagement", "Engagement"),
        ("other", "Other"),
    ),
}

TAG_SECTOR = {
    "licensing": "regulation", "ad-restrictions": "regulation", "affiliate-compliance": "regulation",
    "illegal-market": "regulation", "site-blocking": "regulation", "taxes": "regulation",
    "payments": "payments", "payout-delays": "payments", "virtual-cards": "payments",
    "meta-ads": "traffic_ads", "google-ads": "traffic_ads", "tiktok-ads": "traffic_ads",
    "telegram-ads": "traffic_ads", "push-native": "traffic_ads", "in-app-traffic": "traffic_ads",
    "organic-traffic": "traffic_ads", "account-bans": "traffic_ads", "agency-accounts": "traffic_ads",
    "traffic-quality": "traffic_ads", "fraud": "traffic_ads",
    "esports": "esports_betting", "sports-events": "esports_betting", "prediction-markets": "esports_betting",
    "champions-league": "esports_betting", "la-liga": "esports_betting", "premier-league": "esports_betting",
    "nba": "esports_betting", "tennis": "esports_betting", "ufc": "esports_betting", "world-cup": "esports_betting",
    "influencers": "influencers", "streamers": "influencers",
    "ai-tools": "ai_tech", "bots": "ai_tech", "mini-apps": "ai_tech", "tracking": "ai_tech",
    "creatives": "creatives", "ugc-creatives": "creatives", "landing-pages": "creatives",
    "quiz-funnels": "creatives", "pwa-apps": "creatives",
    "cpa-deals": "offers", "revshare": "offers", "offer-terms": "offers", "partner-disputes": "offers",
    "affiliate-programs": "offers", "bonuses": "bonuses",
    "telegram-channels": "telegram", "seo": "other", "email-sms": "other",
    "free-picks": "formats", "vip-group": "formats", "results-proof": "formats", "video-posts": "formats",
    "stats-graphics": "formats", "stickers-memes": "formats", "posting-time": "formats",
    "polls": "engagement", "giveaways": "engagement", "community-chat": "engagement",
    "odds-boost": "bonuses", "live-betting": "formats", "accumulators": "formats", "match-previews": "formats",
    "bookmaker-promo": "bookmaker_news", "cross-promo": "offers", "tipster-brand": "formats",
    "bankroll-advice": "formats", "scam-warning": "risk_scam",
}

CAT_SECTOR = {
    "regulation": "regulation", "payments": "payments", "traffic_source": "traffic_ads",
    "platform_policy": "traffic_ads", "creative_funnel": "creatives", "offer_affiliate": "offers",
    "telegram_growth": "telegram", "product_tool": "ai_tech", "seo_content": "other",
    "retention_crm": "other", "case_study": "other", "market_news": "market_news", "other": "other",
    "sports_event": "sports_events", "bookmaker_news": "bookmaker_news", "risk_scam": "risk_scam",
    "post_format": "formats", "tipster_method": "formats", "engagement": "engagement",
    "bonus_mechanic": "bonuses", "funnel_vip": "bonuses",
}

TITLE_HINTS = (
    (re.compile(r"arrest|задерж|блогер|influencer|streamer|стример", re.I), "influencers"),
    (re.compile(r"counter[- ]?strike|\bcs2\b|\bcs:?go\b|esport|киберспорт", re.I), "esports_betting"),
    (re.compile(r"regulat|лиценз|закон|запрет|spa\b|gambling commission", re.I), "regulation"),
    (re.compile(r"payout|платеж|платёж|virtual card|выплат", re.I), "payments"),
)


def sector_ids(project):
    return [s[0] for s in SECTORS.get(project, SECTORS["market"])]


def sector_of(project, category, tags, title=""):
    known = set(sector_ids(project))
    votes = Counter(s for tag in tags if (s := TAG_SECTOR.get(tag)) in known)
    if votes:
        top = votes.most_common()
        tied = [s for s, n in top if n == top[0][1]]
        cat = CAT_SECTOR.get(category or "other")
        return cat if cat in tied else tied[0]
    for rx, s in TITLE_HINTS:
        if s in known and rx.search(title or ""):
            return s
    s = CAT_SECTOR.get(category or "other", "other")
    return s if s in known else "other"


def _root(iid, dup):
    seen = set()
    while dup.get(iid) and iid not in seen:
        seen.add(iid)
        iid = dup[iid]
    return iid


class Union:
    def __init__(self, ids):
        self.p = {i: i for i in ids}

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def join(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def _geo_ok(a, b):
    return not (a and b) or bool(set(a) & set(b))


def related(a, b):
    """Same story: existing headline rule, or shared tags/GEO when headlines were reworded."""
    if not _geo_ok(a["geos"], b["geos"]):
        return False
    if clean.same_story(a["title"], b["title"], a["geos"], b["geos"]):
        return True
    tags = set(a["tags"]) & set(b["tags"])
    kw = clean.keywords(a["title"]) & clean.keywords(b["title"])
    if len(tags) >= 2:
        return True
    if tags and len(kw) >= 2:
        return True
    if a["geos"] and b["geos"] and set(a["geos"]) & set(b["geos"]) and len(kw) >= 3:
        return True
    return False


def _load(project, days):
    since = db.now() - days * DAY
    rows = db.rows(
        "SELECT i.id,i.source_id,i.ts,i.title,i.summary,i.details,i.category,i.evidence,i.usefulness,i.dup_of,"
        "s.title source,s.handle,s.tg_id,s.platform FROM insights i JOIN sources s ON s.id=i.source_id "
        "WHERE i.project=? AND i.ts>? AND " + stats.not_skipped(project) + " ORDER BY i.ts DESC",
        (project, since))
    if not rows:
        return []
    ids = ",".join(str(r["id"]) for r in rows)
    tags, geos = defaultdict(list), defaultdict(list)
    for t in db.rows(f"SELECT insight_id,kind,tag FROM insight_tags WHERE insight_id IN({ids})"):
        (tags if t["kind"] == "tag" else geos)[t["insight_id"]].append(t["tag"])
    refs = defaultdict(list)
    for m in db.rows(
            "SELECT x.insight_id,m.id,m.msg_id,m.is_comment,m.ts,m.text,m.url,p.msg_id parent,s.handle,s.tg_id,s.platform "
            f"FROM insight_sources x JOIN messages m ON m.id=x.message_id JOIN sources s ON s.id=m.source_id "
            f"LEFT JOIN messages p ON p.id=m.parent_id WHERE x.insight_id IN({ids}) ORDER BY m.ts"):
        refs[m["insight_id"]].append({
            "id": m["id"], "ts": m["ts"], "text": (m["text"] or "")[:280],
            "url": stats.msg_url(m["handle"], m["tg_id"], m["msg_id"], m["is_comment"], m["parent"],
                                 m.get("url") or "", m.get("platform") or "telegram")})
    out = []
    for r in rows:
        r["tags"] = tags[r["id"]]
        r["geos"] = geos[r["id"]]
        r["refs"] = refs[r["id"]]
        r["platform"] = r.get("platform") or "telegram"
        r["title"] = r["title"] or ""
        r["summary"] = r["summary"] or ""
        out.append(r)
    return out


def _clusters(items):
    if not items:
        return []
    by_id = {i["id"]: i for i in items}
    dup = {i["id"]: i["dup_of"] for i in items if i.get("dup_of")}
    u = Union(by_id)
    copies = defaultdict(list)
    for i in items:
        if i.get("dup_of") and i["dup_of"] in by_id:
            u.join(i["id"], i["dup_of"])
        copies[_root(i["id"], dup)].append(i["id"])
    for ids in copies.values():
        for a, b in zip(ids, ids[1:]):
            u.join(a, b)
    # Pairwise merge of reworded copies. Insight volume per period stays small enough for this.
    for n, a in enumerate(items):
        for b in items[n + 1:]:
            if u.find(a["id"]) != u.find(b["id"]) and related(a, b):
                u.join(a["id"], b["id"])
    buckets = defaultdict(list)
    for i in items:
        buckets[u.find(i["id"])].append(i)
    return list(buckets.values())


def _summary(members):
    seen, bits = set(), []
    for m in sorted(members, key=lambda x: (-(x["usefulness"] or 0), -x["ts"])):
        text = (m["summary"] or m["title"] or "").strip()
        key = text.lower()[:80]
        if not text or key in seen:
            continue
        seen.add(key)
        bits.append(text.rstrip(".") + ".")
        if len(bits) >= 3:
            break
    return " ".join(bits)


def _title(members):
    best = max(members, key=lambda x: ((x["usefulness"] or 0), len(x["title"]), x["ts"]))
    title = best["title"].strip() or (best["tags"][0] if best["tags"] else "Untitled")
    geos = [g for g, _ in Counter(g for m in members for g in m["geos"]).most_common(2)]
    if geos and not any(g.lower() in title.lower() for g in geos):
        title = f"{title} ({', '.join(geos)})"
    return title[:140]


def _item(m):
    url = next((r["url"] for r in m["refs"] if r.get("url")), "")
    return {
        "id": m["id"], "source_id": m["source_id"], "source": m["source"], "platform": m["platform"],
        "ts": m["ts"], "title": m["title"], "summary": m["summary"], "usefulness": m["usefulness"] or 0,
        "url": url, "category": m["category"], "tags": m["tags"], "geos": m["geos"],
    }


def _signal(project, members):
    sources = {}
    for m in members:
        prev = sources.get(m["source_id"])
        if not prev or (m["usefulness"] or 0) > (prev["usefulness"] or 0):
            sources[m["source_id"]] = m
    plat = Counter(s["platform"] for s in sources.values())
    items = [_item(m) for m in sorted(members, key=lambda x: (-(x["usefulness"] or 0), -x["ts"]))]
    sector = Counter(sector_of(project, m["category"], m["tags"], m["title"]) for m in members).most_common(1)[0][0]
    lead = max(members, key=lambda x: ((x["usefulness"] or 0), x["ts"]))
    return {
        "id": str(min(m["id"] for m in members)),
        "title": _title(members),
        "sector": sector,
        "unique_sources_count": len(sources),
        "platforms": {p: plat[p] for p in PLATFORMS if plat[p]},
        "cross_platform": len(plat) >= 2,
        "items_count": len(members),
        "summary": _summary(members),
        "usefulness": max((m["usefulness"] or 0) for m in members),
        "ts": max(m["ts"] for m in members),
        "tags": [t for t, _ in Counter(t for m in members for t in m["tags"]).most_common(6)],
        "geos": [g for g, _ in Counter(g for m in members for g in m["geos"]).most_common(4)],
        "lead_id": lead["id"],
        "sources": [{"source_id": s["source_id"], "source": s["source"], "platform": s["platform"]}
                    for s in sorted(sources.values(), key=lambda x: x["source"])],
        "items": items[:40],
    }


def aggregate(project, period="7d", sector=""):
    days = PERIODS.get(period)
    if not days:
        raise ValueError("period must be 24h, 7d or 30d")
    if sector and sector not in sector_ids(project):
        raise ValueError("Unknown sector")
    items = _load(project, days)
    all_signals = [_signal(project, c) for c in _clusters(items)]
    all_signals.sort(key=lambda s: (s["unique_sources_count"], s["cross_platform"], s["items_count"], s["usefulness"], s["ts"]), reverse=True)
    signals = [s for s in all_signals if not sector or s["sector"] == sector]
    by = defaultdict(lambda: {"unique_sources": set(), "signals": 0, "items": 0, "cross": 0})
    for s in all_signals:
        b = by[s["sector"]]
        b["signals"] += 1
        b["items"] += s["items_count"]
        b["cross"] += int(s["cross_platform"])
        for src in s["sources"]:
            b["unique_sources"].add(src["source_id"])
    labels = dict(SECTORS[project])
    sectors = []
    for sid, label in SECTORS[project]:
        b = by.get(sid)
        if not b:
            continue
        sectors.append({
            "id": sid, "label": label, "unique_sources_count": len(b["unique_sources"]),
            "signals_count": b["signals"], "items_count": b["items"], "cross_platform_count": b["cross"],
        })
    sectors.sort(key=lambda s: (s["unique_sources_count"], s["signals_count"]), reverse=True)
    return {
        "period": period, "days": days, "project": project, "sector": sector or None,
        "sectors": sectors, "signals": signals[:80],
        "empty": not signals,
        "categories": analyze.CATEGORIES[project],
    }
