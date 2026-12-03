"""How far each channel is from the YouTube Partner Program.

Two doors into the programme (YouTube's rules, 2026):
  - full (ad revenue): 1,000 subscribers AND (4,000 public watch hours of long
    videos in the last 12 months OR 10 million public Shorts views in the last
    90 days);
  - early (fan funding: memberships, Super Thanks): 500 subscribers, 3 public
    uploads in the last 90 days, AND (3,000 watch hours in 12 months OR
    3 million Shorts views in 90 days).
Subscribers come from the Data API (1 quota unit). Watch hours and Shorts views
need the channel's Analytics connection; without it only subscribers show.
One snapshot per channel is kept in the database (table monetization) and
refreshed at most every 6 hours.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

from .config import settings

FULL = {"subs": 1000, "hours": 4000, "shorts_views": 10_000_000}
EARLY = {"subs": 500, "hours": 3000, "shorts_views": 3_000_000, "uploads": 3}
MAX_AGE = timedelta(hours=6)


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.execute("""CREATE TABLE IF NOT EXISTS monetization (
        channel TEXT PRIMARY KEY, checked_at TEXT, data TEXT)""")
    return conn


def _saved(channel_id: str) -> dict | None:
    conn = _conn()
    try:
        row = conn.execute("SELECT checked_at, data FROM monetization WHERE channel = ?", (channel_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    data = json.loads(row[1])
    data["checked_at"] = row[0]
    return data


def _save(channel_id: str, data: dict) -> None:
    conn = _conn()
    try:
        conn.execute("INSERT OR REPLACE INTO monetization (channel, checked_at, data) VALUES (?, ?, ?)",
                     (channel_id, datetime.now(timezone.utc).isoformat(timespec="seconds"), json.dumps(data)))
        conn.commit()
    finally:
        conn.close()


def _pct(value: float, goal: float) -> int:
    return max(0, min(100, int(value * 100 / goal))) if goal else 0


def _measure(channel) -> dict:
    from .youtube_upload import _youtube

    youtube = _youtube(channel.client_secret_path, channel.token_path)
    stats = youtube.channels().list(part="statistics", mine=True).execute()["items"][0]["statistics"]
    data = {"subs": int(stats.get("subscriberCount", 0)), "total_views": int(stats.get("viewCount", 0)),
            "videos": int(stats.get("videoCount", 0)), "hours": None, "shorts_views": None,
            "analytics": False}
    # Public uploads in the last 90 days (the early door needs 3).
    since = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        data["uploads_90d"] = conn.execute(
            "SELECT COUNT(*) FROM videos WHERE channel = ? AND video_url IS NOT NULL AND "
            "COALESCE(publish_at, upload_date) >= ?", (channel.id, since)).fetchone()[0]
    finally:
        conn.close()
    try:
        from googleapiclient.discovery import build

        from .youtube_analytics import _credentials, is_connected

        if is_connected(channel):
            service = build("youtubeAnalytics", "v2", credentials=_credentials(channel), cache_discovery=False)
            today = date.today()

            def by_type(start: date) -> dict:
                rows = service.reports().query(
                    ids="channel==MINE", startDate=start.isoformat(), endDate=today.isoformat(),
                    metrics="views,estimatedMinutesWatched", dimensions="creatorContentType").execute()
                return {r[0]: (int(r[1]), int(r[2])) for r in rows.get("rows", [])}

            year = by_type(today - timedelta(days=365))
            quarter = by_type(today - timedelta(days=90))
            long_minutes = sum(m for kind, (_v, m) in year.items() if kind != "shorts")
            data["hours"] = round(long_minutes / 60, 1)
            data["shorts_views"] = quarter.get("shorts", (0, 0))[0]
            data["analytics"] = True
    except Exception as exc:
        data["analytics_error"] = str(exc)[:160]
    return data


def _progress(data: dict) -> dict:
    """Percentages and what is left, for both doors."""
    subs, hours, shorts = data.get("subs") or 0, data.get("hours"), data.get("shorts_views")
    out = {}
    for name, goal in (("full", FULL), ("early", EARLY)):
        route_hours = _pct(hours or 0, goal["hours"]) if hours is not None else None
        route_shorts = _pct(shorts or 0, goal["shorts_views"]) if shorts is not None else None
        best = max([p for p in (route_hours, route_shorts) if p is not None], default=None)
        out[name] = {
            "subs_pct": _pct(subs, goal["subs"]), "subs_left": max(0, goal["subs"] - subs),
            "hours_pct": route_hours, "hours_left": None if hours is None else max(0, round(goal["hours"] - hours, 1)),
            "shorts_pct": route_shorts,
            "shorts_left": None if shorts is None else max(0, goal["shorts_views"] - shorts),
            "route": None if best is None else ("watch hours" if best == route_hours else "Shorts views"),
            "eligible": subs >= goal["subs"] and (
                (hours or 0) >= goal["hours"] or (shorts or 0) >= goal["shorts_views"])
            and (name == "full" or (data.get("uploads_90d") or 0) >= EARLY["uploads"]),
        }
    return out


def status(channel, refresh: bool = False) -> dict:
    """This channel's numbers and progress; reads the saved snapshot unless it is
    older than 6 hours (or refresh=True)."""
    saved = _saved(channel.id)
    fresh = saved and datetime.now(timezone.utc) - datetime.fromisoformat(saved["checked_at"]) < MAX_AGE
    if refresh or not fresh:
        try:
            data = _measure(channel)
            _save(channel.id, data)
            saved = _saved(channel.id)
        except Exception as exc:
            if not saved:
                return {"error": str(exc)[:200], "channel": channel.id}
    return {**saved, "progress": _progress(saved), "channel": channel.id, "name": channel.name}


def refresh_all() -> list[str]:
    from .channels import load_channels

    messages = []
    for channel in load_channels():
        if getattr(channel, "builtin", False) or not channel.token_path.exists():
            continue
        s = status(channel, refresh=True)
        if s.get("error"):
            messages.append(f"[monetization] {channel.id}: {s['error']}")
            continue
        full = s["progress"]["full"]
        messages.append(
            f"[monetization] {channel.id}: {s['subs']} subs ({full['subs_pct']}%), "
            f"{'?' if s['hours'] is None else s['hours']} h ({full['hours_pct'] if full['hours_pct'] is not None else '?'}%), "
            f"{'?' if s['shorts_views'] is None else s['shorts_views']} Shorts views/90d "
            f"({full['shorts_pct'] if full['shorts_pct'] is not None else '?'}%)")
    return messages


def saved_all() -> list[dict]:
    """Every channel's last snapshot with progress (no API calls), for pages."""
    from .channels import load_channels

    out = []
    for channel in load_channels():
        saved = _saved(channel.id)
        if saved:
            out.append({**saved, "progress": _progress(saved), "channel": channel.id, "name": channel.name})
    return out
