"""A/B test of two thumbnails on a long video, decided by views.

YouTube's Analytics API gives no thumbnail impressions or click-through rate
(the videoThumbnailImpressions queries answer "query is not supported") and its
own "Test & Compare" has no API. So the test takes turns: card A is up for a
window, then card B, and so on, and the views the video gains while each card
is up decide.

Views fall off quickly after release, so a plain A-then-B would always favour
A. The order of the windows is the Thue-Morse sequence

    A B B A B A A B      8 windows of 6 hours = 48 hours

which cancels a straight-line fall in views and a curved one (any trend up to
the second degree) between the two cards, and gives each card every quarter
of the day once (window i covers quarter i mod 4), so the daily rhythm of the
audience cancels too. The decision compares the log of each window's view
rate (views per hour) after a fitted time trend is taken out (decide/_effect):
an exponential fall in views is a straight line in log space, so even the
steep first-day burst does not count for the card that was up first, and a
window that ran long because the bot runs only every 2 hours does not count
extra. Below MIN_VIEWS views in total A stays ("not enough views to tell");
so it does when the cards are within TIE_MARGIN or within the noise of the
counts ("too close to tell").

Only long (16:9) videos: the Shorts feed shows the video, not the thumbnail,
so a test there spends thumbnail quota for nothing. The clock starts when the
video is public; a scheduled or private video waits.

The run's files are gone after a GitHub run, so both cards are kept as image
bytes in the database (table ab_tests), which travels with the bot-state
branch, like thumbnail_memory does. While a test runs, active_test_card() says
which card should be on the video, so the thumbnail audit does not put card A
back during a B window; on every switch the card is also stored in
thumbnail_memory, so its checker agrees with what is shown.

Quota: videos.list (1 unit) when a window ends or while waiting for release;
thumbnails.set (50 units) only when the card really changes: 5 changes in
ABBABAAB and at most one more to put the winner back, at most 300 units a test.

    from src import ab_thumbnails
    b = ab_thumbnails.prepare_variant(lesson, channel, run_dir, thumbnail_path)
    ab_thumbnails.start(video_id, channel.id, thumbnail_path, b)
    ab_thumbnails.tick()           # once per run
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import settings

PATTERN = "ABBABAAB"         # Thue-Morse: cancels linear and quadratic decay
WINDOW_HOURS = 6.0
MIN_VIEWS = 30               # fewer views in all windows together: keep A
TIE_MARGIN = 0.05            # rates closer than 5%: keep A
MIN_DIFFERENCE = 5.0         # % of the card visibly changed; below this B is "the same card"
MAX_OVERDUE = timedelta(hours=24)   # a switch that cannot happen for this long ends the test
WAIT_FOR_RELEASE = timedelta(days=21)
KEEP_DAYS = 30               # card images of finished tests are dropped after this
TABLE = "ab_tests"
VARIANTS = "ab_variants"
ACTIVE = ("waiting", "running", "finishing")

_LOCK = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat()


def _parse(text) -> datetime | None:
    if not text:
        return None
    try:
        when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ storage

def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS {TABLE} (
               video_id TEXT PRIMARY KEY,
               channel TEXT NOT NULL,
               account TEXT NOT NULL DEFAULT 'main',
               a_card BLOB,
               b_card BLOB,
               created_at TEXT NOT NULL,
               started_at TEXT,
               phase TEXT NOT NULL,
               schedule TEXT NOT NULL,
               window_index INTEGER NOT NULL DEFAULT 0,
               window_ends_at TEXT,
               snapshots TEXT NOT NULL DEFAULT '[]',
               a_views INTEGER,
               b_views INTEGER,
               winner TEXT,
               result TEXT,
               note TEXT,
               finished_at TEXT)"""
    )
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS {VARIANTS} (
               a_path TEXT PRIMARY KEY,
               channel TEXT NOT NULL,
               image BLOB NOT NULL,
               made_at TEXT NOT NULL)"""
    )
    return conn


def _row(video_id: str):
    conn = _conn()
    try:
        return conn.execute(f"SELECT * FROM {TABLE} WHERE video_id = ?", (video_id,)).fetchone()
    finally:
        conn.close()


def _save(video_id: str, **fields) -> None:
    if not fields:
        return
    names = ", ".join(f"{name} = ?" for name in fields)
    with _LOCK:
        conn = _conn()
        try:
            conn.execute(f"UPDATE {TABLE} SET {names} WHERE video_id = ?", (*fields.values(), video_id))
            conn.commit()
        finally:
            conn.close()


def _key(path) -> str:
    try:
        return str(Path(path).resolve())
    except Exception:
        return str(path)


def _jpeg_bytes(path: Path) -> bytes | None:
    """The card as JPEG bytes, in its own shape (None when it cannot be read)."""
    from io import BytesIO

    from PIL import Image

    try:
        with Image.open(path) as image:
            buffer = BytesIO()
            image.convert("RGB").save(buffer, "JPEG", quality=90)
            return buffer.getvalue()
    except Exception:
        return None


def _card_file(video_id: str, letter: str, blob) -> Path | None:
    """A stored card written back to a file, for set_thumbnail and the audit."""
    if not blob:
        return None
    out = settings.root / "runs" / "ab_thumbnails" / f"{video_id}_{letter}.jpg"
    out.parent.mkdir(parents=True, exist_ok=True)
    data = bytes(blob)
    if not out.is_file() or out.read_bytes() != data:
        out.write_bytes(data)
    return out


def _landscape(path: Path) -> bool:
    from PIL import Image

    with Image.open(path) as image:
        return image.width > image.height


def _difference(a: Path, b: Path) -> float:
    """How much of card B is visibly different from card A, in percent.

    The share of pixels (at 160x90) whose grey level differs by more than 48:
    a re-saved copy of the same card is ~0, another headline on the same
    picture changes the text area (~10-25%), another picture most of the card.
    (A mean difference misses a headline change: it is a small part of the card.)
    """
    from PIL import Image, ImageChops

    with Image.open(a) as first, Image.open(b) as second:
        x = first.convert("L").resize((160, 90), Image.BILINEAR)
        y = second.convert("L").resize((160, 90), Image.BILINEAR)
    changed = sum(1 for value in ImageChops.difference(x, y).getdata() if value > 48)
    return 100.0 * changed / (160 * 90)


# ------------------------------------------------------------------ variant B

def _make_b(lesson, channel, work: Path, a_path: Path) -> Path | None:
    """Card B in the channel's style: another headline and/or another picture."""
    style = str(getattr(channel, "thumbnail_style", "") or "")
    out = work / "thumbnail_b.jpg"
    run_dir = work.parent
    if style == "map":
        from .map_thumbnail import compose

        # Another moment of the video (A uses 66% of it) and a fresh AI headline.
        video = run_dir / "video.mp4"
        frame = work / "frame_b.jpg"
        if video.is_file():
            import subprocess

            from .thumbnails import _ffmpeg

            probe = subprocess.run([_ffmpeg().replace("ffmpeg", "ffprobe"), "-v", "error", "-show_entries",
                                    "format=duration", "-of", "csv=p=0", str(video)],
                                   capture_output=True, text=True)
            try:
                at = float(probe.stdout.strip()) * 0.4
            except ValueError:
                at = 12.0
            subprocess.run([_ffmpeg(), "-y", "-ss", f"{at:.2f}", "-i", str(video), "-frames:v", "1",
                            "-q:v", "2", str(frame)], check=True, capture_output=True, text=True)
        elif (run_dir / "story.json").is_file() and (run_dir / "props.json").is_file():
            from .map_thumbnail import clean_frame

            story = json.loads((run_dir / "story.json").read_text(encoding="utf-8"))
            clean_frame(run_dir, float(story["seconds"]) * 0.4, frame)
        else:
            return None  # never a generic card on the map channel
        return compose(lesson.title, frame, out, vertical=False,
                       channel_id=str(getattr(channel, "id", "") or ""))
    if style in ("future", "mystery", "doodle"):
        # A new AI plan: other headline words and another picture.
        from .thumbnails import create_thumbnail

        return Path(create_thumbnail(lesson, None, out, channel, "long"))
    if style in ("space", "earth", "money", "ocean"):
        # Made by pipeline._topic_thumbnail; in its own folder so A's files stay.
        from .pipeline import _topic_thumbnail

        fallback = next((p for p in (run_dir / "article_photo.jpg", run_dir / "thumbnail_art.jpg")
                         if p.is_file()), None)
        made = _topic_thumbnail(lesson, channel, work, fallback, "long")
        return Path(made) if made else None
    if style:
        return None  # a designed look this module does not know how to vary
    from .verified_facts import is_verified_channel

    if is_verified_channel(channel):
        return None  # the real person's photo card; generic art would show a stranger
    from .thumbnails import create_thumbnail

    # Standard card: same headline, a new AI picture behind it.
    return Path(create_thumbnail(lesson, None, out, channel, "long"))


