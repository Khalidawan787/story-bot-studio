"""Long video -> 2-3 Shorts that each stand on their own and point to it.

After a long video is on YouTube, the AI reads its script and picks the 2-3
parts that work as a complete Short by themselves (a surprising fact, one
episode of the story). Each goes into the channel's line of next videos
(source "repurpose") with that part's narration as the brief, so the Short is
built from material that was already researched and checked. The Short opens
with its own context (not a random clip) and, once both are public, its
description gets "▶ Full video: <long video>" (link_pending).

At most one long video per channel per run; Shorts made this way replace
planned Shorts, they do not add uploads.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from .config import settings

PER_LONG = 3
MAX_AGE_DAYS = 14


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS repurposed (
        long_video_id TEXT PRIMARY KEY, channel TEXT, long_title TEXT, made_at TEXT, shorts INTEGER)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS repurpose_items (
        item_title TEXT, channel TEXT, long_video_id TEXT, linked_short TEXT, linked_at TEXT,
        PRIMARY KEY (channel, item_title))""")
    return conn


def _video_id(url: str) -> str:
    return url.split("v=", 1)[1].split("&", 1)[0] if url and "v=" in url else ""


def _candidates(channel_id: str) -> list[sqlite3.Row]:
    since = (datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)).isoformat()
    conn = _conn()
    try:
        done = {r[0] for r in conn.execute("SELECT long_video_id FROM repurposed")}
        rows = conn.execute(
            "SELECT topic, title, video_url FROM videos WHERE channel = ? AND content_type = 'long' "
            "AND video_url IS NOT NULL AND status IN ('uploaded', 'scheduled') AND created_at >= ? "
            "ORDER BY id DESC", (channel_id, since)).fetchall()
    finally:
        conn.close()
    return [r for r in rows if _video_id(r["video_url"]) and _video_id(r["video_url"]) not in done]


def _parts(channel, title: str, lines: list[str]) -> list[dict]:
    from .genre_topics import _script_json

    numbered = "\n".join(f"{i}. {t}" for i, t in enumerate(lines))
    raw = _script_json(
        f"This is the narration of our long YouTube video \"{title}\" (channel: {channel.genre}), one line per scene:\n"
        f"{numbered}\n"
        f"Pick up to {PER_LONG} parts (each a run of consecutive lines) that would each make a complete, "
        "satisfying 50-second Short ON ITS OWN: one surprising fact or one episode with its own payoff. The parts "
        "must not overlap and must be clearly different from each other. Skip parts that only make sense with "
        "the rest of the video. For each give a curious Short title (under 70 characters, different from the "
        "long video's title, no clickbait lies) and a one-line hook.\n"
        'Return ONLY JSON: {"parts": [{"first": int, "last": int, "title": str, "hook": str}]}')
    out = []
    for p in (raw or {}).get("parts", []) if isinstance(raw, dict) else []:
        try:
            first, last = int(p["first"]), int(p["last"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= first <= last < len(lines) and p.get("title"):
            out.append({"title": str(p["title"]), "hook": str(p.get("hook", "")),
                        "text": " ".join(lines[first:last + 1])})
    return out[:PER_LONG]


def make_shorts(channel_ids=None) -> list[str]:
    from .channels import load_channels
    from .lessons import load_lesson_for
    from .topic_queue import add_auto

    messages: list[str] = []
    for channel in load_channels():
        if channel_ids and channel.id not in channel_ids:
            continue
        if getattr(channel, "builtin", False) or not channel.token_path.exists():
            continue
        for row in _candidates(channel.id)[:1]:
            long_id = _video_id(row["video_url"])
            long_title = str(row["title"]).split(" | ")[0]
            try:
                lesson = load_lesson_for(channel, row["topic"])
                lines = [str(s.line or "").strip() for s in lesson.scenes]
                lines = [t for t in lines if t]
                if len(lines) < 6:
                    raise RuntimeError("script too short to split")
                made = 0
                for part in _parts(channel, long_title, lines):
                    hook = (f"FROM OUR LONG VIDEO \"{long_title}\" — use this part (already checked facts): "
                            f"{part['text'][:1200]} || Hook: {part['hook']}")
                    if add_auto(channel.id, part["title"], hook, kind="short", source="repurpose",
                                from_title=long_title):
                        made += 1
                        conn = _conn()
                        try:
                            conn.execute("INSERT OR IGNORE INTO repurpose_items (item_title, channel, long_video_id) "
                                         "VALUES (?, ?, ?)", (" ".join(part["title"].split())[:200], channel.id, long_id))
                            conn.commit()
                        finally:
                            conn.close()
                status = made
            except Exception as exc:
                messages.append(f"[repurpose] {channel.id}: '{long_title[:50]}' skipped ({str(exc)[:120]})")
                if "too short" not in str(exc):
                    continue  # tried again on a later run (e.g. its script was not saved yet)
                status = -1
            conn = _conn()
            try:
                conn.execute("INSERT OR REPLACE INTO repurposed VALUES (?, ?, ?, ?, ?)",
                             (long_id, channel.id, long_title, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                              status))
                conn.commit()
            finally:
                conn.close()
            if status > 0:
                messages.append(f"[repurpose] {channel.id}: {status} Shorts from '{long_title[:60]}' are in the line")
    return messages


def link_pending() -> list[str]:
    """A repurposed Short that is public gets '▶ Full video' to its long video (once that is public too)."""
    from .channels import get_channel
    from .winners import _add_line
    from .youtube_upload import _youtube

    now = datetime.now(timezone.utc)

    def public(at) -> bool:
        if not at:
            return True
        try:
            t = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        except ValueError:
            return False
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)) <= now

    messages: list[str] = []
    conn = _conn()
    try:
        for item in conn.execute("SELECT * FROM repurpose_items WHERE linked_at IS NULL").fetchall():
            used = conn.execute(
                "SELECT u.our_title FROM topic_queue_auto a JOIN topic_queue_used u ON u.id = a.id "
                "WHERE a.channel = ? AND a.source = 'repurpose' AND a.title = ?",
                (item["channel"], item["item_title"])).fetchone()
            if not used or not used["our_title"]:
                continue
            short = conn.execute(
                "SELECT video_url, publish_at FROM videos WHERE channel = ? AND COALESCE(content_type, 'short') = 'short' "
                "AND video_url IS NOT NULL AND title LIKE ? ORDER BY id DESC LIMIT 1",
                (item["channel"], str(used["our_title"])[:60].replace("%", "") + "%")).fetchone()
            long_row = conn.execute("SELECT publish_at FROM videos WHERE video_url LIKE ? LIMIT 1",
                                    ("%" + item["long_video_id"] + "%",)).fetchone()
            if not short or not public(short["publish_at"]) or (long_row and not public(long_row["publish_at"])):
                continue
            short_id = _video_id(short["video_url"])
            try:
                channel = get_channel(item["channel"])
                youtube = _youtube(channel.client_secret_path, channel.token_path)
                _add_line(youtube, short_id, f"▶ Full video: https://www.youtube.com/watch?v={item['long_video_id']}")
                conn.execute("UPDATE repurpose_items SET linked_short = ?, linked_at = ? WHERE channel = ? AND item_title = ?",
                             (short_id, now.isoformat(timespec="seconds"), item["channel"], item["item_title"]))
                conn.commit()
                messages.append(f"[repurpose] {item['channel']}: Short {short_id} now links to {item['long_video_id']}")
            except Exception as exc:
                messages.append(f"[repurpose] {item['channel']}: link failed ({str(exc)[:140]})")
    finally:
        conn.close()
    return messages
