"""Fast trend Shorts: a fresh news story in a channel's niche jumps the line.

Each run looks at Google News (last 24 hours, free, no key) for the channel's
niche searches. If the AI finds a story that fits the channel well and a
general viewer would care about today, it goes to the FRONT of the channel's
line of next videos (topic_queue, source "breaking", Short only). The very next
daily run for that channel makes it, so the Short is out within hours of the
news, while people are searching for it.

At most one breaking Short per channel per day, and it counts toward the
normal daily Shorts (it replaces a planned one, it does not add an upload).
"""
from __future__ import annotations

import sqlite3
import urllib.parse
from datetime import datetime, timedelta, timezone

from .config import settings

# Google News searches per channel; other channels fall back to their genre.
SEARCHES = {
    "chronovanta": ("scientists breakthrough", "NASA discovery", "new technology future", "physicists discover"),
    "pastveil_mysteries": ("archaeologists discover", "ancient tomb found", "historians reveal", "shipwreck discovered"),
    "pondermals": ("new species discovered", "rare animal spotted", "wildlife scientists discover", "animal behavior study"),
    "atlas_novera": ("border dispute", "new country capital", "island nation", "country map changes"),
}
PER_DAY = 1
MAX_HEADLINES = 30


def _rss(query: str) -> list[str]:
    from .trending import _rss_headlines

    url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(f"{query} when:1d")
           + "&hl=en-US&gl=US&ceid=US:en")
    try:
        return [t.title for t in _rss_headlines(url, "news", 1.0)]
    except Exception:
        return []


def headlines(channel) -> list[str]:
    queries = SEARCHES.get(channel.id) or (channel.genre,)
    seen, out = set(), []
    for q in queries:
        for title in _rss(q):
            key = title.lower()[:80]
            if key not in seen:
                seen.add(key)
                out.append(title)
    return out[:MAX_HEADLINES]


def _recent_count(channel_id: str) -> int:
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        return conn.execute("SELECT COUNT(*) FROM topic_queue_auto WHERE channel = ? AND source = 'breaking' "
                            "AND added_at >= ?", (channel_id, since)).fetchone()[0]
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def _pick(channel, news: list[str], recent_titles: list[str]) -> dict:
    from .genre_topics import _script_json

    raw = _script_json(
        f"Our YouTube Shorts channel '{channel.name}' is about: {channel.genre}.\n"
        "Today's news headlines (last 24 hours):\n" + "\n".join(f"{i}. {h}" for i, h in enumerate(news)) + "\n"
        "Our recent video titles (do not repeat a subject):\n" + "\n".join(f"- {t}" for t in recent_titles[:20]) + "\n"
        "Pick AT MOST ONE headline that (a) clearly fits the channel's subject, (b) a general viewer would find "
        "fascinating today, (c) is not politics, crime, a disaster with victims, a celebrity or a product launch, "
        "and (d) can be explained in a 50-second Short using only what the headline says plus well-established "
        "background facts. If none fits well, pick none: a weak pick is worse than no pick.\n"
        "For the pick, write a curious Short title (under 70 characters, no clickbait lies) and a one-line hook.\n"
        'Return ONLY JSON: {"index": int or null, "title": str, "hook": str}')
    return raw if isinstance(raw, dict) else {}


def _recent_titles(channel_id: str) -> list[str]:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        return [r[0] for r in conn.execute("SELECT title FROM videos WHERE channel = ? ORDER BY id DESC LIMIT 20",
                                           (channel_id,))]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def check(channel_ids=None) -> list[str]:
    from .channels import load_channels
    from .topic_queue import add_auto

    messages: list[str] = []
    for channel in load_channels():
        if channel_ids and channel.id not in channel_ids:
            continue
        if getattr(channel, "builtin", False) or not channel.token_path.exists():
            continue
        try:
            from .trending import is_trending_channel

            if is_trending_channel(channel):
                continue  # the world-trends channel already lives on the news
        except Exception:
            pass
        if _recent_count(channel.id) >= PER_DAY:
            continue
        try:
            news = headlines(channel)
            if not news:
                continue
            pick = _pick(channel, news, _recent_titles(channel.id))
            index = pick.get("index")
            if not isinstance(index, int) or not 0 <= index < len(news) or not pick.get("title"):
                messages.append(f"[breaking] {channel.id}: {len(news)} headlines, none a strong fit")
                continue
            pick["title"] = str(pick["title"]).split(" | ")[0].strip()
            hook = f"NEWS TODAY: {news[index]}. {pick.get('hook', '')}"
            if add_auto(channel.id, pick["title"], hook, kind="short", source="breaking", from_title=news[index]):
                messages.append(f"[breaking] {channel.id}: '{pick['title']}' goes first (news: {news[index][:80]})")
        except Exception as exc:
            messages.append(f"[breaking] {channel.id}: skipped ({str(exc)[:160]})")
    return messages