def prepare_variant(lesson, channel, run_dir, thumbnail_a, content_type: str = "long") -> Path | None:
    """Card B for an A/B test, made right after the normal thumbnail (A).

    Same channel style, visibly different (headline and/or picture). Kept in
    the database so a later run can still start the test. None on any problem:
    a test is a bonus and never holds up the video.
    """
    try:
        a_path = Path(thumbnail_a or "")
        if content_type == "short" or not a_path.is_file() or not _landscape(a_path):
            return None
        from .thumbnails import manual_thumbnail_for

        if manual_thumbnail_for(lesson):
            return None  # you chose this thumbnail yourself
        work = Path(run_dir) / "ab"
        work.mkdir(parents=True, exist_ok=True)
        from .style_match import style_ok
        from .thumbnail_check import check_thumbnail

        problem = "not made"
        for _ in range(2):  # an AI headline can come out the same; one more try
            made = _make_b(lesson, channel, work, a_path)
            if made is None or not Path(made).is_file():
                problem = "this channel's style cannot make a second card here"
                break
            made = Path(made)
            if not _landscape(made):
                problem = "card B is not 16:9"
                continue
            difference = _difference(a_path, made)
            if difference < MIN_DIFFERENCE:
                problem = f"card B looks the same as A (only {difference:.1f}% of it differs)"
                continue
            check = check_thumbnail(made)
            if not check.ok:
                problem = f"card B fails the thumbnail check: {check.summary}"
                continue
            styled, why = style_ok(made, channel)
            if not styled:
                problem = f"card B is off-style: {why}"
                continue
            final = work / "thumbnail_b_final.jpg"
            if made.resolve() != final.resolve():
                shutil.copy2(made, final)
            data = _jpeg_bytes(final)
            if not data:
                problem = "card B could not be read back"
                break
            with _LOCK:
                conn = _conn()
                try:
                    conn.execute(
                        f"""INSERT INTO {VARIANTS} (a_path, channel, image, made_at) VALUES (?, ?, ?, ?)
                           ON CONFLICT(a_path) DO UPDATE SET channel=excluded.channel,
                               image=excluded.image, made_at=excluded.made_at""",
                        (_key(a_path), str(getattr(channel, "id", "") or ""), data, _iso(_now())))
                    conn.commit()
                finally:
                    conn.close()
            print(f"[ab-test] card B ready ({difference:.0f}% of it differs from A): {final}")
            return final
        print(f"[ab-test] no card B: {problem}")
    except Exception as exc:
        print(f"[ab-test] no card B: {str(exc)[:200]}")
    return None


