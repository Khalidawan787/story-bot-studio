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
    import os

    if os.getenv("NIGHT_RUNS_BUILD_LAST_SLOT", "").strip().lower() in {"1", "on", "true", "yes"}             and minutes < 6 * 60 + 30:
        # The kids/stories bot: the last slot (22:30) is the one most often
        # lost, so the night runs until the 06:30-10:30 gap build it too (and
        # count it as overdue). A channel with today's video is still skipped.
        passed.add(len(SLOTS_UTC) - 1)
    # Before the day's first slot, a run is yesterday's last slot arriving late.
    return passed or {len(SLOTS_UTC) - 1}


def missed_late_slot(channel, hours_since_last_short: float | None, now: datetime | None = None) -> bool:
    """True when this run should also build a channel whose late slot was lost.

    A slow run holds the queue and GitHub cancels the runs waiting behind it,
    so the late UTC channels can get no video that day: the next run is
    already a new UTC day and only builds its own early slots. A run before
    the first daytime slot therefore also builds a channel whose slot has not
    come yet today when its last Short is more than 20 hours old. That channel
    then counts today's video as made and skips its own slot, so it never gets
    two. Used only with CATCH_UP_LATE_SLOTS=on (cli daily-all --slot auto).
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    minutes = now.hour * 60 + now.minute
    first_daytime = SLOTS_UTC[3][0] * 60 + SLOTS_UTC[3][1]
    if minutes >= first_daytime:
        return False
    hour, minute = SLOTS_UTC[channel_slot(channel)]
    if hour * 60 + minute <= minutes:
        return False  # its slot already came today; the normal rule covers it
    return hours_since_last_short is None or hours_since_last_short > 20


def _env_number(name: str) -> float:
    import os

    try:
        return float(os.getenv(name, "") or 0)
    except ValueError:
        return 0.0


def build_ahead() -> int:
    """BUILD_AHEAD_SLOTS: how many of today's later slots an automatic run builds
    too (the kids/stories bot: 9 = all the rest of the day; GitHub started only
    one or two runs a day, and channels whose slot fell in a dropped run got no
    video). Their videos still go out at their own release times. Unset = 0."""
    return max(0, int(_env_number("BUILD_AHEAD_SLOTS")))


def upcoming_slots(now: datetime | None = None, ahead: int | None = None) -> set[int]:
    """The next `ahead` slots of today after the current one."""
    ahead = build_ahead() if ahead is None else ahead
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    minutes = now.hour * 60 + now.minute
    later = [i for i, (h, m) in enumerate(SLOTS_UTC) if h * 60 + m > minutes]
    return set(later[:ahead])


def overdue_first(channels: list, now: datetime | None = None) -> list:
    """With BUILD_AHEAD_SLOTS: channels whose slot already passed first (they
    are behind), then the rest in slot order. Without it: unchanged."""
    if not build_ahead():
        return list(channels)
    due = due_slots(now)
    return sorted(channels, key=lambda c: (channel_slot(c) not in due, channel_slot(c)))


def out_of_time() -> bool:
    """True once this job has run RUN_BUDGET_MINUTES (JOB_STARTED, set by the
    workflow): no new channel is started, what is left goes to the next run.
    RUN_BUDGET_MINUTES unset or 0 = no budget."""
    import os
    import time

    budget = _env_number("RUN_BUDGET_MINUTES")
    if budget <= 0:
        return False
    try:
        started = float(os.environ["JOB_STARTED"])
    except (KeyError, ValueError):
        return False
    return time.time() - started > budget * 60


def wanted_slots(value: str | None) -> set[int] | None:
    """--slot as given on the command line: 'all' -> None, 'auto' -> due_slots()
    (and with BUILD_AHEAD_SLOTS the next ones of today too), '2' -> {2}."""
    wanted = str(value or "all").strip().lower()
    if wanted == "all":
        return None
    return (due_slots() | upcoming_slots()) if wanted == "auto" else {int(wanted)}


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
