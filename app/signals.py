"""Cross-source story signals. Counts independent sources, no extra AI on page load."""
import hashlib
import re
from collections import Counter, defaultdict

from . import analyze, clean, db, stats

DAY = 86400
PERIODS = {"24h": 1, "7d": 7, "30d": 30, "all": None}
PLATFORMS = ("telegram", "rss", "youtube", "reddit", "x", "threads")
TOP_TOPICS = 12
KIND_ORDER = {"tag": 0, "term": 1, "category": 2, "geo": 3, "other": 4}
FILLER = frozenset({
    "", "other", "news", "data", "case", "experience", "opinion", "rumour", "rumor",
    "untitled", "n/a", "none", "misc", "general", "update", "updates", "topic", "topics",
})
PALETTE = (
    "#c45c26", "#1f7a4d", "#1b69a6", "#6b4c9a", "#b23a2e", "#0f7c8a",
    "#a15c07", "#3d6b2f", "#2a7ab0", "#8a3d62", "#3f6d8c", "#5c6b2f",
)
OTHER_COLOR = "#6a7b86"


def norm_label(raw):
    return " ".join(str(raw or "").replace("_", " ").replace("-", " ").split()).strip()


def topic_key(raw):
    key = norm_label(raw).lower()
    if key in FILLER or len(key) < 2:
        return ""
    return key


def topic_id(key):
    slug = re.sub(r"[^a-z0-9]+", "-", (key or "").lower()).strip("-")
    return slug or "other"


def display_label(key, kind="tag"):
    if kind == "geo" and len(key) == 2:
        return key.upper()
    return key


def color_for(tid):
    if not tid or tid == "other":
        return OTHER_COLOR
    digest = hashlib.md5(tid.encode()).digest()
    return PALETTE[digest[0] % len(PALETTE)]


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


def earliest_ts(project):
    return db.val("SELECT MIN(i.ts) FROM insights i WHERE i.project=? AND " + stats.not_skipped(project), (project,))


def resolve_window(project, period="7d", offset=0, start=None, end=None):
    now = db.now()
    first = earliest_ts(project)
    offset = int(offset or 0)
    if start is not None or end is not None:
        if start is None or end is None:
            raise ValueError("start and end must be given together")
        start_ts, end_ts = int(start), int(end)
        if start_ts >= end_ts:
            raise ValueError("start must be before end")
        period = "custom"
        offset = 0
        days = max(1, round((end_ts - start_ts) / DAY))
    elif period == "all":
        start_ts = (first - 1) if first else now
        end_ts = now
        offset = 0
        days = None
    else:
        days = PERIODS.get(period)
        if not days:
            raise ValueError("period must be 24h, 7d, 30d or all")
        if offset < 0:
            raise ValueError("offset must be 0 or more")
        span = days * DAY
        end_ts = now - offset * span
        start_ts = end_ts - span
    has_older = bool(first and db.val(
        "SELECT 1 FROM insights i WHERE i.project=? AND i.ts<=? AND " + stats.not_skipped(project) + " LIMIT 1",
        (project, start_ts)))
    has_newer = end_ts < now
    return {
        "period": period, "offset": offset, "days": days,
        "start_ts": start_ts, "end_ts": end_ts,
        "has_older": has_older, "has_newer": has_newer, "earliest_ts": first,
    }


def _load(project, start_ts, end_ts):
    rows = db.rows(
        "SELECT i.id,i.source_id,i.ts,i.title,i.summary,i.details,i.category,i.evidence,i.usefulness,i.dup_of,"
        "s.title source,s.handle,s.tg_id,s.platform FROM insights i JOIN sources s ON s.id=i.source_id "
        "WHERE i.project=? AND i.ts>? AND i.ts<=? AND " + stats.not_skipped(project) + " ORDER BY i.ts DESC",
        (project, start_ts, end_ts))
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


def _insight_labels(m):
    """Topic labels from stored metadata only: tags, category, GEO, then title terms."""
    out, seen = [], set()

    def add(raw, kind):
        key = topic_key(raw)
        if not key or key in seen:
            return
        seen.add(key)
        out.append({"key": key, "id": topic_id(key), "label": display_label(key, kind), "kind": kind})

    for tag in m.get("tags") or []:
        add(tag, "tag")
    add(m.get("category"), "category")
    for geo in m.get("geos") or []:
        add(geo, "geo")
    if not any(x["kind"] == "tag" for x in out):
        for word in sorted(clean.keywords(m.get("title") or ""), key=len, reverse=True)[:3]:
            add(word, "term")
    return out


