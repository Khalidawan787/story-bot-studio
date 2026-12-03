"""YouTube Community post drafts: ready to paste, one per channel per day.

YouTube has no API for Community posts, so the bot cannot post them itself.
Instead it writes one draft a day per channel: a poll (question + 4 short
options) or a teaser for the channel's next video, and sends it to Telegram
and the dashboard. Posting takes the owner 20 seconds in the YouTube app
(Create > Post). Polls bring viewers back between uploads and tell YouTube the
channel has an active audience.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone

from .config import settings


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS community_drafts (
        channel TEXT, day TEXT, kind TEXT, data TEXT, created_at TEXT, sent INTEGER DEFAULT 0,
        PRIMARY KEY (channel, day))""")
    return conn


def _context(channel_id: str) -> tuple[list[str], list[str]]:
    """Recent video titles, and the next waiting topics in the line."""
    conn = _conn()
    try:
        recent = [r[0] for r in conn.execute(
            "SELECT title FROM videos WHERE channel = ? AND video_url IS NOT NULL ORDER BY id DESC LIMIT 8",
            (channel_id,))]
    except sqlite3.Error:
        recent = []
    finally:
        conn.close()
    try:
        from .topic_queue import view

        upcoming = [r["title"] for r in view(channel_id) if r["state"] == "waiting"][:3]
    except Exception:
        upcoming = []
    return recent, upcoming


def _write(channel, recent: list[str], upcoming: list[str]) -> dict:
    from .genre_topics import _script_json

    kind = "teaser" if upcoming and date.today().toordinal() % 3 == 0 else "poll"
    ask = ("a POLL: a fun question about the channel's subject with exactly 4 short options (each under 60 "
           "characters), one of which is the surprising true answer, plus a one-line note revealing it for the "
           "owner. The question must make viewers want to answer." if kind == "poll" else
           f"a TEASER text post (2-3 short lines, one emoji at most) for the next video: \"{upcoming[0]}\", "
           "ending with a question viewers can answer in the comments.")
    raw = _script_json(
        f"Write a YouTube Community post for the channel '{channel.name}' ({channel.genre}).\n"
        f"Recent videos: {recent or 'none'}.\nWrite {ask}\n"
        "Only true, well-established facts. English. No hashtags.\n"
        'Return ONLY JSON: {"text": str, "options": [str], "answer": str}')
    data = raw if isinstance(raw, dict) else {}
    data["kind"] = kind
    if kind == "poll" and len(data.get("options") or []) != 4:
        data["kind"] = "text"
    return data


def _message(channel, data: dict) -> str:
    lines = [f"📝 Community post for {channel.name} (YouTube app: Create > Post)", "", data.get("text", "")]
    if data.get("kind") == "poll":
        lines += ["", "Poll options:"] + [f"  {i + 1}. {o}" for i, o in enumerate(data["options"])]
        if data.get("answer"):
            lines += ["", f"(Answer, for you: {data['answer']})"]
    return "\n".join(lines)


def make_today(channel_ids=None) -> list[str]:
    from .channels import load_channels
    from .notifier import notify

    messages: list[str] = []
    today = date.today().isoformat()
    for channel in load_channels():
        if channel_ids and channel.id not in channel_ids:
            continue
        if getattr(channel, "builtin", False) or not channel.token_path.exists():
            continue
        conn = _conn()
        try:
            done = conn.execute("SELECT 1 FROM community_drafts WHERE channel = ? AND day = ?",
                                (channel.id, today)).fetchone()
        finally:
            conn.close()
        if done:
            continue
        try:
            data = _write(channel, *_context(channel.id))
            if not data.get("text"):
                continue
            sent = notify(_message(channel, data))
            conn = _conn()
            try:
                conn.execute("INSERT OR REPLACE INTO community_drafts VALUES (?, ?, ?, ?, ?, ?)",
                             (channel.id, today, data["kind"], json.dumps(data, ensure_ascii=False),
                              datetime.now(timezone.utc).isoformat(timespec="seconds"), int(sent)))
                conn.commit()
            finally:
                conn.close()
            messages.append(f"[community] {channel.id}: {data['kind']} draft ready"
                            + (" (sent to Telegram)" if sent else ""))
        except Exception as exc:
            messages.append(f"[community] {channel.id}: skipped ({str(exc)[:160]})")
    return messages


def recent(limit: int = 8) -> list[dict]:
    """The latest drafts for the dashboard."""
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM community_drafts ORDER BY day DESC, channel LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        item = dict(r)
        item["data"] = json.loads(item["data"])
        out.append(item)
    return out
