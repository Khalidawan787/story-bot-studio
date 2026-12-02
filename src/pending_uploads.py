from __future__ import annotations

import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from .config import settings
from .channels import default_channel, get_channel
from .db import (
    active_upload_backoff, apply_upload_error_backoff, mark_scheduled,
    mark_thumbnail_pending, mark_upload_failed, mark_uploaded, set_upload_progress,
    mark_daily_upload_pending, youtube_quota_day_start,
)
from .lessons import load_lesson_for
from .schedule import cancel_publish_at, next_publish_at
from .seo import build_metadata
from .youtube_upload import DuplicateTitle, ThumbnailUploadError, set_thumbnail, upload_video


# Serialize cap checks and upload starts across dashboard background jobs.
_UPLOAD_GATE = threading.Lock()


def _channel_for(channel_id, account_id: str | None = None):
    """The channel as one of its connected YouTube accounts sees it.

    Falling back to the plain channel keeps working for rows written before
    multi-account support, and for an account that was removed later.
    """
    try:
        from .youtube_accounts import channel_for_account

        return channel_for_account(channel_id or "kids", account_id)
    except Exception:
        pass
    try:
        return get_channel(channel_id or "kids")
    except Exception:
        return default_channel()


def _row_channel(row):
    try:
        account = row["account"]
    except (IndexError, KeyError):
        account = None
    return _channel_for(row["channel"], account)


def _video_id_from_url(video_url: str) -> str:
    parsed = urlparse(video_url)
    if parsed.hostname and "youtu.be" in parsed.hostname:
        return parsed.path.strip("/")
    values = parse_qs(parsed.query).get("v", [])
    if values:
        return values[0]
    raise ValueError(f"Could not read video id from URL: {video_url}")


def pending_rows(
    limit: int = 20, channel_id: str | None = None,
    content_type: str | None = None,
) -> list[sqlite3.Row]:
    if not settings.db_path.exists():
        return []
    if content_type not in {None, "short", "long"}:
        raise ValueError("content_type must be short, long, or None")
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    try:
        where = ["status IN ('rendered', 'upload_failed', 'thumbnail_pending', 'daily_upload_pending')"]
        params: list[object] = []
        if channel_id:
            where.append("channel = ?")
            params.append(channel_id)
        if content_type:
            where.append("COALESCE(content_type, 'short') = ?")
            params.append(content_type)
        params.append(limit)
        return conn.execute(
            f"""
            SELECT id, topic, video_path, thumbnail_path, video_url, status, error,
                   upload_date, publish_at, channel, COALESCE(account, 'main') AS account,
                   content_type, COALESCE(is_daily, 0) AS is_daily
            FROM videos
            WHERE {' AND '.join(where)}
            ORDER BY id ASC
            LIMIT ?
            """,
            params,
        ).fetchall()
    finally:
        conn.close()


def _thumbnail_rate_limited_today(row: sqlite3.Row) -> bool:
    error = (row["error"] or "").lower()
    limited = (
        "uploadratelimitexceeded" in error
        or "too many thumbnails" in error
        or "quotaexceeded" in error
        or ("exceeded your" in error and "quota" in error)
    )
    if not limited:
        return False
    upload_date = row["upload_date"]
    if not upload_date:
        return False
    try:
        return datetime.fromisoformat(upload_date).date() == datetime.now(timezone.utc).date()
    except Exception:
        return False


def thumbnail_wait_reason(channel_id: str) -> str:
    """Why a new video of this channel must not be uploaded yet, or "".

    The owner's rule (2026-11-04): no video goes public without its thumbnail.
    A thumbnail fails after the upload has already happened, so the safe moment
    to wait is before it: while YouTube's thumbnail limit is hit (a 429 in the
    last 24 hours) or the channel may not set thumbnails, its new videos wait
    as pending and go up once a thumbnail can be set. Works with every login.
    """
    if not thumbnail_upload_allowed(channel_id):
        return "custom thumbnails are not allowed on this channel yet (youtube.com/verify)"
    if not settings.db_path.exists():
        return ""
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    conn = sqlite3.connect(settings.db_path)
    try:
        row = conn.execute(
            """SELECT 1 FROM videos WHERE channel = ? AND COALESCE(upload_date, '') >= ?
                 AND (lower(COALESCE(error, '')) LIKE '%too many thumbnails%'
                      OR lower(COALESCE(error, '')) LIKE '%uploadratelimitexceeded%')
                 AND status = 'thumbnail_pending' LIMIT 1""",
            (channel_id, since),
        ).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        conn.close()
    return "YouTube's thumbnail limit was hit in the last 24 hours" if row else ""


