"""A Short that does well earns a long video (and a Part 2) on the same subject.

Every run looks at each channel's Shorts that went public 2 to 10 days ago. A
Short is a winner when its views are at least twice the median of the
channel's recent Shorts (and at least WINNER_MIN_VIEWS). For a winner the line
of next videos (topic_queue) gets:
  - a LONG video on the same subject, going deeper (8-10 minutes), and
  - a "Part 2" Short with a new angle,
both made by the channel's normal daily runs. Once the long video is on
YouTube, the Short's description gets a "Full story" link to it and the long
video's description a link back (link_pending), and series.py puts them in the
same playlist.

Views come from the Data API (videos.list statistics, 1 unit per 50 videos).
"""
from __future__ import annotations

import sqlite3
import statistics
from datetime import datetime, timedelta, timezone

from .config import settings

WINNER_MIN_VIEWS = 300
WINNER_FACTOR = 2.0
MAX_WINNERS_PER_RUN = 1          # per channel; a long video a day is plenty


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS winners (
        short_video_id TEXT PRIMARY KEY, channel TEXT, title TEXT, views INTEGER, median INTEGER,
        found_at TEXT, long_title TEXT, long_video_id TEXT, linked_at TEXT)""")
    return conn


def _video_id(url: str) -> str:
    return url.split("v=", 1)[1].split("&", 1)[0] if url and "v=" in url else ""


def _public_shorts(channel_id: str, oldest_days: int = 30) -> list[sqlite3.Row]:
    since = (datetime.now(timezone.utc) - timedelta(days=oldest_days)).isoformat()
    conn = _conn()
    try:
        return conn.execute(
            "SELECT id, title, topic, video_url, COALESCE(publish_at, upload_date) AS out_at FROM videos "
            "WHERE channel = ? AND COALESCE(content_type, 'short') = 'short' AND video_url IS NOT NULL "
            "AND status IN ('uploaded', 'scheduled') AND COALESCE(publish_at, upload_date) >= ?",
            (channel_id, since)).fetchall()
    finally:
        conn.close()


def _views(channel, video_ids: list[str]) -> dict[str, int]:
    from .youtube_upload import _youtube

    youtube = _youtube(channel.client_secret_path, channel.token_path)
    out: dict[str, int] = {}
    for start in range(0, len(video_ids), 50):
        reply = youtube.videos().list(part="statistics", id=",".join(video_ids[start:start + 50])).execute()
        for item in reply.get("items", []):
            out[item["id"]] = int(item.get("statistics", {}).get("viewCount", 0))
    return out


def _ideas(channel, title: str) -> dict:
    """A long-video title and a Part 2 Short title for a winning Short's subject."""
    from .genre_topics import _script_json

    raw = _script_json(
        f"A YouTube Short on our {channel.genre} channel did very well: \"{title}\".\n"
        "Plan two follow-ups on the SAME subject:\n"
        "1. long: an 8-10 minute documentary that goes much deeper (the full story, causes, what happened "
        "after, what it means). A curious, specific title, not a copy of the Short's title.\n"
        "2. part2: a new Short with a different angle or a surprising detail the first one did not cover; "
        "its title starts with the subject, not with 'Part 2'.\n"
        "Both titles may only promise well-established facts: no invented legends, curses, numbers or "
        "claims, and no exaggeration a viewer would find false.\n"
        'Return ONLY JSON: {"long": {"title": str, "hook": str}, "part2": {"title": str, "hook": str}}')
    return raw if isinstance(raw, dict) else {}