def variant_for(thumbnail_a) -> Path | None:
    """Card B stored by prepare_variant for this card A (e.g. for an upload made on a later run)."""
    conn = _conn()
    try:
        row = conn.execute(f"SELECT image FROM {VARIANTS} WHERE a_path = ?", (_key(thumbnail_a),)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    import hashlib

    name = hashlib.sha1(_key(thumbnail_a).encode("utf-8")).hexdigest()[:16]
    out = settings.root / "runs" / "ab_thumbnails" / "variants" / f"{name}.jpg"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(bytes(row["image"]))
    return out


# ------------------------------------------------------------------ YouTube

def _channel(channel_id: str, account: str | None):
    """The channel as seen by the login the video was uploaded with."""
    try:
        from .youtube_accounts import channel_for_account

        return channel_for_account(channel_id, account or "main")
    except Exception:
        from .channels import get_channel

        return get_channel(channel_id)


def _video_state(channel, video_id: str) -> dict | None:
    """{'privacy', 'publish_at', 'views'} of one video (1 unit), None when it is gone."""
    from .youtube_upload import _youtube

    youtube = _youtube(channel.client_secret_path, channel.token_path)
    items = youtube.videos().list(part="status,statistics", id=video_id).execute().get("items") or []
    if not items:
        return None
    status, stats = items[0].get("status") or {}, items[0].get("statistics") or {}
    return {"privacy": status.get("privacyStatus", ""), "publish_at": status.get("publishAt"),
            "views": int(stats.get("viewCount") or 0)}


def _set_card(channel, video_id: str, path: Path) -> None:
    from .youtube_upload import set_thumbnail

    set_thumbnail(video_id, path, attempts=2, client_secret_file=channel.client_secret_path,
                  token_file=channel.token_path)
    try:  # thumbnail_memory's checker must agree with what is up now
        from .thumbnail_memory import remember

        remember(video_id, channel, path)
    except Exception as exc:
        print(f"[ab-test] {video_id}: card not stored in thumbnail memory ({exc})")


def _allowed(channel_id: str) -> bool:
    from .pending_uploads import thumbnail_upload_allowed

    return thumbnail_upload_allowed(channel_id)


# ------------------------------------------------------------------ start

def _video_row(video_id: str):
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            """SELECT id, status, publish_at, COALESCE(content_type, 'short') AS content_type,
                      COALESCE(account, 'main') AS account
               FROM videos WHERE video_url LIKE ? ORDER BY id DESC LIMIT 1""",
            (f"%{video_id}%",),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


def _video_id(video_url_or_id: str) -> str:
    text = str(video_url_or_id or "")
    return text.split("v=", 1)[1].split("&", 1)[0] if "v=" in text else text.rsplit("/", 1)[-1]


def start(video_id: str, channel_id: str, a_path, b_path=None, account: str | None = None,
          pattern: str = PATTERN, window_hours: float = WINDOW_HOURS) -> str:
    """Record a test for a freshly uploaded long video whose card A is on.

    b_path None uses the card B that prepare_variant stored for a_path. The
    clock starts once the video is public (tick() checks). Returns a message.
    """
    video_id = _video_id(video_id)
    tag = f"[ab-test] {channel_id} {video_id}"
    try:
        if not video_id:
            return f"{tag}: no video id, no test"
        existing = _row(video_id)
        if existing is not None:
            return f"{tag}: a test already exists ({existing['phase']})"
        row = _video_row(video_id)
        if row is not None and row["content_type"] == "short":
            return f"{tag}: a Short, no test (the Shorts feed shows the video, not the thumbnail)"
        if not _allowed(str(channel_id)):
            return f"{tag}: this channel may not set thumbnails, no test"
        a_file = Path(a_path or "")
        if not a_file.is_file():
            from .thumbnail_memory import saved_card

            a_file = saved_card(video_id) or a_file
        b_file = Path(b_path) if b_path else variant_for(a_path) if a_path else None
        if not a_file.is_file() or b_file is None or not Path(b_file).is_file():
            return f"{tag}: card A or B is missing, no test"
        if not (_landscape(a_file) and _landscape(Path(b_file))):
            return f"{tag}: a card is not 16:9, no test (long videos only)"
        if len(pattern) < 2 or set(pattern) != {"A", "B"} or pattern[0] != "A":
            return f"{tag}: bad pattern {pattern!r}, no test"
        a_bytes, b_bytes = _jpeg_bytes(a_file), _jpeg_bytes(Path(b_file))
        if not a_bytes or not b_bytes:
            return f"{tag}: a card cannot be read, no test"
        account = account or (row["account"] if row is not None else None) or "main"
        schedule = json.dumps({"pattern": pattern, "window_hours": float(window_hours)})
        with _LOCK:
            conn = _conn()
            try:
                conn.execute(
                    f"""INSERT INTO {TABLE} (video_id, channel, account, a_card, b_card, created_at,
                                             phase, schedule, snapshots, note)
                       VALUES (?, ?, ?, ?, ?, ?, 'waiting', ?, '[]', 'waiting until the video is public')""",
                    (video_id, str(channel_id), account, a_bytes, b_bytes, _iso(_now()), schedule))
                if a_path:
                    conn.execute(f"DELETE FROM {VARIANTS} WHERE a_path = ?", (_key(a_path),))
                conn.commit()
            finally:
                conn.close()
        hours = len(pattern) * float(window_hours)
        return f"{tag}: A/B thumbnail test recorded ({pattern}, {hours:.0f} h once the video is public)"
    except Exception as exc:
        return f"{tag}: no test ({str(exc)[:200]})"


# ------------------------------------------------------------------ deciding

def _effect(points: list[tuple[float, float, int, bool]]) -> tuple[float, float]:
    """B's effect on the log of the view rate, and its standard error.

    points: (window midpoint in hours, window length in hours, views, is_B).
    Weighted least squares of log(views per hour) on

        1, t, t^2, sin(2 pi t / 24), cos(2 pi t / 24), is_B

    each window weighted by its views (a count of n has variance ~1/n in log).
    A falling view rate is a straight or curved line in log space (exponential
    decay is a straight one), so the time terms take it out; the two daily
    terms take out the audience's rhythm over the day, which the A/B order
    alone no longer cancels once windows drift with the 2-hourly runs. What is
    left in is_B is the card. Where a decay shape is not fully taken out
    (power-law, straight line to zero) the leftover favours A, the card that
    stays anyway. Simulated with ~900 views in 48 h over six decay shapes:
    equal cards crown B 0-4% of the time, a 30% worse B never wins, a 30%
    better B is found 12-93% of the time depending on the shape (see
    scratch/ab_model_compare2.py). Fewer windows get fewer terms.
    """
    import numpy as np

    t = np.array([p[0] for p in points], float)
    hours = np.array([p[1] for p in points], float)
    n = np.array([p[2] for p in points], float) + 0.5
    is_b = np.array([1.0 if p[3] else 0.0 for p in points])
    y = np.log(n / hours)
    scale = max(float(np.ptp(t)), 1.0)
    columns = [np.ones_like(t)]
    if len(points) >= 4:
        columns.append(t / scale)
    if len(points) >= 6:
        columns.append((t / scale) ** 2)
    if len(points) >= 8:
        columns += [np.sin(2 * np.pi * t / 24), np.cos(2 * np.pi * t / 24)]
    columns.append(is_b)
    X = np.column_stack(columns)
    XtW = X.T * n  # weights: inverse of the variance of log(n)
    cov = np.linalg.pinv(XtW @ X)
    beta = cov @ (XtW @ y)
    return float(beta[-1]), float(np.sqrt(max(cov[-1, -1], 0.0)))


def decide(windows: list[dict], min_views: int = MIN_VIEWS, margin: float = TIE_MARGIN) -> dict:
    """Winner from closed windows: {'winner', 'a_views', 'b_views', 'lift', 'result', ...}.

    Raw views per card are reported, but the decision is B's effect on the
    view rate with the trend over time taken out (_effect): the early burst
    of views must not count for whichever card was up first. B wins only when
    it is better by more than `margin` AND by more than the noise of the counts
    (1.64 standard errors, ~90% one-sided); otherwise A stays.
    """
    import math

    a_views = b_views = 0
    points = []
    first = None
    for window in windows:
        if window.get("views_end") is None:
            continue
        start, end = _parse(window["start"]), _parse(window["end"])
        first = first or start
        gained = max(0, int(window["views_end"]) - int(window["views_start"]))
        hours = max(0.25, (end - start).total_seconds() / 3600)
        middle = ((start - first).total_seconds() / 3600) + hours / 2
        points.append((middle, hours, gained, window["card"] == "B"))
        if window["card"] == "A":
            a_views += gained
        else:
            b_views += gained
    out = {"a_views": a_views, "b_views": b_views, "lift": None, "error": None}
    total = a_views + b_views
    if total < min_views:
        return {**out, "winner": "A",
                "result": f"not enough views to tell ({total} < {min_views}); A stays"}
    if not any(p[3] for p in points) or all(p[3] for p in points):
        return {**out, "winner": "A", "result": "only one card was measured; A stays"}
    effect, error = _effect(points)
    lift = math.exp(effect) - 1
    out.update(lift=round(lift, 4), error=round(error, 4))
    better = "B" if effect > 0 else "A"
    size = math.exp(abs(effect)) - 1
    if size < margin or abs(effect) < 1.64 * error:
        return {**out, "winner": "A",
                "result": (f"too close to tell (A {a_views} vs B {b_views} views; {better} "
                           f"{size * 100:.0f}% ahead after the time trend, within the noise); A stays")}
    return {**out, "winner": better,
            "result": (f"{better} wins (A {a_views} vs B {b_views} views; {better} gets "
                       f"{size * 100:.0f}% more views per hour after the time trend)")}


# ------------------------------------------------------------------ ticking

def _finish(row, windows: list[dict], channel, when: datetime, tag: str) -> str:
    """Decide (once), put the winner on if it is not up, mark the test done."""
    verdict = decide(windows)
    pattern = json.loads(row["schedule"])["pattern"]
    shown = pattern[-1]
    winner = row["winner"] or verdict["winner"]
    _save(row["video_id"], phase="finishing", winner=winner, result=verdict["result"],
          a_views=verdict["a_views"], b_views=verdict["b_views"], snapshots=json.dumps(windows),
          window_ends_at=None)
    if winner != shown:
        if not _allowed(row["channel"]):
            _save(row["video_id"], note="winner decided; channel may not set thumbnails now")
            return f"{tag}: {verdict['result']}; card {winner} goes on when thumbnails are allowed again"
        card = _card_file(row["video_id"], winner, row["a_card" if winner == "A" else "b_card"])
        try:
            _set_card(channel, row["video_id"], card)
        except Exception as exc:
            _save(row["video_id"], note=f"setting the winner failed: {str(exc)[:200]}")
            return f"{tag}: {verdict['result']}; setting card {winner} FAILED, tried again next run"
    _save(row["video_id"], phase="done", finished_at=_iso(when), note=None)
    return f"{tag}: done. {verdict['result']}"


def _tick_one(row, when: datetime) -> str | None:
    video_id = row["video_id"]
    tag = f"[ab-test] {row['channel']} {video_id}"
    schedule = json.loads(row["schedule"])
    pattern, hours = schedule["pattern"], float(schedule["window_hours"])
    windows: list[dict] = json.loads(row["snapshots"] or "[]")
    channel = _channel(row["channel"], row["account"])

    if row["phase"] == "finishing":
        return _finish(row, windows, channel, when, tag)

    if row["phase"] == "waiting":
        state = _video_state(channel, video_id)
        if state is None:
            _save(video_id, phase="aborted", finished_at=_iso(when), note="the video is gone")
            return f"{tag}: the video is gone; test dropped"
        release = _parse(state.get("publish_at"))
        if state["privacy"] != "public" or (release and release > when):
            if when - (_parse(row["created_at"]) or when) > WAIT_FOR_RELEASE:
                _save(video_id, phase="aborted", finished_at=_iso(when), note="never went public")
                return f"{tag}: still not public after {WAIT_FOR_RELEASE.days} days; test dropped"
            return None  # quietly waiting; checked again next run
        # Public: card A is on since the upload; the first window starts now.
        windows = [{"card": "A", "start": _iso(when), "views_start": state["views"],
                    "end": None, "views_end": None}]
        _save(video_id, phase="running", started_at=_iso(when), window_index=0,
              window_ends_at=_iso(when + timedelta(hours=hours)), snapshots=json.dumps(windows),
              note=None)
        return f"{tag}: video is public, test started with card A ({state['views']} views so far)"

    # running
    ends = _parse(row["window_ends_at"])
    if ends is None or when < ends:
        return None
    index = int(row["window_index"])
    last = index + 1 >= len(pattern)
    if not last and pattern[index + 1] != pattern[index] and not _allowed(row["channel"]):
        if when - ends > MAX_OVERDUE:
            _save(video_id, phase="aborted", finished_at=_iso(when),
                  note="thumbnails not allowed on the channel; test stopped")
            return f"{tag}: thumbnails not allowed for over a day; test stopped (card {pattern[index]} stays)"
        _save(video_id, note="switch waits: channel may not set thumbnails now")
        return f"{tag}: window over, but the channel may not set thumbnails now; waiting"
    state = _video_state(channel, video_id)
    if state is None:
        _save(video_id, phase="aborted", finished_at=_iso(when), note="the video is gone")
        return f"{tag}: the video is gone; test dropped"
    windows[index].update(end=_iso(when), views_end=state["views"])
    if last:
        return _finish(dict(row) | {"snapshots": json.dumps(windows)}, windows, channel, when, tag)
    following = pattern[index + 1]
    card = _card_file(video_id, following, row["a_card" if following == "A" else "b_card"])
    try:
        if following != pattern[index]:  # the same card again needs no set (and no 50 units)
            _set_card(channel, video_id, card)
    except Exception as exc:
        # The window simply goes on; the views it gains still belong to this card.
        windows[index].update(end=None, views_end=None)
        if when - ends > MAX_OVERDUE:
            _save(video_id, phase="aborted", finished_at=_iso(when), snapshots=json.dumps(windows),
                  note=f"switching failed for over a day: {str(exc)[:160]}")
            return f"{tag}: switching to {following} failed for over a day; test stopped"
        _save(video_id, note=f"switch to {following} failed: {str(exc)[:200]}")
        return f"{tag}: switch to card {following} FAILED ({str(exc)[:120]}); tried again next run"
    windows.append({"card": following, "start": _iso(when), "views_start": state["views"],
                    "end": None, "views_end": None})
    _save(video_id, window_index=index + 1, window_ends_at=_iso(when + timedelta(hours=hours)),
          snapshots=json.dumps(windows), note=None)
    gained = state["views"] - int(windows[index]["views_start"])
    return (f"{tag}: window {index + 1}/{len(pattern)} ({pattern[index]}) gained {gained} views; "
            f"card {following} is up now")


def tick(channel_ids=None, now: datetime | None = None) -> list[str]:
    """Advance every running test once (call once per run). Never raises."""
    when = now or _now()
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    messages: list[str] = []
    try:
        conn = _conn()
        try:
            rows = conn.execute(
                f"SELECT * FROM {TABLE} WHERE phase IN ({','.join('?' * len(ACTIVE))}) ORDER BY created_at",
                ACTIVE).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        return [f"[ab-test] tests could not be read: {exc}"]
    wanted = {str(c) for c in channel_ids} if channel_ids else None
    for row in rows:
        if wanted is not None and row["channel"] not in wanted:
            continue
        try:
            message = _tick_one(row, when)
        except Exception as exc:
            message = f"[ab-test] {row['channel']} {row['video_id']}: tick failed ({str(exc)[:200]}); tried again next run"
            try:
                _save(row["video_id"], note=f"tick failed: {str(exc)[:200]}")
            except Exception:
                pass
        if message:
            messages.append(message)
    try:
        prune()
    except Exception:
        pass
    return messages


# ------------------------------------------------------------------ for others

def active_test_card(video_id: str) -> Path | None:
    """The card that should be on this video now because of an A/B test.

    None when the video has no test (or it was dropped): the normal rules
    apply. While a test runs: the card of the current window (A while waiting
    for release). Once decided: the winner, so the audit never undoes it.
    """
    try:
        row = _row(_video_id(video_id))
        if row is None or row["phase"] == "aborted":
            return None
        if row["phase"] in ("finishing", "done"):
            letter = row["winner"] or "A"
        elif row["phase"] == "running":
            letter = json.loads(row["schedule"])["pattern"][int(row["window_index"])]
        else:
            letter = "A"
        return _card_file(row["video_id"], letter, row["a_card" if letter == "A" else "b_card"])
    except Exception:
        return None


def summary(channel_id: str, limit: int = 20) -> list[dict]:
    """Running and finished tests of one channel, newest first, for the dashboard."""
    conn = _conn()
    try:
        rows = conn.execute(
            f"""SELECT video_id, channel, phase, schedule, window_index, window_ends_at, snapshots,
                       a_views, b_views, winner, result, note, created_at, started_at, finished_at
                FROM {TABLE} WHERE channel = ? ORDER BY created_at DESC LIMIT ?""",
            (channel_id, limit)).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        try:
            out.append(_summary_row(row))
        except Exception as exc:  # one broken record must not empty the dashboard
            out.append({"video_id": row["video_id"], "phase": row["phase"], "windows": [],
                        "winner": row["winner"], "result": "", "note": f"unreadable test record: {exc}"})
    return out


def _summary_row(row) -> dict:
    schedule = json.loads(row["schedule"])
    windows = json.loads(row["snapshots"] or "[]")
    listed, totals = [], {"A": 0, "B": 0}
    for number, window in enumerate(windows, 1):
        gained = (None if window.get("views_end") is None
                  else max(0, int(window["views_end"]) - int(window["views_start"])))
        if gained is not None:
            totals[window["card"]] += gained
        listed.append({"number": number, "card": window["card"], "start": window["start"],
                       "end": window.get("end"), "views": gained})
    running = row["phase"] == "running"
    return {
        "video_id": row["video_id"],
        "url": f"https://www.youtube.com/watch?v={row['video_id']}",
        "phase": row["phase"],
        "pattern": schedule["pattern"],
        "window_hours": schedule["window_hours"],
        "window": int(row["window_index"]) + 1 if running else None,
        "windows_total": len(schedule["pattern"]),
        "showing": schedule["pattern"][int(row["window_index"])] if running else
                   (row["winner"] if row["phase"] in ("finishing", "done") else "A"),
        "next_switch": row["window_ends_at"] if running else None,
        "windows": listed,
        "a_views": row["a_views"] if row["a_views"] is not None else totals["A"],
        "b_views": row["b_views"] if row["b_views"] is not None else totals["B"],
        "winner": row["winner"],
        "result": row["result"] or "",
        "note": row["note"] or "",
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


def prune(days: int = KEEP_DAYS) -> int:
    """Drop card images of tests finished more than `days` ago, and unused variants."""
    since = _iso(_now() - timedelta(days=days))
    with _LOCK:
        conn = _conn()
        try:
            cleared = conn.execute(
                f"""UPDATE {TABLE} SET a_card = NULL, b_card = NULL
                    WHERE phase IN ('done', 'aborted') AND COALESCE(finished_at, created_at) < ?
                      AND (a_card IS NOT NULL OR b_card IS NOT NULL)""", (since,)).rowcount
            conn.execute(f"DELETE FROM {VARIANTS} WHERE made_at < ?", (_iso(_now() - timedelta(days=14)),))
            conn.commit()
        finally:
            conn.close()
    return int(cleared or 0)