def _quota_day_start() -> datetime:
    """Start of the current YouTube quota day (midnight Pacific)."""
    return youtube_quota_day_start()
def _env_int(key: str) -> int | None:
    raw = os.getenv(key, "").strip()
    if not raw:
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        return None


def _env_suffix(value: str) -> str:
    return str(value).upper().replace("-", "_")


def upload_limit_for_channel(channel_id: str, account_id: str | None = None) -> int:
    """Daily upload cap for one YouTube account of one channel.

    Each connected account gets its own budget, because each is a separate
    YouTube channel. Set a per-account cap with
    YOUTUBE_UPLOAD_DAILY_LIMIT_<CHANNEL>_<ACCOUNT>; without one the channel's
    own limit applies to every account it owns.
    """
    account = str(account_id or "").strip()
    if account and account != "main":
        specific = _env_int(
            f"YOUTUBE_UPLOAD_DAILY_LIMIT_{_env_suffix(channel_id)}_{_env_suffix(account)}"
        )
        if specific is not None:
            return specific
    channel_limit = _env_int(f"YOUTUBE_UPLOAD_DAILY_LIMIT_{_env_suffix(channel_id)}")
    if channel_limit is not None:
        return channel_limit
    return max(0, int(settings.youtube_upload_daily_limit))


def uploads_today_count(channel_id: str | None = None, account_id: str | None = None) -> int:
    """How many videos reached YouTube for one account since quota reset."""
    if not settings.db_path.exists():
        return 0
    # db.connect() runs the schema migrations, so the account column exists even
    # when this is the first thing a fresh process touches.
    from .db import connect as _connect

    conn = _connect()
    try:
        sql = "SELECT COUNT(*) FROM videos WHERE video_url IS NOT NULL AND upload_date >= ?"
        params: list[object] = [_quota_day_start().isoformat()]
        if channel_id:
            sql += " AND channel = ?"
            params.append(channel_id)
        if account_id:
            sql += " AND COALESCE(account, 'main') = ?"
            params.append(account_id)
        row = conn.execute(sql, params).fetchone()
        return int(row[0] or 0)
    finally:
        conn.close()


def daily_upload_cap_reached(channel_id: str, account_id: str | None = None) -> bool:
    limit = upload_limit_for_channel(channel_id, account_id)
    return limit > 0 and uploads_today_count(channel_id, account_id) >= limit


