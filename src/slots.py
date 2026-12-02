"""Daily build slots: each channel makes its video at its own time of day.

One GitHub job may run for at most a few hours, and every channel adds about
20-25 minutes of rendering. Instead of one ever-longer morning run, the day has
ten slots, two hours apart through the US day, and each channel belongs to one;
the workflow runs once per slot and builds only that slot's channels. Times are
shown in the time zone chosen on the dashboard (data/display_timezone.txt). The cron lines in
.github/workflows/daily-videos.yml must match SLOTS_UTC.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

# (hour, minute) in UTC, in order through the UTC day. Two hours apart with a
# gap at 06:30-10:30 UTC, the middle of the US night: US Eastern (summer time)
# 20:30, 22:30, 00:30, 06:30, 08:30 ... 18:30. Changed 20 Oct 2026 from eight
# slots (and before that four); channels.json was re-assigned at the same time.
SLOTS_UTC = [(0, 30), (2, 30), (4, 30), (10, 30), (12, 30), (14, 30),
             (16, 30), (18, 30), (20, 30), (22, 30)]

# Time zones offered on the dashboard for showing the build times.
TIMEZONES = {
    "Asia/Karachi": "Pakistan (PKT)",
    "America/New_York": "US Eastern (New York)",
    "America/Chicago": "US Central (Chicago)",
    "America/Denver": "US Mountain (Denver)",
    "America/Los_Angeles": "US Pacific (Los Angeles)",
    "Europe/London": "UK (London)",
}
_TZ_FILE_NAME = "display_timezone.txt"


def display_timezone() -> str:
    from .config import settings

    try:
        name = (settings.root / "data" / _TZ_FILE_NAME).read_text(encoding="utf-8").strip()
    except OSError:
        name = ""
    return name if name in TIMEZONES else "Asia/Karachi"


def set_display_timezone(name: str) -> None:
    from .config import settings

    if name not in TIMEZONES:
        raise ValueError(f"unknown time zone {name}")
    (settings.root / "data" / _TZ_FILE_NAME).write_text(name, encoding="utf-8")


def _zone():
    """The chosen zone; PKT as a fixed offset if the zone database is missing."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(display_timezone())
    except Exception:
        return timezone(timedelta(hours=5), "PKT")
LOCAL_OFFSET = timedelta(hours=5)
# Roughly what fits in one run before it gets uncomfortably long.
SLOT_CAPACITY = 7


def label(slot: int) -> str:
    """'03:30 PM PKT' / '06:30 AM EDT': the slot's start in the chosen time zone, today."""
    hour, minute = SLOTS_UTC[slot % len(SLOTS_UTC)]
    today = datetime.now(timezone.utc).replace(hour=hour, minute=minute, second=0, microsecond=0)
    local = today.astimezone(_zone())
    return local.strftime("%I:%M %p ") + (local.tzname() or "")


def local_order(slot: int) -> int:
    """Minutes after local midnight, to list the slots morning-to-night in the chosen zone."""
    hour, minute = SLOTS_UTC[slot % len(SLOTS_UTC)]
    today = datetime.now(timezone.utc).replace(hour=hour, minute=minute, second=0, microsecond=0)
    local = today.astimezone(_zone())
    return local.hour * 60 + local.minute


def channel_slot(channel) -> int:
    try:
        return int(getattr(channel, "slot", 0) or 0) % len(SLOTS_UTC)
    except (TypeError, ValueError):
        return 0


def current_slot(now: datetime | None = None) -> int:
    """The slot whose start time most recently passed.

    GitHub's scheduler can start a run late, sometimes by an hour or more, so
    the slot is the latest one already begun rather than the nearest one.
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    minutes = now.hour * 60 + now.minute
    starts = [h * 60 + m for h, m in SLOTS_UTC]
    passed = [i for i, start in enumerate(starts) if start <= minutes]
    return passed[-1] if passed else len(SLOTS_UTC) - 1


def due_slots(now: datetime | None = None) -> set[int]:
    """Every slot whose start time has passed today (UTC), for a scheduled run.

    GitHub's scheduler does not only start runs late, it drops some: on
    13 Oct 2026 the 02:30 run never happened and the next one started at 09:40,
    which is slot 1, so the slot 0 channels got no video that day. A run
    therefore also builds the earlier slots of the day. Channels that already
    have today's video are skipped, so nothing is made twice.
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    minutes = now.hour * 60 + now.minute
    passed = {i for i, (h, m) in enumerate(SLOTS_UTC) if h * 60 + m <= minutes}
    # The last slot (22:30) is the one most often lost: its run starts late or
    # is dropped, and the next run, after midnight, used to build only slot 0.
    # World Trending (slot 9) made 3 videos from 30 Oct to 2 Nov 2026. So the
    # night runs, until the 06:30-10:30 gap, also build the last slot; a
    # channel that already has today's video is still skipped.
    if minutes < 6 * 60 + 30:
        passed.add(len(SLOTS_UTC) - 1)
    return passed


