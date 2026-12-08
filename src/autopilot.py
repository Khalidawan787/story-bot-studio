"""Autopilot: the SEO Expert and the Thumbnail Studio work on every channel by themselves.

Once a day per channel (the daily GitHub run calls `python -m src.cli autopilot`;
the dashboard has a "Run autopilot now" button):

  SEO         up to SEO_PER_DAY videos that are at least MIN_AGE_DAYS old, are
              doing worse than the channel's usual video (views per day), and
              were not changed in the last COOLDOWN_DAYS: new title, tags and
              description from the SEO Expert, applied on YouTube
  thumbnails  up to THUMBS_PER_DAY such videos get a new card in the channel's
              style, checked and set on YouTube
  cleanup     up to CLEANUPS_PER_DAY descriptions that still carry the old stock
              filler sentences of their scripts get those sentences removed
              (no AI; credits and source lines stay)
  measure     changes that are 7 days old are measured (before/after)

Every change goes into seo_changes, so the SEO Expert tab shows whether it
helped. Switch off with AUTOPILOT=off in .env, or per part with
AUTOPILOT_SEO=off / AUTOPILOT_THUMBNAILS=off; AUTOPILOT_SKIP=channel_a,channel_b
leaves those channels alone.
"""
from __future__ import annotations

import os
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone

from .config import settings

SEO_PER_DAY = 2
CLEANUPS_PER_DAY = 10   # descriptions cleared of the old stock filler sentences
THUMBS_PER_DAY = 1
MIN_AGE_DAYS = 3
COOLDOWN_DAYS = 30


# Uploads scoring this much on seo_scorecard are not rewritten by autopilot.
SEO_GOOD_SCORE = 90


def _on(name: str) -> bool:
    return (os.getenv(name) or "on").strip().lower() not in ("off", "false", "0", "no")


def enabled(channel) -> dict:
    """Which parts run on this channel.

    AUTOPILOT unset / empty / on / all = everything (as before); off = nothing;
    "seo" or "thumbnails" = only that part (the studio bot's opt-in values).
    """
    skip = {c.strip() for c in os.getenv("AUTOPILOT_SKIP", "").split(",") if c.strip()}
    mode = (os.getenv("AUTOPILOT") or "on").strip().lower()
    base = _on("AUTOPILOT") and channel.id not in skip
    return {"seo": base and mode != "thumbnails" and _on("AUTOPILOT_SEO"),
            "thumbnails": base and mode != "seo" and _on("AUTOPILOT_THUMBNAILS")}


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS autopilot_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, day TEXT, kind TEXT,
        video_id TEXT, title TEXT, result TEXT, at TEXT)""")
    return conn


def _log(channel_id: str, kind: str, video_id: str, title: str, result: str) -> None:
    now = datetime.now(timezone.utc)
    conn = _conn()
    try:
        conn.execute("INSERT INTO autopilot_log (channel, day, kind, video_id, title, result, at) VALUES (?,?,?,?,?,?,?)",
                     (channel_id, now.date().isoformat(), kind, video_id, title[:120], result[:300],
                      now.isoformat(timespec="seconds")))
        conn.commit()
    finally:
        conn.close()


def _done_today(channel_id: str, kind: str) -> int:
    conn = _conn()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM autopilot_log WHERE channel = ? AND kind = ? AND day = ?",
                                (channel_id, kind, datetime.now(timezone.utc).date().isoformat())).fetchone()[0])
    finally:
        conn.close()


def recent_log(channel_id: str, limit: int = 30) -> list[dict]:
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM autopilot_log WHERE channel = ? ORDER BY id DESC LIMIT ?", (channel_id, limit))]
    finally:
        conn.close()


def _recently_changed(channel_id: str, field: str) -> set[str]:
    from .seo_data import changes

    # Any change counts, not only one of the same kind: a new thumbnail the
    # day after a new title (it happened) leaves neither one measurable.
    since = (datetime.now(timezone.utc) - timedelta(days=COOLDOWN_DAYS)).isoformat()
    return {c["video_id"] for c in changes(channel_id, 500) if c["applied_at"] >= since}


def candidates(channel, videos: list[dict], field: str) -> list[dict]:
    """Public videos old enough to judge, below the channel's usual pace, weakest first."""
    now = datetime.now(timezone.utc)
    rows = []
    for v in videos:
        if v.get("privacy") != "public" or not v.get("published"):
            continue
        age = (now - datetime.fromisoformat(v["published"].replace("Z", "+00:00"))).total_seconds() / 86400
        if age < MIN_AGE_DAYS:
            continue
        rows.append((v["views"] / max(age, 1.0), v))
    if not rows:
        return []
    usual = statistics.median(r[0] for r in rows)
    skip = _recently_changed(channel.id, field)
    weak = [(pace, v) for pace, v in rows if pace <= usual and v["id"] not in skip]
    if field != "title":
        return [v for _pace, v in sorted(weak, key=lambda r: r[0])]
    # Titles: the SEO Expert's measured scorecard picks the order. The lowest
    # score goes first (most points to win back), the slowest pace breaks ties,
    # and a video that already scores SEO_GOOD_SCORE or more is left alone: a
    # rewrite there has nothing measurable to fix.
    scored = []
    try:
        from .seo_scorecard import check_video, repeated_paragraphs

        repeated = repeated_paragraphs(videos)
        for pace, v in weak:
            card = check_video(v, channel, repeated=repeated)
            v["seo_score"] = card["score"]
            v["seo_fails"] = [f["check"] for f in card["fails"]]
            if card["score"] < SEO_GOOD_SCORE:
                scored.append((card["score"], pace, v))
    except Exception as exc:
        print(f"[autopilot] {channel.id}: scorecard unavailable, ranking by pace only ({exc})")
        return [v for _pace, v in sorted(weak, key=lambda r: r[0])]
    return [v for _score, _pace, v in sorted(scored, key=lambda r: (r[0], r[1]))]


