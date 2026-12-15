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
from .youtube_upload import ThumbnailUploadError, set_thumbnail, upload_video
from .thumbnail_check import ThumbnailNotReady, ensure_ready, thumbnail_required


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
    conn = sqlite3.connect(settings.db_path, timeout=30)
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
    """Daily upload cap for one YouTube account of one channel, never above the
    owner's ceiling (UPLOAD_DAILY_CEILING_PER_CHANNEL, default 2; 0 = none):
    one or two good videos a day, not four."""
    limit = _configured_upload_limit(channel_id, account_id)
    ceiling = _env_int("UPLOAD_DAILY_CEILING_PER_CHANNEL")
    ceiling = 2 if ceiling is None else ceiling
    if ceiling <= 0:
        return limit
    return ceiling if limit <= 0 else min(limit, ceiling)


def _configured_upload_limit(channel_id: str, account_id: str | None = None) -> int:
    """Daily upload cap for one YouTube account of one channel, from the settings.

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
    conn = sqlite3.connect(settings.db_path, timeout=30)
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
    conn = sqlite3.connect(settings.db_path, timeout=30)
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


def _is_tall(path: Path) -> bool:
    try:
        from PIL import Image

        with Image.open(path) as image:
            return image.height > image.width
    except Exception:
        return False


def youtube_shows_card(video_id: str, card: Path) -> bool | None:
    """Whether YouTube's picture for the video is our card; None if it cannot be fetched.

    YouTube's 1280x720 maxresdefault is the custom thumbnail itself: a long
    video's card fills it, a Short's tall card sits in the middle on a blur.
    Both are shrunk to a small grey grid and compared."""
    import io
    import urllib.request

    try:
        from PIL import Image, ImageOps

        request = urllib.request.Request(f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
                                         headers={"User-Agent": "Mozilla/5.0 story-bot-studio"})
        with urllib.request.urlopen(request, timeout=30) as response:
            shown = Image.open(io.BytesIO(response.read())).convert("L")
        ours = Image.open(card).convert("L")
    except Exception:
        return None
    if ours.height > ours.width:
        # The tall card, scaled to the frame's height, centred.
        width = round(shown.height * ours.width / ours.height)
        left = (shown.width - width) // 2
        shown = shown.crop((left, 0, left + width, shown.height))
    size = (18, 32) if ours.height > ours.width else (32, 18)
    a = ImageOps.autocontrast(shown.resize(size)).tobytes()
    b = ImageOps.autocontrast(ours.resize(size)).tobytes()
    # The same card scores about 1; another one of the same design (another
    # person's Short) 26 or more.
    difference = sum(abs(x - y) for x, y in zip(a, b)) / len(a)
    return difference < 10


def reapply_thumbnails(hours: float = 30) -> list[str]:
    """Set the thumbnail again on every video uploaded in the last `hours`.

    A thumbnail set in the same minute as the upload did not always stay: two
    Shorts went out showing a frame of the video although the card had been
    made. The second pass runs at the end of the daily run, when YouTube has
    finished with the upload; a video whose thumbnail still fails is marked
    thumbnail_pending so the next run tries again.
    """
    from datetime import datetime, timedelta, timezone

    from .channels import get_channel
    from .youtube_upload import set_thumbnail

    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        rows = conn.execute(
            """SELECT id, channel, video_url, thumbnail_path, status FROM videos
               WHERE status IN ('uploaded', 'thumbnail_pending') AND video_url LIKE 'https://%'
                 AND COALESCE(upload_date, created_at, '') >= ?""",
            (since,),
        ).fetchall()
    finally:
        conn.close()
    messages = []
    restyled = set()
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        restyled = {r[0] for r in conn.execute(
            "SELECT video_id FROM thumbnail_audit WHERE COALESCE(note, '') LIKE 'restyled%'")}
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()
    for row_id, channel_id, url, thumb, status in rows:
        video_id = str(url).rsplit("v=", 1)[-1].split("&")[0]
        if video_id in restyled:
            # The audit replaced an off-style card; putting the old file back would undo it.
            messages.append(f"[{channel_id}] {video_id}: restyled by the audit, left as it is")
            continue
        path = Path(str(thumb or ""))
        if not path.is_file() and status == "thumbnail_pending":
            # A thumbnail that failed on an earlier run: its card comes back from
            # that run's kept artifact. One that went through was checked then.
            from . import github_artifacts

            try:
                github_artifacts.restore_run_files(path.parent)
            except Exception as exc:
                messages.append(f"[{channel_id}] {video_id}: kept thumbnail not fetched ({exc})")
                continue
        if not path.is_file():
            if status == "thumbnail_pending":
                messages.append(f"[{channel_id}] {video_id}: thumbnail still pending, no kept file found")
            continue
        from .style_match import style_ok

        styled, problem = style_ok(path, get_channel(channel_id))
        if not styled:
            # Putting an off-style card back would undo the audit's replacement.
            messages.append(f"[{channel_id}] {video_id}: own card is {problem[:80]}; left to the audit")
            continue
        shown = youtube_shows_card(video_id, path)
        if shown:
            # A Short also needs YouTube's Shorts-list copy of the thumbnail.
            from .thumbnail_audit import shorts_card_shown

            if path.suffix and _is_tall(path) and shorts_card_shown(video_id) is False:
                shown = False
        if shown:
            new_status, note = "uploaded", "thumbnail verified on YouTube"
        else:
            new_status, note = "uploaded", "thumbnail set again (YouTube showed "
            note += "another picture)" if shown is False else "it could not be checked)"
        try:
            if not shown:
                channel = get_channel(channel_id)
                set_thumbnail(video_id, path, attempts=2, client_secret_file=channel.client_secret_path,
                              token_file=channel.token_path)
                if not thumbnail_upload_allowed(channel_id):
                    enable_thumbnail_upload(channel_id)  # the channel was verified since
        except Exception as exc:
            # The error is kept: a day's thumbnail limit is retried tomorrow
            # (_thumbnail_rate_limited_today), from the run's kept files.
            from .db import mark_thumbnail_pending

            mark_thumbnail_pending(row_id, url, str(exc))
            new_status, note = "thumbnail_pending", f"thumbnail FAILED: {str(exc)[:160]}"
        if new_status != status:
            conn = sqlite3.connect(settings.db_path, timeout=30)
            try:
                conn.execute("UPDATE videos SET status = ? WHERE id = ?", (new_status, row_id))
                conn.commit()
            finally:
                conn.close()
        messages.append(f"[{channel_id}] {video_id}: {note}")
    return messages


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


_PROBED: dict[str, bool] = {}


def probe_thumbnail_permission(channel) -> bool:
    """Has YouTube started allowing custom thumbnails on this held channel?

    Held uploads never try a thumbnail, so nothing told the bot when the owner
    verified the channel: DimeHorizon waited 12+ days after verifying
    (2026-12-14). Once per run, the picture a public upload of the channel
    already shows is set on it again (the video does not change). If YouTube
    takes it, thumbnails are switched back on.
    """
    channel_id = str(channel.id)
    if channel_id in _PROBED:
        return _PROBED[channel_id]
    _PROBED[channel_id] = False
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        rows = conn.execute(
            """SELECT video_url FROM videos WHERE channel = ? AND COALESCE(video_url, '') != ''
               ORDER BY id DESC LIMIT 5""", (channel_id,)).fetchall()
    finally:
        conn.close()
    import tempfile
    import urllib.request

    from googleapiclient.http import MediaFileUpload
    from .youtube_upload import _youtube

    for (url,) in rows:
        video_id = _video_id_from_url(url)
        if not video_id:
            continue
        try:
            youtube = _youtube(channel.client_secret_path, channel.token_path)
            items = youtube.videos().list(part="snippet,status", id=video_id).execute().get("items") or []
            if not items or items[0]["status"].get("privacyStatus") != "public":
                continue
            thumbs = items[0]["snippet"].get("thumbnails") or {}
            best = thumbs.get("maxres") or thumbs.get("standard") or thumbs.get("high")
            if not best:
                continue
            with tempfile.TemporaryDirectory() as tmp:
                picture = Path(tmp) / "shown.jpg"
                urllib.request.urlretrieve(best["url"], picture)
                youtube.thumbnails().set(
                    videoId=video_id, media_body=MediaFileUpload(str(picture), mimetype="image/jpeg")).execute()
        except Exception as exc:
            text = str(exc)
            if "permissions to upload and set custom video thumbnails" in text:
                print(f"[thumbnails] {channel_id}: still not allowed by YouTube (verify at youtube.com/verify)")
            else:
                print(f"[thumbnails] {channel_id}: permission check could not run ({text[:160]})")
            return False
        enable_thumbnail_upload(channel_id)
        print(f"[thumbnails] {channel_id}: YouTube now allows custom thumbnails; held uploads go ahead")
        _PROBED[channel_id] = True
        return True
    return False


def thumbnail_upload_allowed(channel_id: str) -> bool:
    """False after YouTube has confirmed that this channel cannot set thumbnails."""
    if str(channel_id) in _thumbnail_disabled_channels():
        return False
    since = _thumbnail_reenabled_at(channel_id)
    conn = sqlite3.connect(settings.db_path, timeout=30)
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
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        conn.execute(
            "UPDATE videos SET status = 'files_lost', error = ?, upload_progress = 0 WHERE id = ?",
            ("The video was built but could not be uploaded at the time, and its files were "
             "only kept for two days.", video_id),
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
    conn = sqlite3.connect(settings.db_path, timeout=30)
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


def _set_error(video_id: int, error: str, publish_at: str | None = None) -> None:
    """Record why a video is waiting, without changing its status."""
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        if publish_at:
            conn.execute("UPDATE videos SET error = ?, publish_at = ? WHERE id = ?", (error, publish_at, video_id))
        else:
            conn.execute("UPDATE videos SET error = ? WHERE id = ?", (error, video_id))
        conn.commit()
    finally:
        conn.close()


def _hold(video_id: int, row, error: str) -> None:
    """Put a video that may not upload yet back to waiting (never left at 'uploading')."""
    status = "daily_upload_pending" if bool(row["is_daily"]) else "rendered"
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        conn.execute("UPDATE videos SET status = ?, error = ?, upload_progress = 0 "
                     "WHERE id = ? AND video_url IS NULL", (status, error, video_id))
        conn.execute("UPDATE videos SET error = ? WHERE id = ? AND video_url IS NOT NULL", (error, video_id))
        conn.commit()
    finally:
        conn.close()


def remake_thumbnail_file(row, channel=None) -> Path:
    """Build a fresh thumbnail for a saved video, in place of its old file."""
    from .thumbnails import create_thumbnail

    channel = channel or _row_channel(row)
    path = Path(row["thumbnail_path"]) if row["thumbnail_path"] else Path(row["video_path"]).with_name("thumbnail.jpg")
    path.parent.mkdir(parents=True, exist_ok=True)
    lesson = load_lesson_for(channel, row["topic"])
    return Path(create_thumbnail(lesson, None, path, channel, str(row["content_type"] or "short")))


def _qa_gate(video_id: int, row, lesson, channel, video_path: Path, metadata: dict) -> str | None:
    """None when the video may upload; otherwise why not (its status is set)."""
    from .video_qa import link_video, run_qa, save, summary_line

    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS video_qa (
            id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, video_id INTEGER, channel TEXT,
            topic TEXT, title TEXT, content_type TEXT, verdict TEXT, critical INTEGER, review INTEGER,
            major INTEGER, minor INTEGER, report TEXT, created_at TEXT,
            decision TEXT, decided_by TEXT, decided_at TEXT, note TEXT)""")
        done = conn.execute(
            "SELECT verdict, decision, id, report FROM video_qa WHERE video_id = ? ORDER BY id DESC LIMIT 1",
            (video_id,),
        ).fetchone()
    finally:
        conn.close()
    if done and (done[0] == "pass" or done[1] == "approve"):
        return None
    if done and done[1] == "reject":
        return f"{video_id}: rejected in QA review; not uploaded"
    if done is None:
        srt = video_path.parent / "subtitles.srt"
        qa = run_qa(lesson, channel, str(row["content_type"] or "short"), video_path, video_path.parent,
                    metadata, srt if srt.exists() else None)
        qa_id = save(qa, video_path.parent.name)
        link_video(qa_id, video_id)
        verdict, line = qa.verdict, summary_line(qa)
        if verdict == "pass":
            return None
    else:
        verdict, line = done[0], f"QA {done[0]} (see the Video QA tab)"
    if verdict == "review":
        # No approval step (auto_review.py): the bot uploads or rejects it now.
        import json as _json

        from .auto_review import WHO, qa_rejects
        from .video_qa import decide as qa_decide

        if done is None:
            issues, this_id = qa.issues, qa_id
        else:
            try:
                issues = _json.loads(done[3] or "{}").get("issues", [])
            except Exception:
                issues = []
            this_id = int(done[2])
        why = qa_rejects(issues)
        try:
            qa_decide(this_id, "reject" if why else "approve", who=WHO,
                      note="; ".join(why)[:300] or "passed the bot's policy rules")
        except Exception as exc:
            print(f"[auto-review] QA decision not saved: {exc}")
        if not why:
            return None
        verdict, line = "blocked", "Rejected by the bot (unverified claims): " + "; ".join(why)
    status = "quality_failed" if verdict == "blocked" else "awaiting_approval"
    if done is None:
        try:
            from .notifier import video_event

            video_event(channel.name, str(row["title"] or row["topic"]), status, qa=qa, qa_id=qa_id)
        except Exception as exc:
            print(f"[notify] skipped: {exc}")
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        conn.execute("UPDATE videos SET status = ?, error = ?, upload_progress = 0 WHERE id = ? AND video_url IS NULL",
                     (status, line[:900], video_id))
        conn.commit()
    finally:
        conn.close()
    return f"{video_id}: {'blocked by' if verdict == 'blocked' else 'waiting for review after'} Video QA; {line[:200]}"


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
        # would put it on the channel twice.
        with sqlite3.connect(settings.db_path, timeout=30) as conn:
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

    if row["video_url"] and thumbnail_permission_denied(row["error"]) and thumbnail_required():
        # Held private on YouTube until the channel may set its thumbnail.
        if not thumbnail_upload_allowed(channel.id):
            return (f"{video_id}: kept private until '{channel.id}' is verified for custom "
                    f"thumbnails (youtube.com/verify, then 'Thumbnails Are Verified')")
    elif row["video_url"] and thumbnail_permission_denied(row["error"]):
        disable_thumbnail_upload(channel.id)
        if row["publish_at"]:
            mark_scheduled(video_id, row["video_url"], row["publish_at"])
        else:
            mark_uploaded(video_id, row["video_url"])
        return f"{video_id}: custom thumbnail skipped; video is already on YouTube"
    backoff = active_upload_backoff(channel.id)
    if backoff:
        reason, retry_after = backoff
        return f"{video_id}: upload paused until {retry_after}: {reason}"

    publish_at = None
    try:
        if row["status"] == "thumbnail_pending" and _thumbnail_rate_limited_today(row):
            return f"{video_id}: thumbnail rate-limited today, will retry later"
        if not row["video_url"] and _never_written(video_id):
            return f"{video_id}: skipped for good; its script was never written (the title is the instruction)"
        # A video already on YouTube only needs its thumbnail back.
        missing = (not thumbnail_path.exists()) if row["video_url"] else not (
            thumbnail_path.exists() and video_path.exists())
        if missing:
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
                # Only a missing VIDEO is final. A missing thumbnail is remade
                # below (ensure_ready); marking the video lost for it threw away
                # long videos whose card had failed only because the image
                # services were out of quota, minutes after they were built.
                if not (row["video_url"] or video_path.exists()):
                    _mark_files_lost(video_id)
                    return f"{video_id}: video files are no longer kept; marked as not uploadable"
                if restored:
                    print(f"[retry] {video_id}: restored {', '.join(restored)} from the kept artifacts")
                if not thumbnail_path.exists():
                    print(f"[retry] {video_id}: the video is here but its thumbnail is not; making it again")
        if thumbnail_required():
            try:
                thumbnail_path = ensure_ready(
                    thumbnail_path, regenerate=lambda: remake_thumbnail_file(row, channel), channel=channel,
                )
            except ThumbnailNotReady as exc:
                _hold(video_id, row, f"Held: thumbnail not ready ({exc}). Press 'Remake thumbnail'.")
                return f"{video_id}: held, thumbnail not ready: {exc}"
            if (not row["video_url"] and not thumbnail_upload_allowed(channel.id)
                    and not probe_thumbnail_permission(channel)):
                # Known before any upload: do not mark it 'uploading' or spend quota.
                _hold(video_id, row, "Held: YouTube does not allow custom thumbnails on this channel yet. "
                                     "Verify it at youtube.com/verify, then press 'Thumbnails Are Verified'.")
                return f"{video_id}: held until '{channel.id}' is verified for custom thumbnails"
        elif not thumbnail_path.exists():
            thumbnail_path = remake_thumbnail_file(row, channel)

        if row["video_url"]:
            youtube_id = _video_id_from_url(row["video_url"])
            set_thumbnail(youtube_id, thumbnail_path,
                          client_secret_file=channel.client_secret_path,
                          token_file=channel.token_path)
            from .youtube_upload import can_manage

            if thumbnail_required() and can_manage(channel.token_path):
                from .youtube_upload import release_video

                try:
                    when = release_video(row["video_url"], channel, row["publish_at"])
                except Exception as exc:
                    raise ThumbnailUploadError(
                        row["video_url"], f"thumbnail is set, but releasing the private video failed: {exc}"
                    ) from exc
                if when is not None:
                    mark_scheduled(video_id, row["video_url"], when.isoformat())
                    return f"{video_id}: thumbnail set; scheduled for {when.isoformat()}"
            mark_uploaded(video_id, row["video_url"])
            return f"{video_id}: thumbnail fixed, uploaded status restored"

        if not video_path.exists():
            raise FileNotFoundError(f"Video missing: {video_path}")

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
            if not bypass_safety_cap and daily_upload_cap_reached(channel.id, channel.account):
                return (f"{video_id}: {channel.name} app upload cap reached "
                        f"({upload_limit_for_channel(channel.id, channel.account)}/day "
                        "for this YouTube account) "
                        "— resumes after the YouTube quota day resets")

            lesson = load_lesson_for(channel, row["topic"])
            metadata = build_metadata(
                lesson, channel, content_type=row["content_type"] or "short", run_dir=video_path.parent,
            )
            # A video made before Video QA existed is checked now, before it
            # may publish (video_qa.py); one that fails waits or is blocked.
            blocked = _qa_gate(video_id, row, lesson, channel, video_path, metadata)
            if blocked:
                return blocked
            from .youtube_upload import find_youtube_title_duplicate

            on_channel = find_youtube_title_duplicate(channel, str(metadata["title"]))
            if on_channel:
                mark_duplicate_blocked(video_id, (0, on_channel, "same title already on the YouTube channel"))
                return f"{video_id}: duplicate upload blocked; already on YouTube: {on_channel}"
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
    except ThumbnailNotReady as exc:
        # Raised before anything reached YouTube; other uploads carry on.
        cancel_publish_at(reservation_key)
        _hold(video_id, row, f"Held: {exc}")
        return f"{video_id}: held, {exc}"
    except ThumbnailUploadError as exc:
        if thumbnail_permission_denied(str(exc)):
            disable_thumbnail_upload(channel.id)
        else:
            apply_upload_error_backoff(channel.id, str(exc))
        mark_thumbnail_pending(video_id, exc.video_url, str(exc))
        if publish_at is not None and not row["publish_at"]:
            _set_error(video_id, str(exc), publish_at.isoformat())
        return f"{video_id}: video uploaded but thumbnail failed: {exc.video_url}"
    except Exception as exc:
        cancel_publish_at(reservation_key)
        apply_upload_error_backoff(channel.id, str(exc))
        if bool(row["is_daily"]):
            mark_daily_upload_pending(video_id, str(exc))
        else:
            mark_upload_failed(video_id, str(exc))
        return f"{video_id}: failed {exc}"


