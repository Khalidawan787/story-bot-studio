"""Real data for the SEO Expert: YouTube Analytics, keyword demand, before/after.

analytics_summary(channel)   last 28 days per video: views, minutes watched,
                             average view duration and % watched; the search
                             terms viewers typed on YouTube; traffic sources;
                             impressions and click-through rate when the
                             Analytics API offers them for this channel
video_insights(channel, id)  one video: where viewers leave (retention curve),
                             its search terms, average % watched
keyword_demand(seeds)        what people really type: YouTube's own search
                             suggestions (autocomplete). Free; it shows which
                             phrases are searched, not how many times
record_change / measure      every SEO change applied from the dashboard is
                             kept with the video's views, and 7 days later its
                             views per day are compared with the 7 days before

Analytics needs the channel connected once (Analytics & Queue → Connect
Analytics) and the YouTube Analytics API enabled in its Google Cloud project.
Without it everything still works on the public numbers and says so.
"""
from __future__ import annotations

import json
import sqlite3
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from .config import settings


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    from .db import migrate_other_bot_tables

    migrate_other_bot_tables(conn)  # older bots' layouts first (once per process)
    conn.execute("""CREATE TABLE IF NOT EXISTS keyword_cache (
        query TEXT PRIMARY KEY, suggestions TEXT, fetched_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS seo_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, video_id TEXT, applied_at TEXT,
        fields TEXT, old_title TEXT, new_title TEXT, views_at_apply INTEGER,
        before_per_day REAL, before_source TEXT, after_per_day REAL, measured_at TEXT,
        result TEXT)""")
    return conn


# ------------------------------------------------------------------ YouTube Analytics

def connected(channel) -> bool:
    from .youtube_analytics import is_connected

    return is_connected(channel)


def _service(channel):
    from googleapiclient.discovery import build

    from .youtube_analytics import _credentials

    return build("youtubeAnalytics", "v2", credentials=_credentials(channel, interactive=False),
                 cache_discovery=False)


def _query(service, start: str, end: str, metrics: str, **kwargs) -> list[dict]:
    response = service.reports().query(ids="channel==MINE", startDate=start, endDate=end,
                                       metrics=metrics, **kwargs).execute()
    headers = [h["name"] for h in response.get("columnHeaders", [])]
    return [dict(zip(headers, row)) for row in response.get("rows", [])]


def _window(days: int) -> tuple[str, str]:
    end = date.today() - timedelta(days=1)
    return (end - timedelta(days=days - 1)).isoformat(), end.isoformat()


def analytics_summary(channel, days: int = 28) -> dict | None:
    """None when the channel has not given Analytics access."""
    if not connected(channel):
        return None
    service = _service(channel)
    start, end = _window(days)
    out: dict = {"days": days, "notes": []}
    out["videos"] = _query(service, start, end,
                           "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained",
                           dimensions="video", sort="-views", maxResults=30)
    try:
        out["search_terms"] = _query(service, start, end, "views", dimensions="insightTrafficSourceDetail",
                                     filters="insightTrafficSourceType==YT_SEARCH", sort="-views", maxResults=25)
    except Exception as exc:
        out["search_terms"] = []
        out["notes"].append(f"search terms unavailable: {str(exc)[:120]}")
    try:
        out["traffic"] = _query(service, start, end, "views", dimensions="insightTrafficSourceType", sort="-views")
    except Exception as exc:
        out["traffic"] = []
        out["notes"].append(f"traffic sources unavailable: {str(exc)[:120]}")
    # Impressions / CTR are a YouTube Studio number; the public Analytics API
    # may or may not return them. Asked for once and reported either way.
    try:
        rows = _query(service, start, end, "videoThumbnailImpressions,videoThumbnailImpressionsClickRate",
                      dimensions="video", sort="-videoThumbnailImpressions", maxResults=30)
        out["ctr"] = rows
    except Exception as exc:
        out["ctr"] = None
        out["notes"].append("impressions/CTR are not offered by the Analytics API for this channel "
                            f"({str(exc)[:100]})")
    return out


def video_insights(channel, video_id: str, days: int = 90) -> dict | None:
    if not connected(channel):
        return None
    service = _service(channel)
    start, end = _window(days)
    flt = f"video=={video_id}"
    out: dict = {"notes": []}
    try:
        totals = _query(service, start, end, "views,averageViewDuration,averageViewPercentage", filters=flt)
        out["totals"] = totals[0] if totals else {}
    except Exception as exc:
        out["totals"] = {}
        out["notes"].append(f"totals unavailable: {str(exc)[:120]}")
    try:
        curve = _query(service, start, end, "audienceWatchRatio,relativeRetentionPerformance",
                       dimensions="elapsedVideoTimeRatio", filters=flt)
        out["retention"] = curve
        drops = []
        for a, b in zip(curve, curve[1:]):
            fall = float(a["audienceWatchRatio"]) - float(b["audienceWatchRatio"])
            drops.append((fall, float(b["elapsedVideoTimeRatio"])))
        out["biggest_drops"] = [{"at_percent": round(at * 100), "lost": round(fall * 100, 1)}
                                for fall, at in sorted(drops, reverse=True)[:3] if fall > 0]
    except Exception as exc:
        out["retention"], out["biggest_drops"] = [], []
        out["notes"].append(f"retention unavailable: {str(exc)[:120]}")
    try:
        out["search_terms"] = _query(service, start, end, "views", dimensions="insightTrafficSourceDetail",
                                     filters=f"{flt};insightTrafficSourceType==YT_SEARCH", sort="-views",
                                     maxResults=15)
    except Exception as exc:
        out["search_terms"] = []
        out["notes"].append(f"search terms unavailable: {str(exc)[:120]}")
    return out