def run_channel(channel) -> list[str]:
    from . import ai_studio
    from .seo_data import record_change

    switch = enabled(channel)
    if not (switch["seo"] or switch["thumbnails"]):
        return [f"[autopilot] {channel.id}: off"]
    notes = []
    try:
        measured = ai_studio.measure_changes(channel)
        if measured:
            notes.append(f"[autopilot] {channel.id}: measured {measured} change(s) from a week ago")
    except Exception as exc:
        notes.append(f"[autopilot] {channel.id}: measuring failed: {exc}")
    try:
        videos = ai_studio.our_videos(channel, 50)
    except Exception as exc:
        return notes + [f"[autopilot] {channel.id}: could not read the channel's videos: {exc}"]

    if switch["seo"]:
        from .lessons import _strip_filler
        from .bot_api import update_video_seo
        from .video_qa import TEMPLATE_PHRASES

        room = CLEANUPS_PER_DAY - _done_today(channel.id, "cleanup")
        dirty = [v for v in videos if any(p in v["description"].lower() for p in TEMPLATE_PHRASES)]
        for video in dirty[:max(0, room)]:
            try:
                clean = "\n".join(_strip_filler(line) if any(p in line.lower() for p in TEMPLATE_PHRASES) else line
                                  for line in video["description"].splitlines())
                update_video_seo(channel, video["id"], description=clean)
                _log(channel.id, "cleanup", video["id"], video["title"],
                     f"filler removed from the description ({len(video['description'])} -> {len(clean)} chars)")
            except Exception as exc:
                _log(channel.id, "cleanup", video["id"], video["title"], f"skipped: {str(exc)[:200]}")
        if dirty:
            notes.append(f"[autopilot] {channel.id}: {min(len(dirty), max(0, room))} of {len(dirty)} "
                         "descriptions cleared of filler sentences")
        room = SEO_PER_DAY - _done_today(channel.id, "seo")
        for video in candidates(channel, videos, "title")[:max(0, room)]:
            try:
                result = ai_studio.seo_for_video(channel, video["id"])
                if result.get("warnings") or not result.get("titles"):
                    raise ValueError(f"the suggestion did not pass its checks {result.get('warnings')}")
                # The measured checks (seo_scorecard.py) decide too: a rewrite goes
                # up only when it scores higher and its title names the subject and
                # makes no unproven claim.
                checks = result.get("checks") or {}
                if checks.get("after") is not None and checks["after"] <= int(checks.get("before") or 0):
                    raise ValueError(f"the rewrite does not score higher ({checks.get('before')} -> {checks['after']})")
                blocking = [f for f in checks.get("still_failing") or []
                            if f.startswith(("title_subject", "title_claims"))]
                if blocking:
                    raise ValueError(f"the rewritten title still fails: {blocking[0][:150]}")
                title = result["titles"][result.get("best", 0)]
                changed = ai_studio.apply_seo(channel, video["id"], title, result["description"], result["tags"])
                _log(channel.id, "seo", video["id"], video["title"],
                     f"applied {', '.join(changed)} (SEO score {checks.get('before')} -> {checks.get('after')}): {title}")
                notes.append(f"[autopilot] {channel.id}: SEO on '{video['title'][:50]}' -> '{title}'")
            except Exception as exc:
                _log(channel.id, "seo", video["id"], video["title"], f"skipped: {str(exc)[:200]}")
                notes.append(f"[autopilot] {channel.id}: SEO skipped on {video['id']}: {str(exc)[:150]}")

    if switch["seo"]:
        # The SEO Expert picks the topics too: a fresh audit once a week, and its
        # best unused topic goes into the line of next videos every day (no
        # clicking); the next daily run makes it. At most 3 of its picks wait.
        try:
            audits = ai_studio.latest(channel.id, "seo_audit")
            stale = not audits or (datetime.now(timezone.utc) - datetime.fromisoformat(
                audits[0]["created_at"])).days >= 7
            if stale:
                ai_studio.seo_audit(channel)
                audits = ai_studio.latest(channel.id, "seo_audit")
                notes.append(f"[autopilot] {channel.id}: weekly SEO audit done")
            from . import topic_queue

            if audits and _done_today(channel.id, "topic") == 0 and topic_queue.waiting_count(channel.id, "seo") < 3:
                used = {r["title"] for r in recent_log(channel.id, 500) if r["kind"] == "topic"}
                topic = next((t for t in audits[0]["result"].get("topics") or [] if t.get("title") not in used), None)
                if topic:
                    topic_queue.add_auto(channel.id, topic["title"], topic.get("hook", ""), source="seo")
                    _log(channel.id, "topic", "", topic["title"],
                         f"put in the line of next videos (hook: {topic.get('hook', '')[:120]})")
                    notes.append(f"[autopilot] {channel.id}: SEO topic in the line -> {topic['title']}")
        except Exception as exc:
            notes.append(f"[autopilot] {channel.id}: SEO topics skipped: {str(exc)[:150]}")

    if switch["thumbnails"] and getattr(channel, "thumbnail_style", "") in ai_studio.EDITABLE:
        from .pending_uploads import thumbnail_upload_allowed

        # First the health check: a frame, a Shorts-shelf frame or someone
        # else's card on a video is fixed before anything is redesigned.
        if thumbnail_upload_allowed(channel.id):
            try:
                counts = ai_studio.check_thumbnails(channel)
                fixed = ai_studio.fix_all_thumbnails(channel, limit=3)
                for note in fixed:
                    _log(channel.id, "thumb_fix", "", note[:60], note)
                if fixed:
                    notes.append(f"[autopilot] {channel.id}: thumbnail check {counts}; fixed {len(fixed)}")
            except Exception as exc:
                notes.append(f"[autopilot] {channel.id}: thumbnail check failed: {exc}")
        room = THUMBS_PER_DAY - _done_today(channel.id, "thumbnail")
        if not thumbnail_upload_allowed(channel.id):
            room = 0
        for video in candidates(channel, videos, "thumbnail")[:max(0, room)]:
            try:
                made = ai_studio.design_variants(channel, video["id"], 1, "make it clearer and more curious than the current one")
                card = next((m for m in made if m["check"] == "ok"), None)
                if card is None:
                    raise ValueError("the new card did not pass the thumbnail check")
                ai_studio.set_on_youtube(channel, video["id"], card["file"])
                record_change(channel, video["id"], ["thumbnail"], video["title"], video["title"],
                              video["views"], video["published"])
                _log(channel.id, "thumbnail", video["id"], video["title"], f"new card set: {card['file']}")
                notes.append(f"[autopilot] {channel.id}: new thumbnail on '{video['title'][:50]}'")
            except Exception as exc:
                _log(channel.id, "thumbnail", video["id"], video["title"], f"skipped: {str(exc)[:200]}")
                notes.append(f"[autopilot] {channel.id}: thumbnail skipped on {video['id']}: {str(exc)[:150]}")
    return notes or [f"[autopilot] {channel.id}: nothing to do today"]