def find_winners(channel_ids=None) -> list[str]:
    from .channels import load_channels
    from .topic_queue import add_auto

    messages: list[str] = []
    now = datetime.now(timezone.utc)
    for channel in load_channels():
        if channel_ids and channel.id not in channel_ids:
            continue
        if getattr(channel, "builtin", False) or not channel.token_path.exists():
            continue
        try:
            rows = _public_shorts(channel.id)
            ids = {_video_id(r["video_url"]): r for r in rows if _video_id(r["video_url"])}
            if len(ids) < 4:
                continue
            views = _views(channel, list(ids))
            median = statistics.median(views.values()) if views else 0
            bar = max(WINNER_MIN_VIEWS, WINNER_FACTOR * median)
            conn = _conn()
            try:
                known = {r[0] for r in conn.execute("SELECT short_video_id FROM winners WHERE channel = ?",
                                                    (channel.id,))}
            finally:
                conn.close()
            picks = []
            try:
                from .verified_facts import is_verified_channel, source_url

                verified = is_verified_channel(channel)
            except Exception:
                verified, source_url = False, None
            for vid, row in ids.items():
                if verified and not source_url(channel, row["topic"]):
                    continue  # a fact-checked channel only builds on Shorts with a real source
                try:
                    out_at = datetime.fromisoformat(str(row["out_at"]).replace("Z", "+00:00"))
                except ValueError:
                    continue
                age = now - (out_at if out_at.tzinfo else out_at.replace(tzinfo=timezone.utc))
                if timedelta(days=2) <= age <= timedelta(days=10) and vid not in known \
                        and views.get(vid, 0) >= bar:
                    picks.append((views[vid], vid, row))
            for count, vid, row in sorted(picks, reverse=True)[:MAX_WINNERS_PER_RUN]:
                ideas = _ideas(channel, row["title"])
                long_idea, part2 = ideas.get("long") or {}, ideas.get("part2") or {}
                ratio = round(count / median, 1) if median else 0
                if long_idea.get("title"):
                    add_auto(channel.id, long_idea["title"], long_idea.get("hook", ""), kind="long",
                             source="winner", from_title=row["title"], ratio=ratio)
                if part2.get("title"):
                    add_auto(channel.id, part2["title"], part2.get("hook", ""), kind="short",
                             source="winner", from_title=row["title"], ratio=ratio)
                conn = _conn()
                try:
                    conn.execute("INSERT OR IGNORE INTO winners (short_video_id, channel, title, views, median, "
                                 "found_at, long_title) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                 (vid, channel.id, row["title"], count, int(median),
                                  now.isoformat(timespec="seconds"), str(long_idea.get("title") or "")[:200]))
                    conn.commit()
                finally:
                    conn.close()
                messages.append(f"[winners] {channel.id}: '{row['title'][:60]}' has {count} views "
                                f"({ratio}x the usual): long video '{str(long_idea.get('title'))[:60]}' "
                                "and a Part 2 Short are in the line")
        except Exception as exc:
            messages.append(f"[winners] {channel.id}: skipped ({str(exc)[:160]})")
    return messages


def _add_line(youtube, video_id: str, line: str) -> bool:
    """Append a line to a video's description (videos.update, 50 units)."""
    item = youtube.videos().list(part="snippet", id=video_id).execute().get("items", [])
    if not item:
        return False
    snippet = item[0]["snippet"]
    if line in snippet.get("description", ""):
        return True
    snippet["description"] = (snippet.get("description", "").rstrip() + "\n\n" + line)[:4900]
    body = {"id": video_id, "snippet": {k: snippet[k] for k in ("title", "description", "categoryId", "tags",
                                                                "defaultLanguage") if k in snippet}}
    youtube.videos().update(part="snippet", body=body).execute()
    return True


def link_pending() -> list[str]:
    """Once a winner's long video is on YouTube, link the Short and the long video both ways."""
    from .channels import get_channel
    from .youtube_upload import _youtube

    messages: list[str] = []
    conn = _conn()
    try:
        open_rows = conn.execute("SELECT * FROM winners WHERE linked_at IS NULL AND long_title != ''").fetchall()
        for w in open_rows:
            # The long video the daily run made from this winner's queued topic
            # (topic_queue_used.our_title, or the queued title itself).
            used = conn.execute(
                "SELECT u.our_title FROM topic_queue_auto a JOIN topic_queue_used u ON u.id = a.id "
                "WHERE a.channel = ? AND a.source = 'winner' AND a.kind = 'long' AND a.title = ?",
                (w["channel"], w["long_title"])).fetchone()
            if not used:
                continue
            title = str(used["our_title"] or "")[:60]
            long_row = conn.execute(
                "SELECT video_url, publish_at FROM videos WHERE channel = ? AND content_type = 'long' "
                "AND video_url IS NOT NULL AND title LIKE ? ORDER BY id DESC LIMIT 1",
                (w["channel"], title.replace("%", "") + "%")).fetchone()
            if not long_row:
                continue
            publish = long_row["publish_at"]
            if publish and datetime.fromisoformat(str(publish).replace("Z", "+00:00")) > datetime.now(timezone.utc):
                continue  # still private: a link to it would not open yet
            long_id = _video_id(long_row["video_url"])
            try:
                channel = get_channel(w["channel"])
                youtube = _youtube(channel.client_secret_path, channel.token_path)
                _add_line(youtube, w["short_video_id"], f"▶ Full story: https://www.youtube.com/watch?v={long_id}")
                _add_line(youtube, long_id, f"⚡ The 60-second version: https://www.youtube.com/shorts/{w['short_video_id']}")
                conn.execute("UPDATE winners SET long_video_id = ?, linked_at = ? WHERE short_video_id = ?",
                             (long_id, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                              w["short_video_id"]))
                conn.commit()
                messages.append(f"[winners] {w['channel']}: linked Short {w['short_video_id']} and long {long_id}")
            except Exception as exc:
                messages.append(f"[winners] {w['channel']}: link failed ({str(exc)[:140]})")
    finally:
        conn.close()
    return messages


def summary(channel_id: str) -> list[dict]:
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM winners WHERE channel = ? ORDER BY found_at DESC LIMIT 10", (channel_id,))]
    finally:
        conn.close()
