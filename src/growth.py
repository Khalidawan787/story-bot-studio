"""The growth jobs every GitHub run does, in one place.

before (ahead of making videos):
  - breaking: a fresh news story in a channel's niche goes to the front of its line
  - anniversary: a history event 3 days before its anniversary (history channels)
  - repurpose: a new long video gives 2-3 standalone Shorts
  - winners: a Short that beat the channel's usual views earns a long video and a Part 2
after (once the run's uploads are done):
  - winners.link_pending: Short <-> long "Full story" links once the long video is public
  - series: new public videos go into themed playlists
  - ab_thumbnails.tick: swap / decide running thumbnail tests
  - comment_replies: a first comment on new videos, short replies to viewers
  - community: one Community post draft a day per channel (Telegram)
  - retention: what the audience retention curves teach the scripts (every 3 days)
  - monetization: progress to the YouTube Partner Program (every 6 hours)
  - weekly: the Monday strategy report on Telegram
Every job is on its own: one failing never stops the others.

GROWTH=off (a repository variable on GitHub, or .env) skips every job; a
channel with "growth": false in channels.json is left out of them.
"""
from __future__ import annotations

import os
import traceback
from contextlib import contextmanager


def _job(name: str, fn) -> list[str]:
    try:
        return [str(m) for m in (fn() or [])]
    except Exception as exc:
        traceback.print_exc()
        return [f"[{name}] failed: {str(exc)[:200]}"]


def growth_enabled() -> bool:
    """False when GROWTH is off / false / 0 / no (unset or empty = on)."""
    return (os.getenv("GROWTH") or "on").strip().lower() not in ("off", "false", "0", "no")


@contextmanager
def _growth_channels_only():
    """While the jobs run, load_channels() lists only channels with growth on.

    Every job reads its channels with `from .channels import load_channels`
    at call time, so swapping the function here reaches all of them;
    get_channel still finds every channel (an old A/B test or winner of a
    channel switched off later must not crash its job).
    """
    from . import channels as channel_mod

    original_load, original_get = channel_mod.load_channels, channel_mod.get_channel
    if all(getattr(c, "growth", True) for c in original_load()):
        yield
        return

    def load_growth_channels():
        return [c for c in original_load() if getattr(c, "growth", True)]

    def get_any_channel(channel_id):
        for channel in original_load():
            if channel.id == channel_id:
                return channel
        raise KeyError(f"No channel with id '{channel_id}'")

    channel_mod.load_channels, channel_mod.get_channel = load_growth_channels, get_any_channel
    try:
        yield
    finally:
        channel_mod.load_channels, channel_mod.get_channel = original_load, original_get


def before() -> list[str]:
    if not growth_enabled():
        return ["[growth] off (GROWTH=off): no growth jobs before the videos"]
    with _growth_channels_only():
        return _before()


def after() -> list[str]:
    if not growth_enabled():
        return ["[growth] off (GROWTH=off): no growth jobs after the uploads"]
    with _growth_channels_only():
        return _after()


def _before() -> list[str]:
    from . import anniversaries, breaking, repurpose, winners

    return (_job("breaking", breaking.check) + _job("anniversary", anniversaries.check)
            + _job("winners", winners.find_winners) + _job("repurpose", repurpose.make_shorts))


def _after() -> list[str]:
    from . import community, monetization, repurpose, retention, series, weekly, winners

    notes = (_job("winners", winners.link_pending) + _job("repurpose", repurpose.link_pending)
             + _job("series", series.assign_new))
    try:
        from . import ab_thumbnails

        notes += _job("ab", ab_thumbnails.tick)
    except ImportError:
        pass
    try:
        from . import comment_replies

        notes += _job("comments", comment_replies.run)
    except ImportError:
        pass
    notes += _job("community", community.make_today)
    notes += _job("retention", retention.run)
    from . import learning

    notes += _job("learning", learning.run)
    notes += _job("monetization", _monetization_if_due)
    notes += _job("weekly", weekly.send_if_due)
    notes += _job("policy", _policy_audit_if_due)
    return notes


def _monetization_if_due() -> list[str]:
    """status() refreshes only when the saved numbers are over 6 hours old."""
    from .channels import load_channels
    from .monetization import status

    out = []
    for channel in load_channels():
        if getattr(channel, "builtin", False) or not channel.token_path.exists():
            continue
        s = status(channel)
        if s.get("error"):
            out.append(f"[monetization] {channel.id}: {s['error']}")
        else:
            full = s["progress"]["full"]
            out.append(f"[monetization] {channel.id}: {s.get('subs')} subs, "
                       f"{s.get('hours') if s.get('hours') is not None else '?'} h, "
                       f"{s.get('shorts_views') if s.get('shorts_views') is not None else '?'} Shorts views "
                       f"(best route {full['route'] or '?'})")
    return out


def _policy_audit_if_due() -> list[str]:
    """The YouTube Partner Program readiness audit (policy_check.py), once a day."""
    import sqlite3
    from datetime import datetime, timedelta, timezone

    from .config import settings
    from .policy_check import audit_all

    try:
        conn = sqlite3.connect(settings.db_path, timeout=30)
        try:
            last = conn.execute("SELECT MAX(created_at) FROM policy_audits").fetchone()[0]
        finally:
            conn.close()
        if last and datetime.now(timezone.utc) - datetime.fromisoformat(str(last).replace("Z", "+00:00")) < timedelta(hours=20):
            return []
    except Exception:
        pass
    out = []
    for channel_id, result in (audit_all(use_ai=True) or {}).items():
        if isinstance(result, dict):
            out.append(f"[policy] {channel_id}: YPP readiness {result.get('score')}/100; "
                       + "; ".join(str(f) for f in (result.get("fixes") or [])[:2])[:200])
    return out
