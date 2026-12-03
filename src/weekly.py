"""The weekly strategy report: one Telegram message per channel every Monday.

For each channel: this week's videos with their views (Data API, 1 unit per
50 videos) against last week, the best and worst three, what retention,
winners, A/B tests and monetization say, and the AI's three changes to try next
week. Numbers are measured; the AI only writes the advice, and it is told to
say so when there is too little data. Stored in table weekly_reports so the
dashboard can show the last one.
"""
from __future__ import annotations

import json
import sqlite3
import statistics
from datetime import date, datetime, timedelta, timezone

from .config import settings

SEND_WEEKDAY = 0      # Monday


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS weekly_reports (
        week TEXT, channel TEXT, created_at TEXT, data TEXT, text TEXT, sent INTEGER, PRIMARY KEY (week, channel))""")
    return conn


def _rows(sql: str, args=()) -> list[sqlite3.Row]:
    conn = _conn()
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _video_id(url: str) -> str:
    return url.split("v=", 1)[1].split("&", 1)[0] if url and "v=" in url else ""


def _videos(channel_id: str, start: datetime, end: datetime) -> list[dict]:
    rows = _rows("SELECT title, video_url, content_type, COALESCE(publish_at, upload_date) AS out_at FROM videos "
                 "WHERE channel = ? AND video_url IS NOT NULL AND COALESCE(publish_at, upload_date) >= ? "
                 "AND COALESCE(publish_at, upload_date) < ?", (channel_id, start.isoformat(), end.isoformat()))
    return [{"id": _video_id(r["video_url"]), "title": str(r["title"]).split(" | ")[0],
             "kind": r["content_type"] or "short"} for r in rows if _video_id(r["video_url"])]


def _release_times(channel, youtube) -> list[dict]:
    """F047: median views of the last 28 days' Shorts (2+ days old) by release time
    (US Eastern), to show which times work. Only times with 5+ Shorts count."""
    from zoneinfo import ZoneInfo

    now = datetime.now(timezone.utc)
    rows = _rows("SELECT video_url, COALESCE(publish_at, upload_date) AS out_at FROM videos WHERE channel = ? "
                 "AND COALESCE(content_type, 'short') = 'short' AND video_url IS NOT NULL "
                 "AND COALESCE(publish_at, upload_date) >= ? AND COALESCE(publish_at, upload_date) < ?",
                 (channel.id, (now - timedelta(days=28)).isoformat(), (now - timedelta(days=2)).isoformat()))
    by_id = {}
    for r in rows:
        try:
            t = datetime.fromisoformat(str(r["out_at"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        if _video_id(r["video_url"]):
            by_id[_video_id(r["video_url"])] = t.astimezone(ZoneInfo("America/New_York")).strftime("%H:00")
    views = {}
    ids = list(by_id)
    for i in range(0, len(ids), 50):
        for item in youtube.videos().list(part="statistics", id=",".join(ids[i:i + 50])).execute().get("items", []):
            views[item["id"]] = int(item.get("statistics", {}).get("viewCount", 0))
    slots: dict[str, list[int]] = {}
    for vid, hour in by_id.items():
        slots.setdefault(hour, []).append(views.get(vid, 0))
    out = [{"time": h, "shorts": len(v), "median": int(statistics.median(v))} for h, v in slots.items() if len(v) >= 5]
    return sorted(out, key=lambda x: x["median"], reverse=True)


def _measure(channel) -> dict:
    from .youtube_upload import _youtube

    now = datetime.now(timezone.utc)
    this_week = _videos(channel.id, now - timedelta(days=7), now)
    last_week = _videos(channel.id, now - timedelta(days=14), now - timedelta(days=7))
    ids = [v["id"] for v in this_week + last_week]
    views: dict[str, int] = {}
    if ids:
        youtube = _youtube(channel.client_secret_path, channel.token_path)
        for i in range(0, len(ids), 50):
            for item in youtube.videos().list(part="statistics", id=",".join(ids[i:i + 50])).execute().get("items", []):
                views[item["id"]] = int(item.get("statistics", {}).get("viewCount", 0))
    for v in this_week + last_week:
        v["views"] = views.get(v["id"], 0)
    ranked = sorted(this_week, key=lambda v: v["views"], reverse=True)
    try:
        times = _release_times(channel, _youtube(channel.client_secret_path, channel.token_path))
    except Exception:
        times = []

    def total(vs):
        return sum(v["views"] for v in vs)

    data = {
        "videos": len(this_week), "views": total(this_week),
        "median": statistics.median([v["views"] for v in this_week]) if this_week else 0,
        "last_videos": len(last_week), "last_views": total(last_week),
        "release_times": times,
        "best": ranked[:3], "worst": ranked[-3:][::-1] if len(ranked) > 3 else [],
    }
    lesson = _rows("SELECT rules_json FROM retention_lessons WHERE channel = ? ORDER BY id DESC LIMIT 1", (channel.id,))
    try:
        data["retention_rules"] = [x.get("rule") for x in json.loads(lesson[0]["rules_json"])] if lesson else []
    except (ValueError, TypeError):
        data["retention_rules"] = []
    data["winners"] = [r["title"] for r in _rows(
        "SELECT title FROM winners WHERE channel = ? AND found_at >= ?", (channel.id, (now - timedelta(days=7)).isoformat()))]
    data["ab_results"] = [f"{r['result'] or r['winner']}" for r in _rows(
        "SELECT winner, result FROM ab_tests WHERE channel = ? AND finished_at >= ?",
        (channel.id, (now - timedelta(days=7)).isoformat()))]
    money = _rows("SELECT data FROM monetization WHERE channel = ?", (channel.id,))
    try:
        m = json.loads(money[0]["data"]) if money else {}
        data["subs"], data["hours"], data["shorts_views"] = m.get("subs"), m.get("hours"), m.get("shorts_views")
    except ValueError:
        pass
    return data


def _advice(channel, data: dict) -> list[str]:
    from .genre_topics import _script_json

    raw = _script_json(
        f"You are the growth strategist of the YouTube channel '{channel.name}' ({channel.genre}). "
        f"This week's measured numbers (JSON): {json.dumps(data, ensure_ascii=False)[:3500]}\n"
        "Give exactly 3 concrete changes to try next week (topics, hooks, titles, thumbnails, length or timing), "
        "each one line, each tied to a number above. If the numbers are too small to conclude anything "
        "(under ~100 views per video), say that in the first line and suggest tests, not conclusions.\n"
        'Return ONLY JSON: {"changes": [str, str, str]}')
    return [str(c) for c in (raw or {}).get("changes", [])][:3] if isinstance(raw, dict) else []


def _text(channel, data: dict, changes: list[str]) -> str:
    change = (f"{(data['views'] - data['last_views']) * 100 // data['last_views']:+d}%"
              if data["last_views"] else "new")
    lines = [f"📊 Weekly report: {channel.name}",
             f"{data['videos']} videos, {data['views']:,} views ({change} vs last week: "
             f"{data['last_videos']} videos, {data['last_views']:,} views). Median per video: {int(data['median'])}."]
    if data["best"]:
        lines += ["", "🏆 Best:"] + [f"  {v['views']:,} · {v['title'][:70]}" for v in data["best"]]
    if data["worst"]:
        lines += ["", "🐢 Weakest:"] + [f"  {v['views']:,} · {v['title'][:70]}" for v in data["worst"]]
    if len(data.get("release_times") or []) >= 2:
        t = data["release_times"]
        lines += ["", "🕒 Release times (US Eastern, median views of Shorts, last 4 weeks): "
                  + ", ".join(f"{x['time']} {x['median']} ({x['shorts']})" for x in t)]
        if t[-1]["median"] and t[0]["median"] >= 2 * t[-1]["median"] and t[-1]["shorts"] >= 8:
            lines.append(f"  → {t[0]['time']} clearly beats {t[-1]['time']}: worth moving that slot (tell me and I "
                         "will change it without clashing with the other channels).")
    if data.get("winners"):
        lines += ["", "🚀 Winners this week (long video + Part 2 on the way): " + "; ".join(data["winners"])[:300]]
    if data.get("ab_results"):
        lines += ["", "🖼 A/B results: " + "; ".join(data["ab_results"])[:300]]
    if data.get("subs") is not None:
        lines += ["", f"💰 {data['subs']} subs · {data.get('hours') if data.get('hours') is not None else '?'} h · "
                      f"{data.get('shorts_views') if data.get('shorts_views') is not None else '?'} Shorts views (90 d)"]
    try:
        from .learning import weekly_lines

        lines += weekly_lines(channel.id)
    except Exception:
        pass
    if changes:
        lines += ["", "🧪 Try next week:"] + [f"  {i + 1}. {c}" for i, c in enumerate(changes)]
    return "\n".join(lines)


def send_if_due(force: bool = False, today: date | None = None) -> list[str]:
    from .channels import load_channels
    from .notifier import notify

    today = today or date.today()
    if not force and today.weekday() != SEND_WEEKDAY:
        return []
    week = f"{today.isocalendar().year}-W{today.isocalendar().week:02d}"
    messages: list[str] = []
    for channel in load_channels():
        if getattr(channel, "builtin", False) or not channel.token_path.exists():
            continue
        if not force and _rows("SELECT 1 FROM weekly_reports WHERE week = ? AND channel = ?", (week, channel.id)):
            continue
        try:
            data = _measure(channel)
            changes = _advice(channel, data) if data["videos"] else []
            text = _text(channel, data, changes)
            sent = notify(text)
            conn = _conn()
            try:
                conn.execute("INSERT OR REPLACE INTO weekly_reports VALUES (?, ?, ?, ?, ?, ?)",
                             (week, channel.id, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                              json.dumps(data | {"changes": changes}, ensure_ascii=False), text, int(sent)))
                conn.commit()
            finally:
                conn.close()
            messages.append(f"[weekly] {channel.id}: report for {week}" + (" sent" if sent else " saved"))
        except Exception as exc:
            messages.append(f"[weekly] {channel.id}: skipped ({str(exc)[:160]})")
    return messages