# GitHub's scheduler starts only 2-3 of the ten runs a day (25 Nov - 1 Dec 2026:
# runs 8-14 hours apart). A channel whose slot fell in a dropped run got no
# video that day: Crime and World Valor (4 Shorts a day each) made 0-1 a day
# from 27 Nov. So a scheduled run also builds the channels of the next AHEAD
# slots (8 hours); their videos are uploaded with their own release times, so
# being built early changes nothing on YouTube (2026-12-02). From 1 Dec GitHub
# started only ONE run a day (07:10, 08:10 UTC), so World Trending's 22:30 slot
# was never reached: a run now builds all of today's remaining slots, and the
# time budget (out_of_time) leaves the rest to the next run, overdue first.
AHEAD = 9
# A run stops starting new channels after this many minutes, so the job's
# 330-minute limit is never reached; what is left goes to the next run.
RUN_BUDGET_MINUTES = 240


def upcoming_slots(now: datetime | None = None, ahead: int = AHEAD) -> set[int]:
    """The next `ahead` slots of today after the current one."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    minutes = now.hour * 60 + now.minute
    later = [i for i, (h, m) in enumerate(SLOTS_UTC) if h * 60 + m > minutes]
    return set(later[:ahead])


def wanted_slots(value: str | None) -> set[int] | None:
    """--slot as given on the command line: 'all' -> None, 'auto' -> due and upcoming slots, '2' -> {2}."""
    wanted = str(value or "all").strip().lower()
    if wanted == "all":
        return None
    return (due_slots() | upcoming_slots()) if wanted == "auto" else {int(wanted)}


def overdue_first(channels: list, now: datetime | None = None) -> list:
    """Channels whose slot already passed first (they are behind), then the rest in slot order."""
    due = due_slots(now)
    return sorted(channels, key=lambda c: (channel_slot(c) not in due, channel_slot(c)))


def out_of_time() -> bool:
    """True once this GitHub job has run RUN_BUDGET_MINUTES (JOB_STARTED is set by the workflow)."""
    import os
    import time

    try:
        started = float(os.environ["JOB_STARTED"])
    except (KeyError, ValueError):
        return False
    budget = float(os.getenv("RUN_BUDGET_MINUTES", RUN_BUDGET_MINUTES))
    return time.time() - started > budget * 60


def describe(slots: set[int] | None) -> str:
    if slots is None:
        return "all channels"
    return ", ".join(f"{slot} ({label(slot)})" for slot in sorted(slots))


def next_run(now: datetime | None = None) -> datetime:
    """When the next slot starts (UTC)."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    for day in (0, 1):
        for hour, minute in SLOTS_UTC:
            moment = (now + timedelta(days=day)).replace(hour=hour, minute=minute, second=0, microsecond=0)
            if moment > now:
                return moment
    return now + timedelta(days=1)


def load() -> dict[int, list]:
    """Connected channels per slot."""
    from .channels import load_channels

    from .social_accounts import facebook_auto_ready

    counts: dict[int, list] = {i: [] for i in range(len(SLOTS_UTC))}
    for channel in load_channels():
        if (channel.token_path.exists() or getattr(channel, "created_by", "") == "factory"
                or facebook_auto_ready(channel.id, anywhere=True)):
            counts[channel_slot(channel)].append(channel)
    return counts


def least_busy() -> int:
    """The slot with the fewest channels; earlier slots win a tie."""
    counts = load()
    return min(counts, key=lambda slot: (len(counts[slot]), slot))
