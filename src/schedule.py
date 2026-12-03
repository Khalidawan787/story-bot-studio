"""Reserve globally-spaced YouTube publish times.

Videos may upload to YouTube as private as soon as rendering finishes, but their
public publishAt times are globally separated across every configured channel.
This prevents simultaneous releases even when dashboard and retry jobs overlap.
"""
from __future__ import annotations

from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from .config import settings
from .db import release_publish_slot, reserve_publish_slot


# Fixed daily release times, US Eastern (the channels' audience): two Shorts
# and one long video a day, each at an hour that kind of viewer is watching.
# YouTube, Facebook and TikTok all go live at the same time (the Facebook post
# and the TikTok post are scheduled for the video's YouTube publishAt).
RELEASE_TZ = ZoneInfo("America/New_York")
RELEASE_TIMES = {
    #                  Shorts              long
    "kids":            (("08:00", "16:00"), ("12:00",)),
    "crime":           (("13:00", "21:00"), ("19:00",)),
    "trending":        (("07:00", "17:00"), ("12:00",)),
    "heroic history":  (("11:00", "18:00"), ("14:00",)),
    "bedtime stories": (("18:30", "20:30"), ("19:00",)),
    # The current channels (build slots in channels.json): every release at
    # least two hours from the channel's other ones the same day.
    "celebrity":              (("17:00", "20:00"), ("15:00",)),
    "paleontology & history": (("18:00", "21:00"), ("16:00",)),
    "space documentaries":    (("19:00", "22:00"), ("17:30",)),
    "personal finance":       (("15:00", "19:00"), ("13:00",)),
    "deep ocean":             (("18:30", "21:30"), ("16:30",)),
    # US/UK/Canada tech audience: US morning, lunch and evening Shorts, the long
    # documentary at 5 PM ET (US after work, UK evening). Every release is 4 h
    # from the next, long days included: 09 / 13 / 17 / 21.
    "future science":         (("09:00", "13:00", "21:00"), ("17:00",)),
    # Pondermals: three Shorts five hours apart (US breakfast, lunch, after
    # work), and on its two long days (Wed, Sat) the long video at 8:30 PM ET,
    # 2.5 h after the last Short.
    "animal curiosities":     (("08:00", "13:00", "18:00"), ("20:30",)),
}
_DEFAULT_RELEASE = (("12:00", "18:00"), ("15:00",))

# The owner's rules (3 Dec 2026): one channel live at a time, never two
# together, and 4 Shorts a day on every channel (16 a day). One hourly
# timetable, US Eastern, through the hours US viewers watch most; the channels
# take turns so each one's Shorts are 4 hours apart. Long videos go out on the
# half hour between two Shorts. TikTok and Facebook go live at the same moment
# as YouTube.
#   06:00 Pondermals   07:00 Chronovanta   08:00 Atlas Novera   09:00 Pastveil
#   10:00 Pondermals   11:00 Chronovanta   12:00 Atlas Novera   13:00 Pastveil
#   14:00 Pondermals   15:00 Chronovanta   16:00 Atlas Novera   17:00 Pastveil
#   18:00 Pondermals   19:00 Chronovanta   20:00 Atlas Novera   21:00 Pastveil
#   long: 16:30 Chronovanta (Mon/Wed/Fri), 18:30 Pastveil (Mon/Wed/Fri),
#         21:30 Pondermals (Wed/Sat), 22:30 Atlas Novera (when it has long days)
# A new channel without a row here falls back to its genre's times; the slot
# reservation (db.reserve_publish_slot) still keeps it 25 minutes from the others.
RELEASE_BY_CHANNEL = {
    #                      Shorts                                   long
    "pondermals":         (("06:00", "10:00", "14:00", "18:00"), ("21:30",)),
    "chronovanta":        (("07:00", "11:00", "15:00", "19:00"), ("16:30",)),
    "atlas_novera":       (("08:00", "12:00", "16:00", "20:00"), ("22:30",)),
    "pastveil_mysteries": (("09:00", "13:00", "17:00", "21:00"), ("18:30",)),
}


def _valid_time(value) -> bool:
    try:
        hour, minute = str(value).strip().split(":")
        return 0 <= int(hour) < 24 and 0 <= int(minute) < 60
    except (ValueError, TypeError):
        return False


def _channel_release_times(channel_id: str, content_type: str) -> tuple[str, ...]:
    """release_shorts / release_long from channels.json; () when not set."""
    try:
        from .channels import get_channel

        channel = get_channel(channel_id)
    except Exception:
        return ()
    times = channel.release_long if content_type == "long" else channel.release_shorts
    if isinstance(times, str):
        times = (times,)
    return tuple(str(t).strip() for t in (times or ()) if _valid_time(t))


def release_times(channel_id: str, content_type: str = "short") -> tuple[str, ...]:
    """This channel's daily "HH:MM" (US Eastern) release times for one kind of video.

    First the channel's own release_shorts / release_long in channels.json,
    then RELEASE_BY_CHANNEL, then its genre's row (the other bots keep their
    times in channels.json, so one schedule.py serves every bot).
    """
    own = _channel_release_times(channel_id, content_type)
    if own:
        return own
    if channel_id in RELEASE_BY_CHANNEL:
        shorts, longs = RELEASE_BY_CHANNEL[channel_id]
        return longs if content_type == "long" else shorts
    try:
        from .channels import get_channel

        channel = get_channel(channel_id)
        key = "kids" if channel.builtin else str(channel.genre).lower()
    except Exception:
        key = ""
    shorts, longs = RELEASE_TIMES.get(key) or next(
        (times for name, times in RELEASE_TIMES.items() if name in key), _DEFAULT_RELEASE)
    return longs if content_type == "long" else shorts


def next_publish_at(
    channel_id: str = "kids",
    reservation_key: str | None = None,
    content_type: str = "short",
) -> datetime | None:
    """Atomically reserve this channel's next free daily release time."""
    if not settings.youtube_schedule_uploads:
        return None
    key = reservation_key or f"auto:{uuid4().hex}"
    publish_at = reserve_publish_slot(
        reservation_key=key,
        channel=channel_id,
        interval_hours=settings.youtube_schedule_interval_hours,
        first_delay_hours=settings.youtube_schedule_first_delay_hours,
        fixed_times=release_times(channel_id, content_type),
        fixed_tz=RELEASE_TZ,
    )
    return datetime.fromisoformat(publish_at)


def cancel_publish_at(reservation_key: str) -> None:
    """Release a reservation only when its video never reached YouTube."""
    release_publish_slot(reservation_key)
