"""Everything countable. No AI here, so every number can be checked by hand."""
import re
from collections import defaultdict
from datetime import datetime, timezone
from statistics import median
from zoneinfo import ZoneInfo

from . import config, db
from .clean import russia_only

DAY = 86400
MIN_BASE = 5      # fewer mature posts than this: no baseline, so no score


def msg_url(handle, tg_id, msg_id, is_comment=0, parent_msg=None, url="", platform="telegram"):
    if url:
        return url
    if platform and platform != "telegram":
        return ""
    if is_comment:
        return f"{msg_url(handle, tg_id, parent_msg)}?comment={msg_id}" if parent_msg and handle else ""
    if handle:
        return f"https://t.me/{handle}/{msg_id}"
    s = str(tg_id or "")
    return f"https://t.me/c/{s[4:]}/{msg_id}" if s.startswith("-100") else ""


def baselines():
    """Median views of each source's last 40 posts that are at least a day old."""
    by = defaultdict(list)
    for r in db.rows("SELECT source_id,views FROM (SELECT source_id,views,ROW_NUMBER() OVER(PARTITION BY source_id ORDER BY ts DESC) n FROM messages "
                     "WHERE is_comment=0 AND views>0 AND ts<?) WHERE n<=40", (db.now() - DAY,)):
        by[r["source_id"]].append(r["views"])
    return {k: median(v) for k, v in by.items() if len(v) >= MIN_BASE}


def skipped(project="market"):
    """Countries whose home-market news the team doesn't want to see. Search still finds everything."""
    return db.kv_get("skip_markets", ["RU"]) if project == "market" else []


def not_skipped(project):
    """SQL condition for insights `i`: hides those whose every country is on the skip list. Codes are validated when saved."""
    codes = ",".join(f"'{c}'" for c in skipped(project) if re.fullmatch("[A-Z]{2}", c)) or "''"
    g = "SELECT 1 FROM insight_tags z WHERE z.insight_id=i.id AND z.kind='geo'"
    return f"NOT (EXISTS({g}) AND NOT EXISTS({g} AND z.tag NOT IN({codes})))"


def top_posts(project, days=7, limit=50, with_ads=False, source_id=None, min_score=1.2):
    base, out = baselines(), []
    ru = "RU" in skipped(project)
    off = {r["message_id"] for r in db.rows(f"SELECT x.message_id FROM insight_sources x JOIN insights i ON i.id=x.insight_id WHERE i.project=? GROUP BY 1 "
                                            f"HAVING SUM({not_skipped(project)})=0", (project,))}
    for r in db.rows("SELECT m.id,m.source_id,m.msg_id,m.ts,m.text,m.media,m.views,m.reactions,m.replies,m.label,m.url,s.title source,s.handle,s.tg_id,s.platform "
                     "FROM messages m JOIN sources s ON s.id=m.source_id WHERE m.is_comment=0 AND s.kind='channel' AND s.active=1 AND s.project=? "
                     "AND m.ts>? AND (? IS NULL OR s.id=?)", (project, db.now() - days * DAY, source_id, source_id)):
        b = base.get(r["source_id"])
        if not b or (r["label"] in ("ads", "spam") and not with_ads):
            continue
        if r["id"] in off or r["label"] == "off" or ru and russia_only(r["text"]):
            continue
        if r["views"] / b < min_score or len(r["text"].strip()) < 15:
            continue
        r.update(score=round(r["views"] / b, 2), young=r["ts"] > db.now() - DAY,
                 url=msg_url(r["handle"], r["tg_id"], r["msg_id"], url=r.get("url") or "", platform=r.get("platform") or "telegram"))
        out.append(r)
    return sorted(out, key=lambda r: r["score"], reverse=True)[:limit]