def recover_stuck_uploads(minutes: int = 30) -> int:
    """Put videos left at 'uploading' (a killed run, or a hold before the fix) back in the queue.

    On GitHub every run starts fresh, so an 'uploading' row in the saved state
    can never finish by itself; without this it was never tried again."""
    if not settings.db_path.exists():
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        moved = conn.execute(
            """UPDATE videos
               SET status = CASE WHEN COALESCE(is_daily, 0) = 1 THEN 'daily_upload_pending' ELSE 'rendered' END,
                   upload_progress = 0, upload_started_at = NULL
               WHERE status = 'uploading' AND video_url IS NULL
                 AND (upload_started_at IS NULL OR upload_started_at < ?)""",
            (cutoff,),
        ).rowcount
        conn.commit()
    finally:
        conn.close()
    if moved:
        print(f"[retry] {moved} video(s) were stuck at 'uploading'; back in the upload queue")
    return moved


def retry_pending_uploads(
    limit: int = 20, channel_id: str | None = None, content_type: str | None = None,
) -> list[str]:
    recover_stuck_uploads()
    return [
        _process_row(row)
        for row in pending_rows(limit, channel_id=channel_id, content_type=content_type)
    ]


def daily_pending_rows(limit: int = 20) -> list[sqlite3.Row]:
    if not settings.db_path.exists():
        return []
    conn = sqlite3.connect(settings.db_path, timeout=30)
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
    recover_stuck_uploads()
    return [_process_row(row) for row in daily_pending_rows(limit=limit)]


