"""Series playlists: every public video goes into a playlist of its theme.

A viewer who finishes one video in a playlist is offered the next one, which
is the cheapest watch time there is. For each channel the AI keeps a small set
of series ("Lost Empires", "Deep Ocean Giants"), at most MAX_SERIES, and puts
each new public video into the series it belongs to, starting a new series
only when none fits. A winner's long video and its Part 2 Short (winners.py)
land in the same series as the Short that earned them, since their titles share
the subject.

Uses the channel's own upload login (it has the youtube.force-ssl scope).
Quota: playlistItems.insert 50 units per video, playlists.insert 50 per new series.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from .config import settings

MAX_SERIES = 8
MAX_PER_RUN = 4          # per channel


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS series (
        channel TEXT, name TEXT, playlist_id TEXT, created_at TEXT, PRIMARY KEY (channel, name))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS series_items (
        video_id TEXT PRIMARY KEY, channel TEXT, series TEXT, added_at TEXT)""")
    return conn


def _video_id(url: str) -> str:
    return url.split("v=", 1)[1].split("&", 1)[0] if url and "v=" in url else ""


def _waiting(channel_id: str) -> list[sqlite3.Row]:
    """Public videos of the last 30 days not in a series yet, newest first."""
    now = datetime.now(timezone.utc)
    conn = _conn()
    try:
        done = {r[0] for r in conn.execute("SELECT video_id FROM series_items WHERE channel = ?", (channel_id,))}
        rows = conn.execute(
            "SELECT title, video_url, content_type, COALESCE(publish_at, upload_date) AS out_at FROM videos "
            "WHERE channel = ? AND video_url IS NOT NULL AND status IN ('uploaded', 'scheduled') "
            "AND COALESCE(publish_at, upload_date) >= ? ORDER BY out_at DESC",
            (channel_id, (now - timedelta(days=30)).isoformat())).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        vid = _video_id(r["video_url"])
        try:
            out_at = datetime.fromisoformat(str(r["out_at"]).replace("Z", "+00:00"))
            out_at = out_at if out_at.tzinfo else out_at.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if vid and vid not in done and out_at <= now:
            out.append(r)
    return out


def _choose(channel, titles: list[str], existing: list[str]) -> dict[str, str]:
    from .genre_topics import _script_json

    raw = _script_json(
        f"Our YouTube channel '{channel.name}' ({channel.genre}) groups its videos into series playlists.\n"
        f"Existing series: {existing or 'none yet'}.\n"
        f"New videos:\n" + "\n".join(f"- {t}" for t in titles) + "\n"
        f"Put each video in the existing series it fits. Start a new series only when none fits and there "
        f"are fewer than {MAX_SERIES}; a new series name is 2-4 words, broad enough for many future videos "
        "(e.g. 'Lost Empires', 'Ocean Giants', 'Space Mysteries'), title case, no channel name, no emoji.\n"
        "Each series holds closely related videos a viewer would binge together (one animal group, one "
        "region, one era, one science field), so use several series, never one catch-all: with no "
        "existing series, split these videos into 3-5 series.\n"
        'Return ONLY JSON: {"assign": [{"title": str, "series": str}]}')
    out = {}
    for item in (raw or {}).get("assign", []) if isinstance(raw, dict) else []:
        if item.get("title") and item.get("series"):
            out[str(item["title"]).strip()] = " ".join(str(item["series"]).split())[:60]
    return out


def assign_new(channel_ids=None) -> list[str]:
    from .channels import load_channels
    from .youtube_upload import _youtube

    messages: list[str] = []
    for channel in load_channels():
        if channel_ids and channel.id not in channel_ids:
            continue
        if getattr(channel, "builtin", False) or not channel.token_path.exists():
            continue
        try:
            rows = _waiting(channel.id)[:MAX_PER_RUN]
            if not rows:
                continue
            conn = _conn()
            try:
                known = {r["name"]: r["playlist_id"] for r in conn.execute(
                    "SELECT name, playlist_id FROM series WHERE channel = ?", (channel.id,))}
            finally:
                conn.close()
            picks = _choose(channel, [r["title"] for r in rows], sorted(known))
            youtube = _youtube(channel.client_secret_path, channel.token_path)
            for r in rows:
                name = picks.get(r["title"].strip())
                if not name:
                    continue
                if name not in known:
                    if len(known) >= MAX_SERIES:
                        continue
                    created = youtube.playlists().insert(part="snippet,status", body={
                        "snippet": {"title": name,
                                    "description": f"{name}: a {channel.name} series. New videos are added here."},
                        "status": {"privacyStatus": "public"}}).execute()
                    known[name] = created["id"]
                    conn = _conn()
                    try:
                        conn.execute("INSERT OR REPLACE INTO series VALUES (?, ?, ?, ?)",
                                     (channel.id, name, created["id"],
                                      datetime.now(timezone.utc).isoformat(timespec="seconds")))
                        conn.commit()
                    finally:
                        conn.close()
                    messages.append(f"[series] {channel.id}: new series playlist '{name}'")
                vid = _video_id(r["video_url"])
                youtube.playlistItems().insert(part="snippet", body={"snippet": {
                    "playlistId": known[name], "resourceId": {"kind": "youtube#video", "videoId": vid}}}).execute()
                conn = _conn()
                try:
                    conn.execute("INSERT OR REPLACE INTO series_items VALUES (?, ?, ?, ?)",
                                 (vid, channel.id, name, datetime.now(timezone.utc).isoformat(timespec="seconds")))
                    conn.commit()
                finally:
                    conn.close()
                messages.append(f"[series] {channel.id}: '{r['title'][:50]}' -> {name}")
        except Exception as exc:
            messages.append(f"[series] {channel.id}: skipped ({str(exc)[:160]})")
    return messages


def summary(channel_id: str) -> list[dict]:
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT s.name, s.playlist_id, COUNT(i.video_id) AS videos FROM series s "
            "LEFT JOIN series_items i ON i.channel = s.channel AND i.series = s.name "
            "WHERE s.channel = ? GROUP BY s.name ORDER BY videos DESC", (channel_id,))]
    finally:
        conn.close()