def _signal(members):
    sources = {}
    for m in members:
        prev = sources.get(m["source_id"])
        if not prev or (m["usefulness"] or 0) > (prev["usefulness"] or 0):
            sources[m["source_id"]] = m
    plat = Counter(s["platform"] for s in sources.values())
    items = [_item(m) for m in sorted(members, key=lambda x: (-(x["usefulness"] or 0), -x["ts"]))]
    labels = []
    seen = set()
    votes = Counter()
    kinds = {}
    displays = {}
    for m in members:
        for lab in _insight_labels(m):
            votes[lab["key"]] += 1
            kinds.setdefault(lab["key"], lab["kind"])
            displays.setdefault(lab["key"], lab["label"])
            if lab["key"] not in seen:
                seen.add(lab["key"])
                labels.append(lab)
    ranked = sorted(votes, key=lambda k: (KIND_ORDER.get(kinds[k], 9), -votes[k], k))
    primary = ranked[0] if ranked else "other"
    lead = max(members, key=lambda x: ((x["usefulness"] or 0), x["ts"]))
    tid = topic_id(primary)
    return {
        "id": str(min(m["id"] for m in members)),
        "title": _title(members),
        "topic": tid,
        "topic_label": displays.get(primary, "Other") if primary != "other" else "Other",
        "topic_keys": [topic_id(k) for k in ranked],
        "topic_meta": [{"id": topic_id(k), "kind": kinds[k], "label": displays[k]} for k in ranked],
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
        "color": color_for(tid),
    }


def _near_duplicate(a, b):
    if a["id"] == b["id"]:
        return True
    ka, kb = a["key"], b["key"]
    if ka.replace(" ", "") == kb.replace(" ", ""):
        return True
    ta, tb = set(ka.split()), set(kb.split())
    if not (ta and tb):
        return False
    # Same wording with one extra token, e.g. "payout delay" vs "payout delays".
    if (ta <= tb or tb <= ta) and abs(len(ta) - len(tb)) <= 1 and min(len(x) for x in ta | tb) >= 4:
        return True
    return False


def _merge_topics(rows):
    rows = sorted(rows, key=lambda r: (r["unique_sources_count"], r["signals_count"], r["label"]), reverse=True)
    kept = []
    for row in rows:
        host = next((k for k in kept if _near_duplicate(k, row)), None)
        if not host:
            kept.append(row)
            continue
        host["signal_ids"] |= row["signal_ids"]
        host["unique_sources"] |= row["unique_sources"]
        host["unique_sources_count"] = len(host["unique_sources"])
        host["signals_count"] = len(host["signal_ids"])
        host["items_count"] += row["items_count"]
        for p, n in row["platforms"].items():
            host["platforms"][p] = host["platforms"].get(p, 0) + n
        host["cross_platform"] = "telegram" in host["platforms"] and any(p != "telegram" for p in host["platforms"])
        host["cross_platform_count"] += row["cross_platform_count"]
    return kept