def _row_by_id(video_id: int) -> sqlite3.Row | None:
    if not settings.db_path.exists():
        return None
    conn = sqlite3.connect(settings.db_path, timeout=30)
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
    conn = sqlite3.connect(settings.db_path, timeout=30)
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
                token_file=channel.token_path,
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


KEEP_STATUSES = ("rendered", "daily_upload_pending", "upload_failed", "thumbnail_pending",
                 "awaiting_approval", "uploading", "queued_for_upload")


def keep_pending_files(dest: Path) -> list[str]:
    """Copy the files of videos that still need YouTube into dest/<job id>/.

    The daily run keeps only these as its artifact. It used to keep every video
    of every run (400-1200 MB each, ten runs a day), which filled GitHub's
    artifact storage in two days; then the videos that really needed a later
    upload were lost."""
    import shutil

    if not settings.db_path.exists():
        return []
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        marks = ",".join("?" for _ in KEEP_STATUSES)
        rows = conn.execute(
            f"SELECT video_path, thumbnail_path, status, video_url FROM videos "
            f"WHERE status IN ({marks}) AND hidden_at IS NULL", KEEP_STATUSES).fetchall()
    finally:
        conn.close()
    kept: list[str] = []
    for video_path, thumbnail_path, status, video_url in rows:
        files = [Path(str(thumbnail_path or ""))]
        if not video_url:
            files.append(Path(str(video_path or "")))  # a video already on YouTube only needs its card
            files.append(Path(str(video_path or "")).with_name("scene_timings.json"))  # its real chapters
            files.append(Path(str(video_path or "")).with_name("synthetic_media.txt"))  # AI anchor marker
        for source in files:
            from .github_artifacts import KEPT_FILES

            if source.is_file() and source.name in KEPT_FILES:
                target = dest / source.parent.name / source.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                kept.append(f"{source.parent.name}/{source.name}")
    return kept