def run_all() -> list[str]:
    from .channels import load_channels

    notes = []
    for channel in load_channels():
        if not channel.token_path.exists():
            continue
        notes += run_channel(channel)
    try:
        from .notifier import notify

        notify(daily_report(notes))
    except Exception as exc:
        print(f"[autopilot] daily SEO report not sent ({exc})")
    return notes


def daily_report(notes: list[str]) -> str:
    """The SEO Expert's report of the day (Story Bot Studio, the owner's request
    2026-12-02): per channel the audit score, the two biggest reasons views are
    low with their fix, and what was done today."""
    from . import ai_studio
    from .channels import load_channels

    parts = ["🔎 SEO Expert: aaj ki report"]
    for channel in load_channels():
        if not channel.token_path.exists():
            continue
        audit = (ai_studio.latest(channel.id, "seo_audit") or [{}])[0]
        result = audit.get("result") or {}
        mine = [n.split(": ", 1)[-1] for n in notes if n.startswith(f"[autopilot] {channel.id}:")]
        lines = [f"\n{channel.name}: score {result.get('score', '?')}/100"]
        for p in [p for p in result.get("problems") or [] if isinstance(p, dict)][:2]:
            lines.append(f"• Masla: {str(p.get('issue', ''))[:140]}\n  Hal: {str(p.get('fix', ''))[:160]}")
        done = [m for m in mine if "nothing to do" not in m and "skipped" not in m and m != "off"]
        lines += [f"✔ {m[:160]}" for m in done[:4]]
        if not result:
            lines.append("• Aaj audit nahi ho saka.")
        parts.append("\n".join(lines))
    parts.append("\nYeh audit har channel ki agli script ko bhi diya jata hai (title, hook, pehle seconds).")
    return "\n".join(parts)[:3900]