def _topics_from_signals(all_signals):
    by = {}
    for s in all_signals:
        meta = s.get("topic_meta") or [{"id": "other", "kind": "other", "label": "Other"}]
        for item in meta:
            tid = item["id"]
            row = by.get(tid)
            if not row:
                row = by[tid] = {
                    "id": tid, "key": item["label"].lower(), "label": item["label"] if tid != "other" else "Other",
                    "kind": item["kind"],
                    "unique_sources": set(), "signal_ids": set(), "signals_count": 0, "items_count": 0,
                    "cross_platform_count": 0, "platforms": {}, "cross_platform": False,
                }
            if s["id"] in row["signal_ids"]:
                continue
            row["signal_ids"].add(s["id"])
            row["signals_count"] += 1
            row["items_count"] += s["items_count"]
            row["cross_platform_count"] += int(s["cross_platform"])
            for src in s["sources"]:
                row["unique_sources"].add(src["source_id"])
                p = src["platform"]
                row["platforms"][p] = row["platforms"].get(p, 0) + 1
            row["unique_sources_count"] = len(row["unique_sources"])
            row["cross_platform"] = "telegram" in row["platforms"] and any(p != "telegram" for p in row["platforms"])
    merged = _merge_topics(list(by.values()))
    merged.sort(key=lambda r: (KIND_ORDER.get(r.get("kind"), 9), -r["unique_sources_count"], -r["signals_count"], r["label"]))
    tags = [r for r in merged if r.get("kind") in ("tag", "term")]
    fallback = [r for r in merged if r.get("kind") not in ("tag", "term")]
    top = tags[:TOP_TOPICS]
    if len(top) < 8:
        top += fallback[: 8 - len(top)]
    rest = tags[len([r for r in top if r.get("kind") in ("tag", "term")]):]
    topics = []
    for row in top:
        topics.append({
            "id": row["id"], "label": row["label"], "color": color_for(row["id"]),
            "unique_sources_count": row["unique_sources_count"], "signals_count": row["signals_count"],
            "items_count": row["items_count"], "cross_platform_count": row["cross_platform_count"],
            "platforms": {p: row["platforms"][p] for p in PLATFORMS if row["platforms"].get(p)},
            "cross_platform": row["cross_platform"],
        })
    if rest:
        sources, plats, signals_n, items_n, cross_n = set(), Counter(), 0, 0, 0
        leftover_ids = set()
        for row in rest:
            leftover_ids |= row["signal_ids"]
            sources |= row["unique_sources"]
            signals_n += row["signals_count"]
            items_n += row["items_count"]
            cross_n += row["cross_platform_count"]
            plats.update(row["platforms"])
        topics.append({
            "id": "other", "label": "Other", "color": OTHER_COLOR,
            "unique_sources_count": len(sources), "signals_count": len(leftover_ids) or signals_n,
            "items_count": items_n, "cross_platform_count": cross_n,
            "platforms": {p: plats[p] for p in PLATFORMS if plats[p]},
            "cross_platform": "telegram" in plats and any(p != "telegram" for p in plats),
        })
        top_ids = {t["id"] for t in topics if t["id"] != "other"}
        for s in all_signals:
            if s["topic"] not in top_ids:
                s["topic"] = "other"
                s["topic_label"] = "Other"
                s["color"] = OTHER_COLOR
    else:
        top_ids = {t["id"] for t in topics}
        for s in all_signals:
            if s["topic"] not in top_ids and s["topic_keys"]:
                match = next((k for k in s["topic_keys"] if k in top_ids), None)
                if match:
                    lab = next(t for t in topics if t["id"] == match)
                    s["topic"], s["topic_label"], s["color"] = lab["id"], lab["label"], lab["color"]
    # Prefer the stored display label from the signal that owns the topic.
    labels = {s["topic"]: s["topic_label"] for s in all_signals if s["topic"] != "other"}
    for t in topics:
        if t["id"] in labels:
            t["label"] = labels[t["id"]]
        t["color"] = color_for(t["id"])
    return topics


def aggregate(project, period="7d", topic="", offset=0, start=None, end=None):
    window = resolve_window(project, period, offset, start, end)
    items = _load(project, window["start_ts"], window["end_ts"])
    all_signals = [_signal(c) for c in _clusters(items)]
    all_signals.sort(key=lambda s: (s["unique_sources_count"], s["cross_platform"], s["items_count"], s["usefulness"], s["ts"]), reverse=True)
    topics = _topics_from_signals(all_signals)
    topic = (topic or "").strip().lower()
    if topic:
        signals = [s for s in all_signals if s["topic"] == topic or topic in s["topic_keys"]]
    else:
        signals = all_signals
    return {
        "period": window["period"], "days": window["days"], "offset": window["offset"], "project": project,
        "topic": topic or None, "topics": topics, "signals": signals[:80],
        "empty": not signals,
        "start_ts": window["start_ts"], "end_ts": window["end_ts"],
        "has_older": window["has_older"], "has_newer": window["has_newer"],
        "earliest_ts": window["earliest_ts"],
        "categories": analyze.CATEGORIES[project],
    }