# ------------------------------------------------------------ on YouTube
# This channel's own recent uploads by title, for topic_similarity.recent_titles
# (channels with avoid_covered_subjects): a run that is cancelled never saves
# the database, and the next one did not know what it had uploaded.
_ON_YOUTUBE: dict[str, dict[str, str]] = {}  # channel id -> normalized title -> video URL
_LONG_ON_YOUTUBE: dict[str, set[str]] = {}  # channel id -> normalized titles of its long videos
_LONG_SECONDS = 180


def _title_key(title: object) -> str:
    """A title reduced to what makes it the same video: the "| Channel" suffix,
    hashtags, emoji and punctuation are dropped, and word order does not count
    ("Mars Has Ice | Quasorynth #space" == "ice has mars")."""
    text = str(title or "").split(" | ")[0].lower()
    text = re.sub(r"#\w+", " ", text)
    return " ".join(sorted(re.sub(r"[^\w]+", " ", text).split()))


def _iso_seconds(value: object) -> int:
    """'PT1M23S' -> 83."""
    match = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", str(value or ""))
    if not match:
        return 0
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def youtube_titles(channel) -> dict[str, str]:
    """This channel's recent uploads (any privacy) by title; read once per run, {} on any error."""
    if channel.id in _ON_YOUTUBE:
        return _ON_YOUTUBE[channel.id]
    found: dict[str, str] = {}
    try:
        from .youtube_upload import _youtube

        youtube = _youtube(channel.client_secret_path, channel.token_path)
        uploads = youtube.channels().list(part="contentDetails", mine=True).execute()["items"][0][
            "contentDetails"]["relatedPlaylists"]["uploads"]
        token = None
        long_titles: set[str] = set()
        for _ in range(4):  # the newest 200 uploads, 8 quota units with their lengths
            page = youtube.playlistItems().list(part="snippet", playlistId=uploads, maxResults=50,
                                                pageToken=token).execute()
            titles_by_id: dict[str, str] = {}
            for item in page.get("items", []):
                snippet = item.get("snippet") or {}
                video_id = (snippet.get("resourceId") or {}).get("videoId")
                if video_id:
                    key = _title_key(snippet.get("title"))
                    found.setdefault(key, f"https://www.youtube.com/watch?v={video_id}")
                    titles_by_id[video_id] = key
            if titles_by_id:
                details = youtube.videos().list(part="contentDetails", id=",".join(titles_by_id)).execute()
                for video in details.get("items", []):
                    if _iso_seconds((video.get("contentDetails") or {}).get("duration")) > _LONG_SECONDS:
                        long_titles.add(titles_by_id.get(video.get("id"), ""))
            token = page.get("nextPageToken")
            if not token:
                break
        _LONG_ON_YOUTUBE[channel.id] = long_titles
    except Exception as exc:
        print(f"[duplicates] {channel.id}: could not read the channel's uploads ({exc})")
        return {}
    _ON_YOUTUBE[channel.id] = found
    return found