def daily_views(channel, video_id: str, start: date, end: date) -> list[int] | None:
    if not connected(channel):
        return None
    rows = _query(_service(channel), start.isoformat(), end.isoformat(), "views",
                  dimensions="day", filters=f"video=={video_id}", sort="day")
    return [int(r["views"]) for r in rows]


# ------------------------------------------------------------------ keyword demand

def autocomplete(query: str, language: str = "en") -> list[str]:
    """YouTube's search suggestions for a phrase (cached for a day)."""
    query = " ".join(str(query or "").lower().split())[:80]
    if not query:
        return []
    conn = _conn()
    try:
        row = conn.execute("SELECT suggestions, fetched_at FROM keyword_cache WHERE query = ?",
                           (f"{language}:{query}",)).fetchone()
        if row and datetime.now(timezone.utc) - datetime.fromisoformat(row["fetched_at"]) < timedelta(days=1):
            return json.loads(row["suggestions"])
    finally:
        conn.close()
    url = ("https://suggestqueries.google.com/complete/search?" +
           urllib.parse.urlencode({"client": "firefox", "ds": "yt", "hl": language, "q": query}))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}),
                                    timeout=15) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
        suggestions = [str(s) for s in (data[1] if len(data) > 1 else [])][:10]
    except Exception as exc:
        print(f"[keywords] suggestions for '{query}' unavailable: {exc}")
        return []
    conn = _conn()
    try:
        conn.execute("INSERT OR REPLACE INTO keyword_cache (query, suggestions, fetched_at) VALUES (?,?,?)",
                     (f"{language}:{query}", json.dumps(suggestions),
                      datetime.now(timezone.utc).isoformat(timespec="seconds")))
        conn.commit()
    finally:
        conn.close()
    return suggestions


def keyword_demand(seeds: list[str], language: str = "en", per_seed: int = 8) -> dict[str, list[str]]:
    """seed -> the phrases people actually type that start with it."""
    out: dict[str, list[str]] = {}
    for seed in [s for s in dict.fromkeys(" ".join(str(x).split()) for x in seeds) if s][:12]:
        found = autocomplete(seed, language)[:per_seed]
        if found:
            out[seed] = found
    return out


# ------------------------------------------------------------------ before / after

def record_change(channel, video_id: str, fields: list[str], old_title: str, new_title: str,
                  views_now: int, published: str) -> int:
    """Keep an applied SEO change with the video's views before it."""
    now = datetime.now(timezone.utc)
    before, source = None, "estimate"
    try:
        days = daily_views(channel, video_id, now.date() - timedelta(days=8), now.date() - timedelta(days=1))
        if days:
            before, source = sum(days) / len(days), "analytics"
    except Exception as exc:
        print(f"[seo] daily views unavailable: {exc}")
    if before is None and published:
        age = max(1.0, (now - datetime.fromisoformat(published.replace("Z", "+00:00"))).total_seconds() / 86400)
        before = views_now / age     # lifetime average per day: a rough stand-in
    conn = _conn()
    try:
        cur = conn.execute(
            """INSERT INTO seo_changes (channel, video_id, applied_at, fields, old_title, new_title,
                   views_at_apply, before_per_day, before_source) VALUES (?,?,?,?,?,?,?,?,?)""",
            (channel.id, video_id, now.isoformat(timespec="seconds"), ",".join(fields), old_title, new_title,
             views_now, before, source))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def measure(channel, current_views: dict[str, int]) -> int:
    """Fill in the 7-days-after numbers for changes that are a week old."""
    now = datetime.now(timezone.utc)
    conn = _conn()
    try:
        due = conn.execute("""SELECT * FROM seo_changes WHERE channel = ? AND measured_at IS NULL
                              AND applied_at <= ?""", (channel.id, (now - timedelta(days=7)).isoformat())).fetchall()
        done = 0
        for row in due:
            applied = datetime.fromisoformat(row["applied_at"])
            after = None
            try:
                days = daily_views(channel, row["video_id"], applied.date() + timedelta(days=1),
                                   applied.date() + timedelta(days=7))
                if days:
                    after = sum(days) / len(days)
            except Exception:
                pass
            if after is None and row["video_id"] in current_views:
                elapsed = max(1.0, (now - applied).total_seconds() / 86400)
                after = (current_views[row["video_id"]] - int(row["views_at_apply"] or 0)) / elapsed
            if after is None:
                continue
            before = float(row["before_per_day"] or 0)
            result = ("better" if after > before * 1.15 else "worse" if after < before * 0.85 else "same") \
                if before > 0 else ("better" if after > 0 else "same")
            conn.execute("UPDATE seo_changes SET after_per_day = ?, measured_at = ?, result = ? WHERE id = ?",
                         (round(after, 2), now.isoformat(timespec="seconds"), result, row["id"]))
            done += 1
        conn.commit()
        return done
    finally:
        conn.close()


def changes(channel_id: str, limit: int = 30) -> list[dict]:
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM seo_changes WHERE channel = ? ORDER BY id DESC LIMIT ?", (channel_id, limit))]
    finally:
        conn.close()