def _file_sha256(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


# Long videos label every scene positionally — "The Beginning", "Part 2" …
# "Part 20" — so two completely different long videos carried byte-identical
# signatures and each new one was blocked as a duplicate of the last. A
# positional label says nothing about content, so the narration line is used
# instead wherever the label is one of these.
_POSITIONAL_LABEL = re.compile(
    r"^(?:part|scene|chapter|step|section)\s*\d+$"
    r"|^(?:the\s+)?(?:beginning|start|intro|introduction|outro|ending|end|conclusion|finale)$"
)

# Below this many distinct scenes an overlap ratio is meaningless: a kids lesson
# with three one-word labels ("red", "blue", "yellow") hits 0.66 by sharing two
# ordinary colour words. Exact-topic and identical-file checks still apply.
_MIN_SIGNATURE_FOR_NEAR_DUPLICATE = 4


def _normalize_signature_text(value: object) -> str:
    text = str(value or "").lower()
    return " ".join("".join(ch if ch.isalnum() else " " for ch in text).split())


def _topic_scene_signature(channel_id: str, topic: str) -> set[str]:
    try:
        lesson = load_lesson_for(_channel_for(channel_id), topic)
    except Exception:
        return set()
    result: set[str] = set()
    for scene in lesson.scenes:
        label = _normalize_signature_text(getattr(scene, "label", ""))
        if not label or _POSITIONAL_LABEL.match(label):
            label = _normalize_signature_text(getattr(scene, "line", ""))
        if label:
            result.add(label)
    return result


def _near_duplicate_signature(left: set[str], right: set[str]) -> bool:
    if not left or not right:
        return False
    if min(len(left), len(right)) < _MIN_SIGNATURE_FOR_NEAR_DUPLICATE:
        return False
    return len(left & right) / min(len(left), len(right)) >= 0.66

def _youtube_url_available(video_url: str, status: str, publish_at: str | None) -> bool | None:
    """Verify a public YouTube URL without consuming Data API quota."""
    if str(status) == "scheduled" and publish_at:
        return True
    from urllib.error import HTTPError, URLError
    from urllib.parse import quote
    from urllib.request import Request, urlopen

    endpoint = "https://www.youtube.com/oembed?format=json&url=" + quote(str(video_url), safe="")
    try:
        request = Request(endpoint, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(request, timeout=10) as response:
            return int(getattr(response, "status", 200)) == 200
    except HTTPError as exc:
        if int(exc.code) in {401, 403, 404}:
            return False
        return None
    except (URLError, TimeoutError, OSError):
        return None


def _existing_copy_is_valid(existing: sqlite3.Row) -> bool:
    available = _youtube_url_available(
        str(existing["video_url"]), str(existing["status"] or ""),
        existing["publish_at"],
    )
    return available is not False

def find_uploaded_duplicate(
    channel_id: str, topic: str, content_type: str, video_path: Path,
    exclude_video_id: int | None = None,
) -> tuple[int, str, str] | None:
    """Return an existing YouTube copy of this topic or exact MP4."""
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            # status and publish_at are read by _existing_copy_is_valid below;
            # leaving them out made every duplicate check raise
            # "IndexError: No item with that key" and fail the upload.
            """SELECT id, topic, video_path, video_url, status, publish_at
               FROM videos
               WHERE channel = ? AND COALESCE(content_type, 'short') = ?
                 AND video_url IS NOT NULL AND status != 'remote_missing'
                 AND id != COALESCE(?, -1)
               ORDER BY id DESC""",
            (channel_id, content_type or "short", exclude_video_id),
        ).fetchall()
    finally:
        conn.close()
    for existing in rows:
        if str(existing["topic"]) == str(topic):
            return int(existing["id"]), str(existing["video_url"]), "same topic"
    current_signature = _topic_scene_signature(channel_id, topic)
    for existing in rows:
        old_signature = _topic_scene_signature(channel_id, str(existing["topic"]))
        if _near_duplicate_signature(current_signature, old_signature) and _existing_copy_is_valid(existing):
            return (
                int(existing["id"]), str(existing["video_url"]),
                "near-duplicate scenes",
            )
    if not video_path.is_file():
        return None
    current_size = video_path.stat().st_size
    current_hash = None
    for existing in rows:
        old_path = Path(existing["video_path"] or "")
        if not old_path.is_file() or old_path.stat().st_size != current_size:
            continue
        if current_hash is None:
            current_hash = _file_sha256(video_path)
        if _file_sha256(old_path) == current_hash and _existing_copy_is_valid(existing):
            return int(existing["id"]), str(existing["video_url"]), "identical MP4"
    return None


def mark_duplicate_blocked(video_id: int, duplicate: tuple[int, str, str]) -> None:
    old_id, old_url, reason = duplicate
    message = f"Duplicate upload blocked ({reason}); existing video #{old_id}: {old_url}"
    conn = sqlite3.connect(settings.db_path)
    try:
        conn.execute(
            """UPDATE videos SET status = 'duplicate_blocked', error = ?,
                      upload_progress = 0, upload_started_at = NULL
               WHERE id = ? AND video_url IS NULL""",
            (message, video_id),
        )
        conn.commit()
    finally:
        conn.close()

def thumbnail_permission_denied(error: str | None) -> bool:
    text = str(error or "").lower()
    return "doesn't have permissions to upload and set custom video thumbnails" in text


_THUMBNAIL_DISABLED_PATH = settings.root / "data" / "thumbnail_disabled_channels.json"


def _thumbnail_disabled_channels() -> set[str]:
    import json
    try:
        raw = json.loads(_THUMBNAIL_DISABLED_PATH.read_text(encoding="utf-8"))
        return {str(item) for item in raw if str(item)}
    except Exception:
        return set()


def disable_thumbnail_upload(channel_id: str) -> None:
    import json
    with _UPLOAD_GATE:
        disabled = _thumbnail_disabled_channels()
        disabled.add(str(channel_id))
        _THUMBNAIL_DISABLED_PATH.parent.mkdir(parents=True, exist_ok=True)
        _THUMBNAIL_DISABLED_PATH.write_text(
            json.dumps(sorted(disabled), indent=2), encoding="utf-8",
        )

_THUMBNAIL_REENABLED_PATH = settings.root / "data" / "thumbnail_reenabled_channels.json"


def _thumbnail_reenabled_at(channel_id: str) -> str | None:
    """When the channel was re-verified, so older refusals stop counting."""
    import json
    try:
        raw = json.loads(_THUMBNAIL_REENABLED_PATH.read_text(encoding="utf-8"))
        value = raw.get(str(channel_id))
        return str(value) if value else None
    except Exception:
        return None


def enable_thumbnail_upload(channel_id: str) -> None:
    """Turn custom thumbnails back on after verifying the channel on YouTube.

    YouTube only allows custom thumbnails on phone-verified channels
    (youtube.com/verify). Once that is done this clears both the disabled flag
    and the historical "no permission" errors that would otherwise keep
    thumbnails off forever.
    """
    import json
    from datetime import datetime, timezone

    with _UPLOAD_GATE:
        disabled = _thumbnail_disabled_channels()
        disabled.discard(str(channel_id))
        _THUMBNAIL_DISABLED_PATH.parent.mkdir(parents=True, exist_ok=True)
        _THUMBNAIL_DISABLED_PATH.write_text(
            json.dumps(sorted(disabled), indent=2), encoding="utf-8",
        )
        try:
            raw = json.loads(_THUMBNAIL_REENABLED_PATH.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raw = {}
        except Exception:
            raw = {}
        raw[str(channel_id)] = datetime.now(timezone.utc).isoformat()
        _THUMBNAIL_REENABLED_PATH.write_text(json.dumps(raw, indent=2), encoding="utf-8")


def thumbnail_upload_allowed(channel_id: str) -> bool:
    """False after YouTube has confirmed that this channel cannot set thumbnails."""
    if str(channel_id) in _thumbnail_disabled_channels():
        return False
    since = _thumbnail_reenabled_at(channel_id)
    conn = sqlite3.connect(settings.db_path)
    try:
        needle = "%doesn't have permissions to upload and set custom video thumbnails%"
        if since:
            row = conn.execute(
                """SELECT 1 FROM videos
                   WHERE channel = ? AND lower(COALESCE(error, '')) LIKE ?
                     AND COALESCE(upload_date, '') > ?
                   LIMIT 1""",
                (channel_id, needle, since),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT 1 FROM videos
                   WHERE channel = ? AND lower(COALESCE(error, '')) LIKE ?
                   LIMIT 1""",
                (channel_id, needle),
            ).fetchone()
        return row is None
    finally:
        conn.close()

def _mark_files_lost(video_id: int) -> None:
    """Take a video whose files are gone for good out of the upload queue."""
    conn = sqlite3.connect(settings.db_path)
    try:
        conn.execute(
            "UPDATE videos SET status = 'files_lost', error = ?, upload_progress = 0 WHERE id = ?",
            ("The video was built but could not be uploaded at the time, and its files were "
             "only kept for a week.", video_id),
        )
        conn.commit()
    finally:
        conn.close()


def _never_written(video_id: int) -> bool:
    """True, and the video leaves the queue, when it is one of the filler videos.

    Before generate_from_prompt refused to work without a script, a failed
    script call still produced a video whose title is the writing instruction
    ("Create a factual, neutral ... explainer about ..."). Those must not reach
    YouTube now that left-over videos can be fetched back and uploaded.
    """
    conn = sqlite3.connect(settings.db_path)
    try:
        found = conn.execute("SELECT title FROM videos WHERE id = ?", (video_id,)).fetchone()
        # Only a title that opens with the instruction: "How to Create a
        # Budget" is a real title.
        if not found or not str(found[0] or "").lower().startswith(("create a ", "write a ")):
            return False
        conn.execute(
            "UPDATE videos SET status = 'quality_failed', error = ? WHERE id = ?",
            ("No script was written for this video, so it is not uploaded.", video_id),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def studio_manual_ids(channel_id: str | None = None) -> set[int]:
    """Videos the owner uploads by hand in YouTube Studio (data/studio_manual.json)."""
    import json

    try:
        data = json.loads((settings.root / "data" / "studio_manual.json").read_text(encoding="utf-8"))
    except Exception:
        return set()
    ids: set[int] = set()
    for key, values in data.items():
        if key.startswith("_") or (channel_id and key != channel_id):
            continue
        ids.update(int(v) for v in values if str(v).isdigit())
    return ids


def _process_row(row: sqlite3.Row, *, bypass_safety_cap: bool = False) -> str:
    video_id = int(row["id"])
    if video_id in studio_manual_ids():
        # The owner uploads this one in YouTube Studio; uploading it here too
        # would put it on the channel twice (copied from the Chronovanta bot).
        with sqlite3.connect(settings.db_path) as conn:
            conn.execute("UPDATE videos SET status = 'studio_manual', error = ? WHERE id = ?",
                         ("Handed to the owner for a YouTube Studio upload; the bot does not upload it.", video_id))
        return f"{video_id}: handed to YouTube Studio (owner uploads it), skipped"
    video_path = Path(row["video_path"])
    thumbnail_path = Path(row["thumbnail_path"])
    channel = _row_channel(row)
    reservation_key = f"video:{video_id}"

    # SAFETY: never auto-open OAuth for a genre channel that has no token yet.
    # (This is what caused crime/love to land on the kids channel.) A genre
    # channel must be deliberately authorized once, to its OWN YouTube channel,
    # via `python -m src.cli authorize --channel <id>` before it can upload.
    if not channel.builtin and not channel.token_path.exists():
        return (f"{video_id}: skipped — '{channel.id}' not authorized. Create its own "
                f"YouTube channel, then run: authorize --channel {channel.id}")

    if row["video_url"] and thumbnail_permission_denied(row["error"]):
        # Kept private until the channel may set thumbnails (owner's rule:
        # never public without one); "Thumbnails Are Verified" re-enables it.
        disable_thumbnail_upload(channel.id)
        if not thumbnail_upload_allowed(channel.id):
            return f"{video_id}: held private; this channel may not set thumbnails yet (youtube.com/verify)"
    backoff = active_upload_backoff(channel.id)
    if backoff:
        reason, retry_after = backoff
        return f"{video_id}: upload paused until {retry_after}: {reason}"

    try:
        if row["status"] == "thumbnail_pending" and _thumbnail_rate_limited_today(row):
            return f"{video_id}: thumbnail rate-limited today, will retry later"
        if not row["video_url"] and _never_written(video_id):
            return f"{video_id}: skipped for good; its script was never written (the title is the instruction)"
        if not row["video_url"] and not (thumbnail_path.exists() and video_path.exists()):
            # On GitHub every run starts with an empty disk, so a video left
            # over from an earlier run has to come back from that run's kept
            # artifact. If the artifact has expired too, the video can never be
            # uploaded: say so once instead of failing on every run for ever.
            from . import github_artifacts

            if github_artifacts.available():
                try:
                    restored = github_artifacts.restore_run_files(video_path.parent)
                except Exception as exc:
                    return f"{video_id}: could not fetch the kept video from GitHub ({exc}); will retry"
                if not (thumbnail_path.exists() and video_path.exists()):
                    _mark_files_lost(video_id)
                    return f"{video_id}: video files are no longer kept; marked as not uploadable"
                print(f"[retry] {video_id}: restored {', '.join(restored)} from the kept artifacts")
        if not thumbnail_path.exists():
            raise FileNotFoundError(f"Thumbnail missing: {thumbnail_path}")

        if row["video_url"]:
            youtube_id = _video_id_from_url(row["video_url"])
            set_thumbnail(youtube_id, thumbnail_path,
                          client_secret_file=channel.client_secret_path,
                          token_file=channel.token_path, channel_id=channel.id)
            # The thumbnail is on: release the held video. Its booked time if
            # still ahead, else the channel's next free release time.
            from .youtube_upload import set_release

            when = None
            if row["publish_at"]:
                booked = datetime.fromisoformat(str(row["publish_at"]))
                booked = booked if booked.tzinfo else booked.replace(tzinfo=timezone.utc)
                if booked > datetime.now(timezone.utc) + timedelta(minutes=15):
                    when = booked
            if when is None:
                cancel_publish_at(reservation_key)
                when = next_publish_at(channel.id, reservation_key=reservation_key,
                                       content_type=row["content_type"] or "short")
            from .youtube_upload import HoldNotAllowed

            try:
                if when is None:
                    # No scheduling: public now.
                    youtube_upload_public(youtube_id, channel)
                    mark_uploaded(video_id, row["video_url"])
                    return f"{video_id}: thumbnail set; video made public"
                set_release(youtube_id, when, channel.made_for_kids,
                            client_secret_file=channel.client_secret_path, token_file=channel.token_path)
            except HoldNotAllowed:
                # The video was never held (old login), so it keeps the time it
                # was uploaded with. Never fall through to a fresh upload.
                if row["publish_at"]:
                    mark_scheduled(video_id, row["video_url"], str(row["publish_at"]))
                else:
                    mark_uploaded(video_id, row["video_url"])
                return f"{video_id}: thumbnail set (the video kept its own release time)"
            mark_scheduled(video_id, row["video_url"], when.isoformat())
            return f"{video_id}: thumbnail set; goes public at {when.isoformat()}"

        if not video_path.exists():
            raise FileNotFoundError(f"Video missing: {video_path}")

        # QA gate (video_qa.py): a blocked video is never uploaded, whatever
        # path asks for it (retry queue, dashboard Upload button). Videos made
        # before the gate have no report and keep the old behaviour.
        from .db import connect
        from .video_qa import blocked_reason

        blocked = blocked_reason(video_id, video_path.parent)
        if blocked:
            conn = connect()
            try:
                conn.execute("UPDATE videos SET status = 'quality_failed', error = ? WHERE id = ?", (blocked, video_id))
                conn.commit()
            finally:
                conn.close()
            cancel_publish_at(reservation_key)
            return f"{video_id}: not uploaded, {blocked}"

        duplicate = find_uploaded_duplicate(
            channel.id, str(row["topic"]), str(row["content_type"] or "short"),
            video_path, exclude_video_id=video_id,
        )
        if duplicate:
            mark_duplicate_blocked(video_id, duplicate)
            return f"{video_id}: duplicate upload blocked; existing video: {duplicate[1]}"
        # Safety cap: stop the unattended queue/retry once today's upload budget
        # is spent, so it never exhausts YouTube's daily quota. The video stays
        # pending and uploads automatically after the quota resets.
        with _UPLOAD_GATE:
            waiting = thumbnail_wait_reason(channel.id)
            if waiting:
                return f"{video_id}: waits so it never goes public without a thumbnail: {waiting}"
            from .thumbnail_check import ThumbnailNotReady, ensure_ready, thumbnail_required

            if thumbnail_required():
                try:
                    thumbnail_path = ensure_ready(thumbnail_path)
                except ThumbnailNotReady as exc:
                    return f"{video_id}: waits, thumbnail not ready: {exc}"
            from .pipeline import style_matched, style_problem

            if style_problem(thumbnail_path, channel):
                # Draw it again (new pictures) before giving up for this run.
                from .thumbnails import create_thumbnail

                lesson = load_lesson_for(channel, row["topic"])
                kind = row["content_type"] or "short"
                thumbnail_path = Path(style_matched(
                    thumbnail_path,
                    lambda name: create_thumbnail(lesson, None, thumbnail_path.parent / name, channel, kind),
                    thumbnail_path.parent, channel))
                waiting = style_problem(thumbnail_path, channel)
                if waiting:
                    return f"{video_id}: waits, {waiting}"
            if not bypass_safety_cap and daily_upload_cap_reached(channel.id, channel.account):
                return (f"{video_id}: {channel.name} app upload cap reached "
                        f"({upload_limit_for_channel(channel.id, channel.account)}/day "
                        "for this YouTube account) "
                        "— resumes after the YouTube quota day resets")

            # Exactly the metadata the QA gate checked (credits, source link,
            # real chapters). Rebuilding it here used to drop the image credits
            # and the Wikipedia source of every video uploaded from the queue.
            # Videos made before the gate are rebuilt as before.
            from .video_qa import load_timings, saved_metadata

            metadata = saved_metadata(video_path.parent) or build_metadata(
                load_lesson_for(channel, row["topic"]), channel,
                content_type=row["content_type"] or "short",
                timings=load_timings(video_path.parent),
            )
            publish_at = next_publish_at(channel.id, reservation_key=reservation_key,
                                         content_type=row["content_type"] or "short")
            if publish_at is not None and publish_at < datetime.now(timezone.utc) + timedelta(minutes=15):
                # The time booked for Facebook and TikTok while YouTube waited has
                # passed; YouTube needs one ahead, so it takes the next free slot.
                cancel_publish_at(reservation_key)
                publish_at = next_publish_at(channel.id, reservation_key=reservation_key,
                                             content_type=row["content_type"] or "short")
            set_upload_progress(video_id, 0)
            video_url = upload_video(
                video_path, thumbnail_path, metadata, channel=channel,
                publish_at=publish_at,
                progress_callback=lambda value: set_upload_progress(video_id, value),
                upload_thumbnail=thumbnail_upload_allowed(channel.id),
            )
            if getattr(channel, "focus_country", ""):
                try:
                    from .playlists import add_to_playlist

                    add_to_playlist(channel, video_url, str(row["topic"] or ""))
                except Exception as exc:
                    print(f"[playlist] skipped ({exc})")
        if publish_at is not None:
            mark_scheduled(video_id, video_url, publish_at.isoformat())
            return f"{video_id}: scheduled for {publish_at.isoformat()} {video_url}"
        mark_uploaded(video_id, video_url)
        return f"{video_id}: uploaded {video_url}"
    except DuplicateTitle as exc:
        # Not retried: the channel already has this title (growth guard 12).
        cancel_publish_at(reservation_key)
        from .db import connect

        conn = connect()
        try:
            conn.execute("UPDATE videos SET status = 'duplicate_blocked', error = ? WHERE id = ?", (str(exc), video_id))
            conn.commit()
        finally:
            conn.close()
        return f"{video_id}: not uploaded, {exc}"
    except ThumbnailUploadError as exc:
        apply_upload_error_backoff(channel.id, str(exc))
        mark_thumbnail_pending(video_id, exc.video_url, str(exc))
        return f"{video_id}: video uploaded but thumbnail failed: {exc.video_url}"
    except Exception as exc:
        cancel_publish_at(reservation_key)
        apply_upload_error_backoff(channel.id, str(exc))
        if bool(row["is_daily"]):
            mark_daily_upload_pending(video_id, str(exc))
        else:
            mark_upload_failed(video_id, str(exc))
        return f"{video_id}: failed {exc}"


def youtube_upload_public(youtube_id: str, channel) -> None:
    from .youtube_upload import _youtube

    _youtube(channel.client_secret_path, channel.token_path).videos().update(
        part="status", body={"id": youtube_id, "status": {
            "privacyStatus": "public", "selfDeclaredMadeForKids": bool(channel.made_for_kids)}},
    ).execute()


def retry_pending_uploads(
    limit: int = 20, channel_id: str | None = None, content_type: str | None = None,
) -> list[str]:
    return [
        _process_row(row)
        for row in pending_rows(limit, channel_id=channel_id, content_type=content_type)
    ]


def daily_pending_rows(limit: int = 20) -> list[sqlite3.Row]:
    if not settings.db_path.exists():
        return []
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            """SELECT id, topic, video_path, thumbnail_path, video_url, status, error,
                      upload_date, publish_at, channel, COALESCE(account, 'main') AS account,
                      content_type, COALESCE(is_daily, 0) AS is_daily
               FROM videos
               WHERE COALESCE(is_daily, 0) = 1
                 AND status IN ('daily_upload_pending', 'thumbnail_pending')
                 AND hidden_at IS NULL
               ORDER BY created_at ASC, id ASC LIMIT ?""",
            (limit,),
        ).fetchall()
    finally:
        conn.close()


def has_daily_pending() -> bool:
    return bool(daily_pending_rows(limit=1))


def retry_daily_uploads(limit: int = 20) -> list[str]:
    return [_process_row(row) for row in daily_pending_rows(limit=limit)]


def _row_by_id(video_id: int) -> sqlite3.Row | None:
    if not settings.db_path.exists():
        return None
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            """
            SELECT id, topic, video_path, thumbnail_path, video_url, status, error, upload_date, publish_at, channel, COALESCE(account, 'main') AS account, content_type, COALESCE(is_daily, 0) AS is_daily
            FROM videos WHERE id = ?
            """,
            (video_id,),
        ).fetchone()
    finally:
        conn.close()


def _published_rows(limit: int, channel_id: str | None = None) -> list[sqlite3.Row]:
    if not settings.db_path.exists():
        return []
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    try:
        where = ["video_url IS NOT NULL", "video_url <> ''", "hidden_at IS NULL"]
        params: list[object] = []
        if channel_id:
            where.append("channel = ?")
            params.append(channel_id)
        params.append(limit)
        return conn.execute(
            f"""SELECT id, topic, title, video_path, thumbnail_path, video_url, status,
                       error, upload_date, publish_at, channel, content_type,
                       COALESCE(is_daily, 0) AS is_daily
                FROM videos WHERE {' AND '.join(where)}
                ORDER BY id DESC LIMIT ?""",
            params,
        ).fetchall()
    finally:
        conn.close()


def refresh_thumbnails(limit: int = 20, channel_id: str | None = None,
                       regenerate: bool = True) -> list[str]:
    """Build a fresh AI thumbnail for videos that are already on YouTube and set it.

    This is the catch-up path for videos published before thumbnails worked:
    nothing is re-uploaded, only the thumbnail image is replaced.
    """
    from .thumbnails import create_thumbnail

    messages: list[str] = []
    for row in _published_rows(limit, channel_id=channel_id):
        video_id = int(row["id"])
        channel = _row_channel(row)
        if not thumbnail_upload_allowed(channel.id):
            messages.append(
                f"{video_id}: skipped — custom thumbnails are off for '{channel.id}'. "
                f"Verify that channel at youtube.com/verify, then run: "
                f"python -m src.cli enable-thumbnails --channel {channel.id}"
            )
            continue
        if not channel.builtin and not channel.token_path.exists():
            messages.append(f"{video_id}: skipped — '{channel.id}' is not authorized yet")
            continue
        thumbnail_path = Path(row["thumbnail_path"])
        try:
            if regenerate or not thumbnail_path.exists():
                thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
                lesson = load_lesson_for(channel, row["topic"])
                create_thumbnail(
                    lesson, None, thumbnail_path, channel,
                    str(row["content_type"] or "short"),
                )
            set_thumbnail(
                _video_id_from_url(row["video_url"]), thumbnail_path,
                client_secret_file=channel.client_secret_path,
                token_file=channel.token_path, channel_id=channel.id,
            )
            messages.append(f"{video_id}: thumbnail updated — {row['video_url']}")
        except Exception as exc:
            if thumbnail_permission_denied(str(exc)):
                disable_thumbnail_upload(channel.id)
                messages.append(
                    f"{video_id}: '{channel.id}' cannot set custom thumbnails yet. "
                    "Verify the channel at youtube.com/verify and try again."
                )
                continue
            messages.append(f"{video_id}: failed — {exc}")
    return messages


def upload_one(video_id: int, *, bypass_safety_cap: bool = False) -> str:
    """Upload / fix a single video by its DB id (used by the dashboard)."""
    row = _row_by_id(video_id)
    if row is None:
        return f"{video_id}: not found"
    return _process_row(row, bypass_safety_cap=bypass_safety_cap)