def insights(project, days=7, category="", tag="", geo="", min_use=0, fav=False, source_id=None, q="", sort="date", limit=60, offset=0, count=False):
    w, a = ["i.project=?", "i.ts>?", "(i.dup_of IS NULL OR ? IS NOT NULL)"], [project, db.now() - days * DAY, source_id]
    for cond, sql, v in ((category, "i.category=?", category), (min_use, "i.usefulness>=?", min_use), (source_id, "i.source_id=?", source_id)):
        if cond:
            w.append(sql); a.append(v)
    for kind, v in (("tag", tag), ("geo", geo)):
        if v:
            w.append("EXISTS(SELECT 1 FROM insight_tags t WHERE t.insight_id=i.id AND t.kind=? AND t.tag=?)"); a += [kind, v]
    if fav:
        w.append("i.fav=1")
    elif geo not in skipped(project):
        w.append(not_skipped(project))
    for word in q.split()[:6]:
        like = "%" + re.sub(r"([\\%_])", r"\\\1", word) + "%"
        w.append("(i.title LIKE ? ESCAPE '\\' OR i.summary LIKE ? ESCAPE '\\' OR i.details LIKE ? ESCAPE '\\')"); a += [like] * 3
    where = " AND ".join(w)
    if count:
        return {r["category"]: r["n"] for r in db.rows(f"SELECT i.category,COUNT(*) n FROM insights i WHERE {where} GROUP BY 1 ORDER BY n DESC", a)}
    order = "i.usefulness DESC,i.ts DESC" if sort == "use" else "i.ts DESC"
    out = db.rows(f"SELECT i.*,s.title source,s.handle,s.tg_id,s.platform FROM insights i JOIN sources s ON s.id=i.source_id WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                  a + [limit, offset])
    if not out:
        return out
    ids = ",".join(str(i["id"]) for i in out)
    tags, src = defaultdict(lambda: defaultdict(list)), defaultdict(list)
    for t in db.rows(f"SELECT * FROM insight_tags WHERE insight_id IN({ids}) ORDER BY rowid"):
        tags[t["insight_id"]][t["kind"]].append(t["tag"])
    for m in db.rows("SELECT x.insight_id,m.id,m.msg_id,m.is_comment,m.text,m.views,m.url,p.msg_id parent,s.handle,s.tg_id,s.platform FROM insight_sources x JOIN messages m ON "
                     f"m.id=x.message_id JOIN sources s ON s.id=m.source_id LEFT JOIN messages p ON p.id=m.parent_id WHERE x.insight_id IN({ids}) ORDER BY m.ts"):
        src[m["insight_id"]].append({"id": m["id"], "url": msg_url(m["handle"], m["tg_id"], m["msg_id"], m["is_comment"], m["parent"], m.get("url") or "", m.get("platform") or "telegram"), "text": m["text"][:280]})
    also = defaultdict(list)
    for r in db.rows(f"SELECT i.id,i.dup_of,i.source_id,s.title source FROM insights i JOIN sources s ON s.id=i.source_id WHERE i.dup_of IN({ids}) GROUP BY i.dup_of,i.source_id"):
        also[r["dup_of"]].append({"source_id": r["source_id"], "source": r["source"]})
    for i in out:
        i["also"] = [x for x in also[i["id"]] if x["source_id"] != i["source_id"]]
        i.update(tags=tags[i["id"]]["tag"], geos=tags[i["id"]]["geo"], refs=src[i["id"]][:6])
    return out


def today(project, days=1):
    t = db.now() - days * DAY
    q = "SELECT COUNT(*) FROM insights i WHERE dup_of IS NULL AND project=? AND ts>? AND " + not_skipped(project)
    j = "FROM messages m JOIN sources s ON s.id=m.source_id WHERE s.project=? AND m.ts>?"
    return {"insights": db.val(q, (project, t)), "strong": db.val(q + " AND usefulness>=4", (project, t)),
            "messages": db.val("SELECT COUNT(*) " + j, (project, t)), "chats": db.val("SELECT COUNT(DISTINCT m.source_id) " + j, (project, t)),
            "sources": db.val("SELECT COUNT(*) FROM sources WHERE project=? AND active=1", (project,)),
            "ads": db.val("SELECT COUNT(DISTINCT adv_key) FROM ads WHERE project=? AND ts>?", (project, t))}


def trends(project, kind="tag", weeks=8, limit=60, mode="active"):
    now = db.now()
    if weeks in (0, None, "all"):
        first = db.val("SELECT MIN(ts) FROM insights WHERE project=?", (project,))
        weeks = 1 if not first else max(1, int((now - first) / (7 * DAY)) + 1)
    weeks = max(1, min(int(weeks), 104))
    by = defaultdict(lambda: {"w": [0] * weeks, "chats": set(), "week_chats": [set() for _ in range(weeks)], "all_chats": set()})
    for r in db.rows("SELECT t.tag,i.ts,i.source_id,i.dup_of FROM insight_tags t JOIN insights i ON i.id=t.insight_id WHERE t.kind=? AND i.project=? AND i.ts>? AND i.ts<=? AND " + not_skipped(project),
                     (kind, project, now - weeks * 7 * DAY, now)):
        k = (now - r["ts"]) // (7 * DAY)
        if k < weeks:
            idx = weeks - 1 - k
            by[r["tag"]]["w"][idx] += r["dup_of"] is None
            by[r["tag"]]["week_chats"][idx].add(r["source_id"])
            by[r["tag"]]["all_chats"].add(r["source_id"])
            if k == 0:
                by[r["tag"]]["chats"].add(r["source_id"])

    def visible(v):
        if mode == "history":
            return any(n >= 2 or len(cs) >= 2 for n, cs in zip(v["w"], v["week_chats"])) or len(v["all_chats"]) >= 2
        return len(v["chats"]) >= 2 or max(v["w"][-2:]) >= 2

    out = []
    for t, v in by.items():
        if not visible(v):
            continue
        peak_i = max(range(weeks), key=lambda i: (v["w"][i], len(v["week_chats"][i]), i))
        prev = v["w"][-2] if weeks > 1 else 0
        out.append({"tag": t, "week": v["w"][-1], "prev": prev, "delta": v["w"][-1] - prev, "chats": len(v["chats"]),
                    "weeks": v["w"], "peak": v["w"][peak_i], "peak_week": peak_i, "sources": len(v["all_chats"])})
    if mode == "history":
        return sorted(out, key=lambda x: (x["peak"], x["sources"], x["week"]), reverse=True)[:limit]
    return sorted(out, key=lambda x: (x["chats"], x["week"]), reverse=True)[:limit]


def history_weeks(project):
    first = db.val("SELECT MIN(ts) FROM insights WHERE project=?", (project,))
    return 0 if not first else (db.now() - first) / (7 * DAY)


def ads(project, days=7, kind=""):
    by = {}
    for r in db.rows("SELECT a.*,s.title source,s.handle,s.tg_id,s.platform,m.msg_id,m.is_comment,m.url,p.msg_id parent FROM ads a JOIN sources s ON s.id=a.source_id "
                     "JOIN messages m ON m.id=a.message_id LEFT JOIN messages p ON p.id=m.parent_id WHERE a.project=? AND a.ts>? AND (?='' OR a.kind=?) ORDER BY a.ts DESC",
                     (project, db.now() - days * DAY, kind, kind)):
        x = by.setdefault(r["adv_key"], {"advertiser": r["advertiser"], "times": 0, "kinds": [], "offers": [], "chats": [], "last": r["ts"], "links": []})
        x["times"] += 1
        for k, v, n in (("kinds", r["kind"], 3), ("offers", r["offer"], 3), ("chats", r["source"], 8),
                        ("links", msg_url(r["handle"], r["tg_id"], r["msg_id"], r["is_comment"], r["parent"], r.get("url") or "", r.get("platform") or "telegram"), 3)):
            if v and v not in x[k] and len(x[k]) < n:
                x[k].append(v)
    return sorted(by.values(), key=lambda x: (len(x["chats"]), x["times"], x["last"]), reverse=True)


def sources(project, days=30):
    now, base, t = db.now(), baselines(), db.now() - days * DAY
    agg = {r["source_id"]: r for r in db.rows(
        "SELECT source_id,SUM(is_comment=0) posts,SUM(is_comment) comments,MIN(ts) first,MAX(ts) last,SUM(label='signal') signal,SUM(label='ads') ads,"
        "SUM(label='spam') spam,SUM(analyzed IS NOT NULL) seen,AVG(CASE WHEN is_comment=0 AND views>0 AND ts<? THEN 100.0*reactions/views END) er "
        "FROM messages WHERE ts>? GROUP BY source_id", (now - DAY, t))}
    ins = {r["source_id"]: r for r in db.rows("SELECT source_id,COUNT(*) n,SUM(usefulness>=4) strong FROM insights WHERE ts>? GROUP BY source_id", (t,))}
    old = {r["source_id"]: r["members"] for r in db.rows("SELECT source_id,members FROM members_history WHERE day BETWEEN date('now','-10 day') AND date('now','-7 day') ORDER BY day DESC")}
    views = defaultdict(lambda: ([], []))
    for r in db.rows("SELECT source_id,views,ts FROM messages WHERE is_comment=0 AND views>0 AND ts>? AND ts<=?", (now - 15 * DAY, now - DAY)):
        views[r["source_id"]][0 if r["ts"] > now - 8 * DAY else 1].append(r["views"])
    out = []
    for s in db.rows("SELECT s.*,a.name account FROM sources s LEFT JOIN tg_accounts a ON a.id=s.account_id WHERE s.project=?", (project,)):
        a, i, (cur, prev) = agg.get(s["id"], {}), ins.get(s["id"], {}), views[s["id"]]
        span = max(1, min(days, (now - a["first"]) / DAY)) if a else days
        seen = a.get("seen") or 0
        s.update(posts=a.get("posts") or 0, comments=a.get("comments") or 0, last=a.get("last"),
                 per_day=round(((a.get("posts") or 0) + (a.get("comments") or 0)) / span, 1),
                 er=round(a["er"], 2) if a.get("er") is not None else None, median_views=base.get(s["id"]),
                 reach=round(100 * base[s["id"]] / s["members"], 1) if s["members"] and s["id"] in base else None,
                 views_trend=round(100 * (median(cur) / median(prev) - 1)) if len(cur) >= 3 and len(prev) >= 3 else None,
                 members_delta=s["members"] - old[s["id"]] if s["id"] in old and s["members"] else None,
                 insights=i.get("n") or 0, strong=i.get("strong") or 0,
                 mix={k: round(100 * (a.get(k) or 0) / seen) for k in ("signal", "ads", "spam")} if seen else None)
        out.append(s)
    return sorted(out, key=lambda s: (s["strong"], s["insights"], s["posts"]), reverse=True)


def source_detail(sid, days=30):
    s = db.one("SELECT project FROM sources WHERE id=?", (sid,))
    if not s:
        return None
    z, now = ZoneInfo(config.TZ), db.now()
    s = next(x for x in sources(s["project"], days) if x["id"] == sid)
    s["days"] = [{"day": datetime.fromtimestamp(now - k * DAY, z).strftime("%Y-%m-%d"), "posts": 0, "comments": 0} for k in range(days - 1, -1, -1)]
    idx, hours = {d["day"]: d for d in s["days"]}, [0] * 24
    for r in db.rows("SELECT ts,is_comment FROM messages WHERE source_id=? AND ts>?", (sid, now - days * DAY)):
        d = datetime.fromtimestamp(r["ts"], z)
        if (x := idx.get(d.strftime("%Y-%m-%d"))):
            x["comments" if r["is_comment"] else "posts"] += 1
        if not r["is_comment"]:
            hours[d.hour] += 1
    s["hours"] = hours
    s["members_line"] = db.rows("SELECT day,members FROM members_history WHERE source_id=? ORDER BY day DESC LIMIT 60", (sid,))[::-1]
    s["top"] = top_posts(s["project"], days, 8, True, sid, 0)
    s["best"] = insights(s["project"], days, source_id=sid, sort="use", limit=8)
    s["topics"] = db.rows("SELECT t.tag,COUNT(*) n FROM insight_tags t JOIN insights i ON i.id=t.insight_id WHERE t.kind='tag' AND i.source_id=? AND i.ts>? "
                          "GROUP BY t.tag ORDER BY n DESC LIMIT 15", (sid, now - days * DAY))
    return s


def discover(project, days=45, limit=40, known=()):
    """Channels ours forward or mention, which we don't read yet."""
    have = {r["handle"].lower() for r in db.rows("SELECT handle FROM sources WHERE handle IS NOT NULL")} | set(db.kv_get("ignored", [])) | {h.lower() for h in known}
    seen = defaultdict(lambda: {"by": set(), "forwards": 0, "mentions": 0})
    for r in db.rows("SELECT m.fwd_from,m.mentions,s.title FROM messages m JOIN sources s ON s.id=m.source_id WHERE s.project=? AND m.is_comment=0 AND m.ts>? "
                     "AND (m.fwd_from<>'' OR m.mentions<>'')", (project, db.now() - days * DAY)):
        for h, k in [(r["fwd_from"], "forwards")] + [(m, "mentions") for m in r["mentions"].split(",")]:
            if h and h not in have:
                seen[h]["by"].add(r["title"]); seen[h][k] += 1
    out = [{"handle": k, **v, "by": sorted(v["by"])} for k, v in seen.items()]
    return sorted(out, key=lambda o: (len(o["by"]), 3 * o["forwards"] + o["mentions"]), reverse=True)[:limit]


def search(project, q, days=60, source_id=None, limit=60, also=()):
    # Every word is quoted, so nothing the person types is read as query syntax. NEAR keeps the words of one query together.
    groups = [re.findall(r"\w+", x.lower())[:6] for x in (q, *also)]
    fts = " OR ".join(f'"{g[0]}"*' if len(g) == 1 else "NEAR(" + " ".join(f'"{w}"*' for w in g) + ", 12)" for g in groups if g)
    if not fts:
        return []
    out, seen = [], {}
    for r in db.rows("SELECT m.id,m.msg_id,m.is_comment,m.ts,m.text,m.views,m.url,p.msg_id parent,s.title source,s.handle,s.tg_id,s.platform,snippet(messages_fts,0,char(2),char(3),'…',45) hit "
                     "FROM messages_fts JOIN messages m ON m.id=messages_fts.rowid JOIN sources s ON s.id=m.source_id LEFT JOIN messages p ON p.id=m.parent_id "
                     "WHERE messages_fts MATCH ? AND s.project=? AND m.ts>? AND (? IS NULL OR s.id=?) ORDER BY m.ts DESC LIMIT ?",
                     (fts, project, db.now() - days * DAY, source_id, source_id, limit * 2)):
        key = " ".join(r["text"].split())[:200].lower()
        if key in seen:                       # one post copied to several channels
            if r["source"] not in seen[key]["copies"] and r["source"] != seen[key]["source"]:
                seen[key]["copies"].append(r["source"])
            continue
        r.update(url=msg_url(r["handle"], r["tg_id"], r["msg_id"], r["is_comment"], r["parent"], r.get("url") or "", r.get("platform") or "telegram"), copies=[])
        seen[key] = r
        out.append(r)
    return out[:limit]
