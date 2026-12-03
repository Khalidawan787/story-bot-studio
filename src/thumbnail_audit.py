"""Daily check: does every new video on every connected YouTube channel show a
custom thumbnail? If not, make one and set it.

How a missing thumbnail is spotted, without spending API quota: YouTube keeps
four public pictures per video, the shown thumbnail (hqdefault) and three
frames it picked itself (hq1, hq2, hq3). Without a custom thumbnail the shown
one IS one of those frames (difference ~0); a custom thumbnail differs from
all three (difference 28+ on a sample of real videos). A private or scheduled
video has no public pictures yet; it is checked once it is public.

Every video of the last few days is looked at, Shorts and long videos, also
ones uploaded by hand. The thumbnail used for a fix is, in order: the bot's own
card for that video, a fresh one from its script, or a new one from its title.

    python -m src.cli audit-thumbnails --days 7
"""
from __future__ import annotations

import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import settings

AUTO_FRAME_LIMIT = 8.0       # mean grey difference below this = YouTube's own frame
REFIX_AFTER = timedelta(hours=12)   # YouTube's picture cache can lag behind a fresh set
MAX_TRIES = 5
MAX_FIXES_PER_CHANNEL = 10   # stay well inside YouTube's daily thumbnail allowance


# ------------------------------------------------------------------ detection

