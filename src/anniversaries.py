"""History calendar: a Short about an event a few days before its anniversary.

People search for an event around its anniversary (a battle, a discovery, a
founding). For the history channels, each day the bot reads Wikipedia's "On
this day" list for the date LEAD_DAYS ahead (dates come from Wikipedia, not
from the AI), the AI picks the event that best fits the channel, and it goes in
the channel's line of next videos (source "anniversary"). The daily runs make
it, so the Short is out 2-3 days before the date, when searches start rising.
Round anniversaries (25, 50, 75, 100... years) are preferred.

One per channel per day; it replaces a planned Short, it does not add one.
"""
from __future__ import annotations

import json
import sqlite3
import urllib.request
from datetime import date, datetime, timedelta, timezone

from .config import settings

CHANNELS = {"pastveil_mysteries", "atlas_novera"}
LEAD_DAYS = 3
MIN_YEARS_AGO = 30          # history, not recent news
FEED = "https://api.wikimedia.org/feed/v1/wikipedia/en/onthisday/{kind}/{m:02d}/{d:02d}"
BLOCKED = ("shooting", "massacre", "terrorist", "suicide", "rape", "genocide", "bombing of", "murder")


def _events(day: date) -> list[dict]:
    out, seen = [], set()
    for kind in ("selected", "events"):
        try:
            request = urllib.request.Request(FEED.format(kind=kind, m=day.month, d=day.day),
                                             headers={"User-Agent": "StoryBotStudio/1.0 (history calendar)"})
            with urllib.request.urlopen(request, timeout=30) as response:
                items = json.load(response).get(kind, [])
        except Exception:
            continue
        for e in items:
            try:
                year = int(e.get("year"))
            except (TypeError, ValueError):
                continue
            text = " ".join(str(e.get("text", "")).split())
            pages = [p.get("title", "").replace("_", " ") for p in e.get("pages") or [] if p.get("title")]
            if not text or not pages or text in seen or day.year - year < MIN_YEARS_AGO:
                continue
            if any(b in text.lower() for b in BLOCKED):
                continue
            seen.add(text)
            out.append({"year": year, "text": text, "pages": pages[:3], "years_ago": day.year - year,
                        "round": (day.year - year) % 25 == 0})
    out.sort(key=lambda e: (not e["round"], e["year"]))
    return out[:40]


def _done_today(channel_id: str) -> bool:
    since = (datetime.now(timezone.utc) - timedelta(hours=20)).isoformat(timespec="seconds")
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        return conn.execute("SELECT 1 FROM topic_queue_auto WHERE channel = ? AND source = 'anniversary' "
                            "AND added_at >= ?", (channel_id, since)).fetchone() is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _pick(channel, day: date, events: list[dict]) -> dict:
    from .genre_topics import _script_json

    listing = "\n".join(f"{i}. {e['year']} ({e['years_ago']} years{', ROUND' if e['round'] else ''}): "
                        f"{e['text']} [articles: {'; '.join(e['pages'])}]" for i, e in enumerate(events))
    raw = _script_json(
        f"Our YouTube channel '{channel.name}' is about: {channel.genre}.\n"
        f"These events happened on {day:%B} {day.day} (from Wikipedia):\n{listing}\n"
        "Pick AT MOST ONE event that fits the channel well and that a general audience finds fascinating "
        "(prefer ROUND anniversaries, famous turning points, discoveries, voyages, empires, maps and borders; "
        "avoid recent politics and events whose main story is victims). If none fits, pick none.\n"
        "Give the exact Wikipedia article title (one from its [articles] list) that tells the story, a curious "
        "Short title (under 70 characters) and a one-line hook that mentions the date.\n"
        'Return ONLY JSON: {"index": int or null, "article": str, "title": str, "hook": str}')
    return raw if isinstance(raw, dict) else {}


def check(channel_ids=None, today: date | None = None) -> list[str]:
    from .channels import load_channels
    from .topic_queue import add_auto

    day = (today or date.today()) + timedelta(days=LEAD_DAYS)
    events: list[dict] | None = None
    messages: list[str] = []
    for channel in load_channels():
        if channel.id not in CHANNELS or (channel_ids and channel.id not in channel_ids):
            continue
        if not channel.token_path.exists() or _done_today(channel.id):
            continue
        try:
            if events is None:
                events = _events(day)
            if not events:
                messages.append(f"[anniversary] no events found for {day:%B %d}")
                break
            pick = _pick(channel, day, events)
            index = pick.get("index")
            if not isinstance(index, int) or not 0 <= index < len(events):
                messages.append(f"[anniversary] {channel.id}: nothing fits for {day:%B %d}")
                continue
            event = events[index]
            article = pick.get("article") if pick.get("article") in event["pages"] else event["pages"][0]
            # The history channel needs the article's exact name; others take the catchy title.
            title = article if channel.id == "pastveil_mysteries" else (pick.get("title") or article)
            hook = (f"ANNIVERSARY: on {day:%B} {day.day}, {event['year']} ({event['years_ago']} years ago): "
                    f"{event['text']} {pick.get('hook', '')}")
            if add_auto(channel.id, title, hook, kind="short", source="anniversary",
                        from_title=f"{event['year']}: {event['text']}"[:200]):
                messages.append(f"[anniversary] {channel.id}: '{title}' for {day:%B %d} "
                                f"({event['years_ago']} years since {event['year']})")
        except Exception as exc:
            messages.append(f"[anniversary] {channel.id}: skipped ({str(exc)[:160]})")
    return messages