def _picture(video_id: str, name: str):
    import cv2
    import numpy as np

    request = urllib.request.Request(f"https://i.ytimg.com/vi/{video_id}/{name}.jpg",
                                     headers={"User-Agent": "Mozilla/5.0 story-bot-studio"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = response.read()
    except urllib.error.HTTPError:
        return None
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
    return None if image is None else cv2.resize(image, (48, 36), interpolation=cv2.INTER_AREA).astype(float)


def shorts_card_shown(video_id: str) -> bool | None:
    """Does the Shorts shelf have the custom thumbnail? None when it cannot be told.

    The Shorts lists do not use hqdefault but sardefault.jpg, YouTube's own
    copy of the custom thumbnail for Shorts. A thumbnail set within the first
    minutes of an upload can land on hqdefault but never make that copy, and the
    shelf then shows a video frame. Setting the thumbnail again makes it."""
    request = urllib.request.Request(f"https://i.ytimg.com/vi/{video_id}/sardefault.jpg",
                                     headers={"User-Agent": "Mozilla/5.0 story-bot-studio"})
    try:
        with urllib.request.urlopen(request, timeout=20):
            return True
    except urllib.error.HTTPError as exc:
        return False if exc.code == 404 else None
    except Exception:
        return None


def thumbnail_state(video_id: str) -> str:
    """'custom', 'missing' (YouTube shows one of its own frames) or 'unknown' (not public yet)."""
    shown = _picture(video_id, "hqdefault")
    if shown is None:
        return "unknown"
    differences = []
    for name in ("hq1", "hq2", "hq3"):
        frame = _picture(video_id, name)
        if frame is not None:
            differences.append(float(abs(shown - frame).mean()))
    if not differences:
        return "unknown"
    return "missing" if min(differences) < AUTO_FRAME_LIMIT else "custom"


# ------------------------------------------------------------------ records

def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS thumbnail_audit (
               video_id TEXT PRIMARY KEY, channel TEXT NOT NULL, title TEXT,
               state TEXT NOT NULL, checked_at TEXT NOT NULL,
               fixed_at TEXT, tries INTEGER NOT NULL DEFAULT 0, note TEXT)"""
    )
    return conn


def _record(video_id: str, channel: str, title: str, state: str, note: str = "",
            fixed: bool = False) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn = _conn()
    try:
        conn.execute(
            """INSERT INTO thumbnail_audit (video_id, channel, title, state, checked_at, fixed_at, tries, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(video_id) DO UPDATE SET
                   title=excluded.title, state=excluded.state, checked_at=excluded.checked_at,
                   note=excluded.note,
                   fixed_at=COALESCE(excluded.fixed_at, thumbnail_audit.fixed_at),
                   tries=thumbnail_audit.tries + excluded.tries""",
            (video_id, channel, title, state, now, now if fixed else None, 1 if fixed else 0, note),
        )
        conn.commit()
    finally:
        conn.close()


def _previous(video_id: str) -> tuple[str | None, int]:
    conn = _conn()
    try:
        row = conn.execute("SELECT fixed_at, tries FROM thumbnail_audit WHERE video_id = ?",
                           (video_id,)).fetchone()
    finally:
        conn.close()
    return (row[0], int(row[1])) if row else (None, 0)


def summary(channel_id: str, days: int = 7) -> dict:
    """Counts for the dashboard: how the last `days` of videos stand."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = _conn()
    try:
        rows = conn.execute(
            """SELECT state, COUNT(*), MAX(checked_at) FROM thumbnail_audit
               WHERE channel = ? AND checked_at >= ? GROUP BY state""",
            (channel_id, since),
        ).fetchall()
        problems = conn.execute(
            """SELECT video_id, title, state, note FROM thumbnail_audit
               WHERE channel = ? AND checked_at >= ? AND state NOT IN ('custom', 'unknown')
               ORDER BY checked_at DESC LIMIT 10""",
            (channel_id, since),
        ).fetchall()
    finally:
        conn.close()
    counts = {state: n for state, n, _ in rows}
    last = max((at for _, _, at in rows), default=None)
    return {"counts": counts, "last": last,
            "problems": [{"video_id": v, "title": t, "state": s, "note": n} for v, t, s, n in problems]}


# ------------------------------------------------------------------ YouTube

def _duration_seconds(value: str) -> int:
    match = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value or "")
    if not match:
        return 0
    d, h, m, s = (int(x or 0) for x in match.groups())
    return ((d * 24 + h) * 60 + m) * 60 + s


# YouTube copies a Short's custom thumbnail to the Shorts lists some time after
# it goes public. Checked 22 minutes after release, the copy was not there yet,
# so a correct map card was replaced by a generic one (Atlas Novera, 2 Dec 2026).
SHELF_SETTLE = timedelta(hours=6)


def _public_for(video: dict) -> timedelta:
    """How long the video has been out (0 when unknown)."""
    try:
        since = datetime.fromisoformat(str(video.get("published") or "").replace("Z", "+00:00"))
    except ValueError:
        return timedelta(0)
    return max(timedelta(0), datetime.now(timezone.utc) - since)


def recent_uploads(channel, days: int) -> list[dict]:
    """This account's videos uploaded in the last `days` (YouTube's own list)."""
    from .youtube_upload import _youtube

    youtube = _youtube(channel.client_secret_path, channel.token_path)
    mine = youtube.channels().list(part="contentDetails", mine=True).execute()
    items = mine.get("items") or []
    if not items:
        return []
    uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    since = datetime.now(timezone.utc) - timedelta(days=days)
    ids: list[str] = []
    listed = youtube.playlistItems().list(part="contentDetails,snippet", playlistId=uploads,
                                          maxResults=50).execute()
    for item in listed.get("items", []):
        added = datetime.fromisoformat(item["snippet"]["publishedAt"].replace("Z", "+00:00"))
        if added >= since:
            ids.append(item["contentDetails"]["videoId"])
    if not ids:
        return []
    details = youtube.videos().list(part="snippet,status,contentDetails", id=",".join(ids)).execute()
    return [{
        "id": video["id"],
        "title": video["snippet"].get("title", ""),
        "privacy": video["status"].get("privacyStatus", ""),
        "publish_at": video["status"].get("publishAt"),
        # Upload time, or once a scheduled video is out, the moment it went public.
        "published": video["snippet"].get("publishedAt", ""),
        "short": _duration_seconds(video["contentDetails"].get("duration", "")) <= 180,
    } for video in details.get("items", [])]


# ------------------------------------------------------------------ fixing

def _bot_row(video_id: str):
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            """SELECT id, topic, thumbnail_path, video_path, status, publish_at,
                      COALESCE(content_type, 'short') AS content_type
               FROM videos WHERE video_url LIKE ? ORDER BY id DESC LIMIT 1""",
            (f"%{video_id}%",),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


def _title_lesson(title: str, channel):
    from .models import Lesson, Scene

    key = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")[:60] or "video"
    return Lesson(topic_key=key, title=title, category=str(channel.genre).title(), intro="", outro="",
                  scenes=[Scene(label=title[:30], line=title, image="", image_prompt=title)])


def thumbnail_for(channel, video: dict) -> Path:
    """A checked 1280x720 thumbnail for this video, made if necessary."""
    from .lessons import load_lesson_for
    from .thumbnail_check import ThumbnailNotReady, check_thumbnail
    from .thumbnails import create_thumbnail

    try:
        from .ab_thumbnails import active_test_card

        testing = active_test_card(video["id"])
        if testing is not None:
            return testing  # a thumbnail A/B test decides which card is up
    except Exception:
        pass
    content_type = "short" if video.get("short") else "long"
    row = _bot_row(video["id"])
    if row is not None:
        own = Path(str(row["thumbnail_path"] or ""))
        if not own.is_file():
            try:
                from . import github_artifacts

                github_artifacts.restore_run_files(own.parent)
            except Exception:
                pass
        from .style_match import style_ok

        if own.is_file() and check_thumbnail(own).ok and style_ok(own, channel)[0]:
            return own
        content_type = row["content_type"] or content_type
    # The card stored at upload time (the run's files are gone on GitHub),
    # only when it was made for this same channel.
    from .thumbnail_memory import card_for

    stored = card_for(video["id"], channel)
    if stored is not None:
        from PIL import Image

        with Image.open(stored) as card:
            portrait = card.height > card.width
        if portrait != bool(video.get("short")):
            stored = None  # a 16:9 card on a Short (or the reverse) is never set
    if stored is not None and check_thumbnail(stored).ok:
        from .style_match import style_ok

        if style_ok(stored, channel)[0]:
            return stored
    out = settings.root / "runs" / "thumbnail_audit" / f"{video['id']}.jpg"
    out.parent.mkdir(parents=True, exist_ok=True)
    lesson = None
    if row is not None:
        try:
            lesson = load_lesson_for(channel, row["topic"])
        except Exception:
            lesson = None
    lesson = lesson or _title_lesson(video["title"], channel)
    made = Path(create_thumbnail(lesson, None, out, channel, content_type))
    check = check_thumbnail(made)
    if not check.ok:
        raise ThumbnailNotReady(check.summary)
    from .style_match import style_ok

    styled, problem = style_ok(made, channel)
    if not styled:
        raise ThumbnailNotReady(problem)
    return made


def _own_card_off_style(channel, video_id: str) -> str:
    """Why the bot's own card for a video is not in the channel's style ('' = fine or unknown)."""
    from .style_match import DESIGNED_STYLES, style_ok

    if str(getattr(channel, "thumbnail_style", "") or "") not in DESIGNED_STYLES:
        return ""
    try:
        from .ab_thumbnails import active_test_card

        if active_test_card(video_id) is not None:
            return ""
    except Exception:
        pass
    row = _bot_row(video_id)
    if row is None:
        return ""
    own = Path(str(row["thumbnail_path"] or ""))
    if not own.is_file():
        try:
            from . import github_artifacts

            github_artifacts.restore_run_files(own.parent)
        except Exception:
            return ""
    if not own.is_file():
        return ""
    return style_ok(own, channel)[1]


def _release_pending(video: dict) -> bool:
    """A bot video that sits private only because its release was refused."""
    if video.get("privacy") != "private" or video.get("publish_at"):
        return False
    row = _bot_row(video["id"])
    return bool(row is not None and row["status"] in ("uploaded", "scheduled", "thumbnail_pending") and row["publish_at"])


def _release_held(channel, video: dict) -> str | None:
    """Release a bot video left private because its release was refused. None = nothing to do."""
    if video.get("privacy") != "private" or video.get("publish_at"):
        return None
    row = _bot_row(video["id"])
    if row is None or row["status"] not in ("uploaded", "scheduled", "thumbnail_pending") or not row["publish_at"]:
        return None  # not held by the bot: a video you made private yourself stays private
    from .youtube_upload import can_manage, release_video

    if not can_manage(channel.token_path):
        return "held private; reconnect the channel on the dashboard so the bot may release it"
    when = release_video(f"https://www.youtube.com/watch?v={video['id']}", channel, row["publish_at"])
    from .db import mark_scheduled, mark_uploaded

    url = f"https://www.youtube.com/watch?v={video['id']}"
    if when is not None:
        mark_scheduled(int(row["id"]), url, when.isoformat())
        return f"released: scheduled for {when.isoformat()}"
    mark_uploaded(int(row["id"]), url)
    return "released: public now"


def audit(days: int = 7, fix: bool = True, channel_id: str | None = None) -> list[str]:
    """Check every connected channel's recent videos; set a thumbnail where one is missing."""
    from .channels import load_channels
    from .pending_uploads import (
        disable_thumbnail_upload, enable_thumbnail_upload, thumbnail_permission_denied,
        thumbnail_upload_allowed,
    )
    from .youtube_accounts import channel_for_account, connected_accounts
    from .youtube_upload import set_thumbnail

    messages: list[str] = []
    now = datetime.now(timezone.utc)
    for base in load_channels():
        if channel_id and base.id != channel_id:
            continue
        for account in connected_accounts(base.id):
            channel = channel_for_account(base.id, account.id)
            tag = f"[{base.id}/{account.id}]"
            try:
                videos = recent_uploads(channel, days)
            except Exception as exc:
                messages.append(f"{tag} could not list the channel's videos: {exc}")
                continue
            fixes, counts = 0, {"custom": 0, "missing": 0, "unknown": 0, "fixed": 0, "restyled": 0}
            for video in videos:
                state = thumbnail_state(video["id"])
                kind = "Short" if video["short"] else "long"
                label = f"{tag} {video['id']} ({kind}) '{video['title'][:50]}'"
                if (state == "custom" and video["short"] and video.get("privacy") == "public"
                        and _public_for(video) >= SHELF_SETTLE
                        and shorts_card_shown(video["id"]) is False):
                    # Custom thumbnail on the video, but the Shorts lists show a frame.
                    messages.append(f"{label}: the Shorts lists show a frame instead of the thumbnail; setting it again")
                    state = "missing"
                if state == "unknown":
                    # A held video gets a card in the channel's style before it goes out.
                    fixed_at, _ = _previous(video["id"])
                    off = "" if fixed_at else _own_card_off_style(channel, video["id"])
                    if (off and fix and _release_pending(video) and thumbnail_upload_allowed(base.id)
                            and fixes < MAX_FIXES_PER_CHANNEL):
                        try:
                            path = thumbnail_for(channel, video)
                            set_thumbnail(video["id"], path, attempts=2, client_secret_file=channel.client_secret_path,
                                          token_file=channel.token_path)
                            fixes += 1
                            counts["restyled"] += 1
                            _record(video["id"], base.id, video["title"], "fixed", f"restyled: {off[:200]}", fixed=True)
                            messages.append(f"{label}: thumbnail was not in the channel's style, replaced before release")
                        except Exception as exc:
                            messages.append(f"{label}: restyle FAILED, not released: {str(exc)[:160]}")
                            _record(video["id"], base.id, video["title"], "unknown", "held: restyle failed")
                            continue
                    try:
                        note = _release_held(channel, video)
                    except Exception as exc:
                        note = f"release FAILED: {str(exc)[:140]}"
                    if note:
                        messages.append(f"{label}: {note}")
                if state == "custom":
                    fixed_at, _ = _previous(video["id"])
                    off = "" if fixed_at else _own_card_off_style(channel, video["id"])
                    if off and fix and thumbnail_upload_allowed(base.id) and fixes < MAX_FIXES_PER_CHANNEL:
                        # A card from before the style (or a plain fallback): put the styled one on.
                        try:
                            path = thumbnail_for(channel, video)
                            set_thumbnail(video["id"], path, attempts=2, client_secret_file=channel.client_secret_path,
                                          token_file=channel.token_path)
                            fixes += 1
                            counts["restyled"] += 1
                            _record(video["id"], base.id, video["title"], "fixed", f"restyled: {off[:200]}", fixed=True)
                            messages.append(f"{label}: thumbnail was not in the channel's style, replaced")
                            continue
                        except Exception as exc:
                            messages.append(f"{label}: restyle FAILED: {str(exc)[:160]}")
                if state != "missing":
                    counts[state] += 1
                    _record(video["id"], base.id, video["title"], state,
                            "not public yet" if state == "unknown" else "")
                    continue
                counts["missing"] += 1
                fixed_at, tries = _previous(video["id"])
                if fixed_at and now - datetime.fromisoformat(fixed_at) < REFIX_AFTER:
                    _record(video["id"], base.id, video["title"], "fix_waiting",
                            "set recently; waiting for YouTube to show it")
                    messages.append(f"{label}: thumbnail set recently, waiting for YouTube to show it")
                    continue
                if not fix or tries >= MAX_TRIES or fixes >= MAX_FIXES_PER_CHANNEL:
                    why = ("check only" if not fix else
                           f"gave up after {tries} tries" if tries >= MAX_TRIES else "today's fix limit reached")
                    _record(video["id"], base.id, video["title"], "missing", why)
                    messages.append(f"{label}: NO custom thumbnail ({why})")
                    continue
                if not thumbnail_upload_allowed(base.id):
                    _record(video["id"], base.id, video["title"], "missing",
                            "channel not verified for custom thumbnails (youtube.com/verify)")
                    messages.append(f"{label}: NO custom thumbnail; verify the channel at youtube.com/verify")
                    continue
                try:
                    path = thumbnail_for(channel, video)
                    set_thumbnail(video["id"], path, attempts=2, client_secret_file=channel.client_secret_path,
                                  token_file=channel.token_path)
                except Exception as exc:
                    error = str(exc)
                    _record(video["id"], base.id, video["title"], "fix_failed", error[:300])
                    messages.append(f"{label}: fix FAILED: {error[:160]}")
                    if thumbnail_permission_denied(error):
                        disable_thumbnail_upload(base.id)
                        break
                    if "uploadratelimitexceeded" in error.lower() or "too many thumbnails" in error.lower():
                        break
                    continue
                fixes += 1
                counts["fixed"] += 1
                _record(video["id"], base.id, video["title"], "fixed", f"set from {path.name}", fixed=True)
                messages.append(f"{label}: thumbnail was missing, set it now")
                row = _bot_row(video["id"])
                if row is not None and row["status"] == "thumbnail_pending":
                    from .db import mark_uploaded

                    mark_uploaded(int(row["id"]), f"https://www.youtube.com/watch?v={video['id']}")
                if not thumbnail_upload_allowed(base.id):
                    enable_thumbnail_upload(base.id)
            messages.append(
                f"{tag} checked {len(videos)} video(s) from the last {days} days: "
                f"{counts['custom']} with thumbnail, {counts['fixed']} fixed now, "
                f"{counts['restyled']} put in the channel's style, "
                f"{counts['missing'] - counts['fixed']} still missing, {counts['unknown']} not public yet"
            )
    return messages
