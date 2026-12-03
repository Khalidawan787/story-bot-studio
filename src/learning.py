"""Learning Brain: what this channel's own numbers say about hooks, visuals,
length and the next 30 days (F057, F058, F059, F064).

  F057 hooks    - each published video's hook (first narrated line, or the
                  first two when the first is very short) gets one type:
                  question, shocking_fact, number_stat, date_history,
                  direct_address, mystery_teaser, statement. Rules first;
                  only the unclear ones go to the AI, all in one call.
  F058 visuals  - per video, the share of scenes that are stock footage, AI
                  pictures, stock photos, archive pictures or map animation.
                  New videos: record_visuals() reads the run folder after the
                  render. Older ones are rebuilt from the Video QA storyboard
                  (video_qa table, from 1 Dec 2026) and, for every video, from
                  the "Credits:" block of the YouTube description (stock
                  footage creators = a lower bound on footage scenes).
  F059 length   - duration buckets per channel and kind, compared on average
                  % viewed, average view duration and age-adjusted views.
  F064 forecast - next 30 days' views and new subscribers: log-linear trend
                  on the last 4-8 weeks of daily numbers, range from a weekly
                  block bootstrap of the residuals, backtested on the 30 days
                  before. Never a promise.

Views are age-normalised two ways: views per day since publish, and an
"index" = a video's views / the median views of the channel's videos of the
same kind and age band (3-7, 7-14, 14-28, 28+ days). 1.0 = typical. Only
videos 3+ days old are compared.

prompt_note() hands the script writer hook and length advice only when the
evidence meets MIN_VIDEOS per compared group.

Tables (prefixed learning_, created on first use):
  learning_videos(video_id PK, ...)           one row per published video
  learning_view_snapshots(video_id, day, views)  daily view counts (age curves,
                                              and the forecast fallback)
  learning_visuals(job_id PK, ...)            visual mix per video
  learning_daily(channel, day, ...)           Analytics daily views/subs
  learning_reports(channel PK, created_at, json)
  learning_runs(channel PK, ran_at, message)  run() throttle (once a day)

Quota per channel and run: Data API videos.list 1 unit per 50 videos;
Analytics 2 queries + at most CURVES_PER_RUN retention curves; AI at most 1
call (hooks).
"""
from __future__ import annotations

import json
import math
import random
import re
import sqlite3
import statistics
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .config import settings

KINDS = ("short", "long")
MIN_VIDEOS = 8            # per compared group before anything is recommended
MIN_AGE_DAYS = 3
RUN_EVERY_HOURS = 20      # "once a day" with slack for the hourly schedule
CURVES_PER_RUN = 40       # Analytics retention-curve queries per channel and run
CURVE_MIN_VIEWS = 30
AI_HOOKS_PER_CALL = 80
HOOK_TYPES = ("question", "shocking_fact", "number_stat", "date_history",
              "direct_address", "mystery_teaser", "statement")
VISUAL_KINDS = ("stock_video", "ai_image", "stock_photo", "archive", "map")
SHORT_BUCKETS = ((0, 45, "<45s"), (45, 60, "45-60s"), (60, 75, "60-75s"), (75, 90, "75-90s"),
                 (90, 10 ** 6, "90s+"))
LONG_BUCKETS = ((0, 240, "<4 min"), (240, 360, "4-6 min"), (360, 480, "6-8 min"),
                (480, 600, "8-10 min"), (600, 900, "10-15 min"), (900, 10 ** 6, "15+ min"))
AGE_BANDS = ((3, 7), (7, 14), (14, 28), (28, 10 ** 6))
DEFAULT_WORDS_PER_SECOND = 2.6   # ~190 words in a 72 s Short (genre_topics.SHORT_SCENES)
FORECAST_DAYS = 30
FORECAST_MIN_DAYS = 21
FORECAST_FIT_DAYS = 56
MAX_DAILY_LOG_SLOPE = 0.05       # trend cap: at most ~5% growth/decline a day
CONFOUNDER_WARNING = (
    "Correlation, not cause: topic, title, thumbnail, publish time and the channel's age "
    "changed along with the visuals, so a difference here can come from any of them.")
_ID = re.compile(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})")


# ---------------------------------------------------------------- storage

def _connect() -> sqlite3.Connection:
    from .db import connect

    conn = connect()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS learning_videos ("
        " video_id TEXT PRIMARY KEY, channel TEXT NOT NULL, kind TEXT NOT NULL, db_id INTEGER,"
        " job_id TEXT, topic TEXT, title TEXT, published TEXT, duration REAL,"
        " views INTEGER, views_at TEXT, avg_view_pct REAL, avg_view_seconds REAL,"
        " hold_3s REAL, hold_at TEXT, hook_text TEXT, hook_type TEXT, hook_source TEXT,"
        " script_words INTEGER, credits_stock INTEGER, credits_archive INTEGER, updated_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS learning_view_snapshots ("
        " video_id TEXT NOT NULL, channel TEXT NOT NULL, day TEXT NOT NULL, views INTEGER NOT NULL,"
        " PRIMARY KEY (video_id, day))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS learning_visuals ("
        " job_id TEXT PRIMARY KEY, channel TEXT, video_id TEXT, source TEXT NOT NULL,"
        " scenes INTEGER, counts_json TEXT NOT NULL, scenes_json TEXT, recorded_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS learning_daily ("
        " channel TEXT NOT NULL, day TEXT NOT NULL, views INTEGER, subs_gained INTEGER,"
        " subs_lost INTEGER, source TEXT, PRIMARY KEY (channel, day))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS learning_reports ("
        " channel TEXT PRIMARY KEY, created_at TEXT NOT NULL, json TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS learning_runs (channel TEXT PRIMARY KEY, ran_at TEXT NOT NULL, message TEXT)"
    )
    return conn


def _read_conn(db_path=None) -> sqlite3.Connection | None:
    """Read-only connection (the dashboard's downloaded GitHub copy, or ours)."""
    path = Path(db_path) if db_path else settings.db_path
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(text) -> datetime | None:
    if not text:
        return None
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _channel(channel):
    if isinstance(channel, str):
        from .channels import get_channel

        return get_channel(channel)
    return channel


def _channel_id(channel) -> str:
    return channel if isinstance(channel, str) else str(getattr(channel, "id", ""))


def _median(values):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def _r(value, digits=1):
    return None if value is None else round(float(value), digits)


# ---------------------------------------------------------------- F057 hook rules

_QUESTION_START = re.compile(
    r"^(what|why|how|who|where|when|which|could|would|should|can|will|is|are|was|were|do|does|did|"
    r"has|have|had|ever wonder)\b", re.I)
_YOU = re.compile(r"\b(you|your|you're|yours|yourself|imagine|picture this)\b", re.I)
_YEAR = re.compile(r"\b(1[0-9]{3}|20[0-9]{2})\b|\b\d+\s*(BC|BCE|AD)\b|\b\d{1,2}(st|nd|rd|th)\s+century\b|"
                   r"\b(centuries|millennia|years|decades)\s+ago\b|\bin the (year|summer|winter|spring|autumn) of\b",
                   re.I)
# Dates written out for the voice: "On November seventeen", "In eighteen forty-eight",
# "In the winter of sixteen forty-two", "fourteen hundred and fifty-eight BC", "sixteenth-century".
_TEENS = r"(eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)"
_DATE_WORDS = re.compile(
    r"^(in|on|by|during)\s+(the\s+(year|summer|winter|spring|autumn|fall)\s+of\s+)?" + _TEENS + r"\b[\s-]+"
    r"(hundred|oh|o'|ten|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|\w+teen|one|two|three|four|"
    r"five|six|seven|eight|nine)\b"
    r"|^(on|in|by)\s+(january|february|march|april|may|june|july|august|september|october|november|december)\b"
    r"|\b(BC|BCE)\b|\b\w+[\s-]century\b", re.I)
_NUMBER = re.compile(r"\b\d[\d,.]*\s*(%|percent|million|billion|trillion|thousand|km|kilomet|mile|metre|meter|"
                     r"feet|foot|kg|tons?|tonnes?|degrees|times|x\b|hours?|minutes?|seconds?|days?|people|"
                     r"species|kilograms?)?|\b(two|three|four|five|six|seven|eight|nine|ten|twelve|twenty|"
                     r"thirty|fifty|hundred|hundreds|thousand|thousands|million|millions|billion|billions|half)\b",
                     re.I)
_MYSTERY = re.compile(r"\b(mystery|mysterious|secret|secrets|vanish\w*|disappear\w*|no one knows|nobody knows|"
                      r"unexplained|unsolved|hidden|lost|riddle|puzzle|baffl\w*|strange|stranger|"
                      r"never found|still don't know|remains unknown|what happened|cursed|unknown)\b", re.I)
_SHOCK = re.compile(r"\b(deadliest|largest|biggest|smallest|fastest|strongest|oldest|only|never|impossible|"
                    r"shocking|insane|incredible|terrifying|horrifying|killed|kill|deadly|survive\w*|"
                    r"can't|cannot|without|no other|nothing|explode\w*|destroy\w*|ever|most)\b", re.I)


def _first_sentence(text: str) -> str:
    parts = re.split(r"(?<=[.!?])\s+", text.strip(), maxsplit=1)
    return parts[0] if parts else text


def hook_text(lines: list[str]) -> str:
    """The hook: the first narrated line, plus the second when the first is under 6 words."""
    lines = [str(x).strip() for x in lines if str(x).strip()]
    if not lines:
        return ""
    if len(lines[0].split()) < 6 and len(lines) > 1:
        return f"{lines[0]} {lines[1]}"
    return lines[0]


def classify_hook(text: str) -> str | None:
    """One hook type by fixed rules, or None when the rules cannot tell
    (then the AI decides). Order matters: the form of the first sentence
    (question, "you", a date, a number) wins over its tone."""
    text = (text or "").strip()
    if not text:
        return None
    first = _first_sentence(text)
    words = first.split()
    if first.endswith("?") or (_QUESTION_START.match(first) and "?" in text[:len(first) + 2]):
        return "question"
    if _YOU.search(first):
        return "direct_address"
    head = " ".join(words[:6])
    if _YEAR.search(head) or _DATE_WORDS.search(head) or _DATE_WORDS.search(first[:40]):
        return "date_history"
    numbers = [n for n in (re.sub(r"[\s,.]+$", "", m.group(0)) for m in _NUMBER.finditer(first))
               if n and not re.fullmatch(r"1[0-9]{3}|20[0-9]{2}", n)]
    if numbers:
        return "number_stat"
    if _YEAR.search(first):
        return "date_history"
    mystery, shock = bool(_MYSTERY.search(first)), bool(_SHOCK.search(first))
    if mystery and not shock:
        return "mystery_teaser"
    if shock and not mystery:
        return "shocking_fact"
    return None     # both or neither: tone decides -> AI


def _ai_classify(hooks: dict[str, str]) -> dict[str, str]:
    """One batched AI call for unclear hooks. {video_id: type}; {} on failure."""
    if not hooks:
        return {}
    from .genre_topics import _script_json

    items = [{"id": k, "hook": v[:220]} for k, v in list(hooks.items())[:AI_HOOKS_PER_CALL]]
    prompt = (
        "Classify the opening line (hook) of each YouTube video into exactly ONE type:\n"
        "- question: asks the viewer a question\n"
        "- shocking_fact: states a surprising, extreme or hard-to-believe fact\n"
        "- number_stat: leads with a number, size or statistic\n"
        "- date_history: opens on a date or a moment in history\n"
        "- direct_address: speaks to the viewer ('you', 'imagine')\n"
        "- mystery_teaser: teases a secret, mystery or unanswered puzzle\n"
        "- statement: a plain descriptive statement, none of the above\n\n"
        f"HOOKS (JSON): {json.dumps(items, ensure_ascii=False)}\n\n"
        'Return ONLY JSON: {"types": {"<id>": "<type>", ...}}'
    )
    try:
        data = _script_json(prompt)
    except Exception as exc:
        print(f"[learning] hook AI unavailable: {str(exc)[:160]}")
        return {}
    types = (data or {}).get("types") if isinstance(data, dict) else None
    if not isinstance(types, dict):
        return {}
    return {str(k): str(v).strip().lower() for k, v in types.items()
            if str(k) in hooks and str(v).strip().lower() in HOOK_TYPES}


def _script_lines(channel, topic: str) -> list[str]:
    from .lessons import load_lesson_for

    lesson = load_lesson_for(channel, topic)
    return [str(s.line).strip() for s in lesson.scenes if s.line and str(s.line).strip()]


# ---------------------------------------------------------------- F058 visuals

_AI_MARKERS = (".pollinations", ".cloudflare", ".google", ".ai", ".openai")


def _scene_numbers(run_dir: Path) -> list[int]:
    found = set()
    for pattern in ("scene_[0-9][0-9].mp4", "scene_[0-9][0-9]_line.txt", "voice_scene_[0-9][0-9].mp3",
                    "clip_scene_[0-9][0-9]*.mp4", "line_[0-9][0-9].mp3"):
        for path in run_dir.glob(pattern):
            m = re.search(r"(\d{2})", path.name)
            if m:
                found.add(int(m.group(1)) + (1 if path.name.startswith("line_") else 0))
    return sorted(n for n in found if n > 0)


def _scene_visual(run_dir: Path, number: int, no_stock: set[str], manifest: dict) -> str:
    stem = f"scene_{number:02}"
    gen = run_dir / "gen"
    if stem not in no_stock:
        clips = [run_dir / f"clip_{stem}.mp4", *run_dir.glob(f"clip_{stem}_*.mp4")]
        if any(p.exists() for p in clips):
            if (gen / f"clip_{stem}.wikimedia.json").exists() and not (run_dir / f"clip_{stem}.pexels.json").exists():
                return "archive"
            return "stock_video"
    entry = manifest.get(str(number)) if isinstance(manifest, dict) else None
    pictures = []
    if gen.exists():
        pictures = [p for p in gen.glob(f"*_{number:02}_fresh_*")
                    if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]
    if entry and entry.get("path"):
        pictures.insert(0, Path(str(entry["path"])))
    for picture in pictures:
        if any(Path(str(picture) + m).exists() for m in _AI_MARKERS):
            return "ai_image"
        if Path(str(picture) + ".pexels").exists() or Path(str(picture) + ".pexels.json").exists():
            return "stock_photo"
        if (Path(str(picture) + ".wikimedia").exists() or Path(str(picture) + ".wikimedia.json").exists()
                or Path(str(picture) + ".openverse").exists() or Path(str(picture) + ".openverse.json").exists()):
            return "archive"
    if gen.exists() and list(gen.glob(f"*{stem}*.wikimedia.json")):
        return "archive"
    return "ai_image"


def _counts(kinds: list[str]) -> dict:
    return {k: kinds.count(k) for k in VISUAL_KINDS if kinds.count(k)}


def record_visuals(run_dir, job_id: str, channel_id: str) -> dict:
    """Store what each scene of a finished video showed (call after render,
    before the run folder is cleaned). Never raises; returns the counts."""
    try:
        run_dir = Path(run_dir)
        channel = None
        try:
            channel = _channel(channel_id)
        except Exception:
            pass
        numbers = _scene_numbers(run_dir)
        if getattr(channel, "visuals", "") == "map" or (run_dir / "map_silent.mp4").exists():
            kinds = ["map"] * max(1, len(numbers))
        else:
            try:
                no_stock = set(json.loads((run_dir / "no_stock_scenes.json").read_text(encoding="utf-8")))
            except Exception:
                no_stock = set()
            try:
                manifest = json.loads((run_dir / "gen" / "scene_pictures.json").read_text(encoding="utf-8"))
            except Exception:
                manifest = {}
            kinds = [_scene_visual(run_dir, n, no_stock, manifest) for n in numbers]
        if not kinds:
            return {}
        counts = _counts(kinds)
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO learning_visuals (job_id, channel, video_id, source, scenes, counts_json, "
                "scenes_json, recorded_at) VALUES (?, ?, NULL, 'run_dir', ?, ?, ?, ?)",
                (str(job_id), str(channel_id), len(kinds), json.dumps(counts), json.dumps(kinds),
                 _now().isoformat(timespec="seconds")))
            conn.commit()
        finally:
            conn.close()
        return counts
    except Exception as exc:
        print(f"[learning] visuals not recorded: {str(exc)[:160]}")
        return {}


def _visuals_from_qa(conn: sqlite3.Connection, channel) -> int:
    """Rebuild the mix from the Video QA storyboards (latest check per job).
    QA calls every non-footage, non-archive picture a 'generated picture', so
    stock photos count as AI pictures here (approximate)."""
    try:
        rows = conn.execute("SELECT job_id, report FROM video_qa WHERE channel = ? ORDER BY id",
                            (channel.id,)).fetchall()
    except sqlite3.Error:
        return 0
    latest = {}
    for job_id, report in rows:
        latest[job_id] = report
    have = {r[0] for r in conn.execute("SELECT job_id FROM learning_visuals WHERE source = 'run_dir'")}
    is_map = getattr(channel, "visuals", "") == "map"
    added = 0
    for job_id, report in latest.items():
        if not job_id or job_id in have:
            continue
        try:
            board = json.loads(report).get("storyboard") or []
        except Exception:
            continue
        if not board:
            continue
        names = {"stock video": "stock_video", "archive picture": "archive", "generated picture": "ai_image"}
        kinds = ["map" if is_map else names.get(str(s.get("visual")), "ai_image") for s in board]
        conn.execute(
            "INSERT OR REPLACE INTO learning_visuals (job_id, channel, video_id, source, scenes, counts_json, "
            "scenes_json, recorded_at) VALUES (?, ?, NULL, 'qa_storyboard', ?, ?, ?, ?)",
            (job_id, channel.id, len(kinds), json.dumps(_counts(kinds)), json.dumps(kinds),
             _now().isoformat(timespec="seconds")))
        added += 1
    conn.commit()
    return added


def _credits(description: str) -> tuple[int, int]:
    """(stock-footage creators, archive pictures) in the description's Credits block."""
    block = description.split("Credits:", 1)[1] if "Credits:" in (description or "") else ""
    stock = archive = 0
    for line in block.splitlines():
        line = line.strip()
        if not line.startswith("- "):
            continue
        if "Stock footage" in line:
            stock += 1
        elif "Thumbnail photo" in line or re.search(r"music|audio|\.ogg|\.mp3|map_|natural earth", line, re.I):
            continue
        else:
            archive += 1
    return stock, archive


# ---------------------------------------------------------------- data collection

def _published_videos(channel_id: str) -> list[dict]:
    conn = _connect()
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, job_id, topic, title, video_url, content_type, publish_at, upload_date FROM videos "
            "WHERE channel = ? AND COALESCE(video_url, '') != '' ORDER BY id", (channel_id,)).fetchall()
    finally:
        conn.close()
    now, out, seen = _now(), [], set()
    for row in rows:
        match = _ID.search(row["video_url"] or "")
        published = _parse_time(row["publish_at"]) or _parse_time(row["upload_date"])
        if not match or not published or published > now:
            continue
        vid = match.group(1)
        if vid in seen:
            continue
        seen.add(vid)
        out.append({"video_id": vid, "db_id": row["id"], "job_id": row["job_id"], "topic": row["topic"],
                    "title": str(row["title"] or "").split(" | ")[0],
                    "kind": "long" if (row["content_type"] or "short") == "long" else "short",
                    "published": published.isoformat()})
    return out


def _data_api(channel, ids: list[str]) -> dict[str, dict]:
    from .retention import _iso_seconds
    from .youtube_upload import _youtube

    youtube = _youtube(channel.client_secret_path, channel.token_path)
    out = {}
    for i in range(0, len(ids), 50):
        resp = youtube.videos().list(part="statistics,contentDetails,snippet",
                                     id=",".join(ids[i:i + 50])).execute()
        for item in resp.get("items", []):
            stock, archive = _credits(item.get("snippet", {}).get("description", ""))
            out[item["id"]] = {
                "views": int(item.get("statistics", {}).get("viewCount", 0) or 0),
                "duration": _iso_seconds(item.get("contentDetails", {}).get("duration", "")),
                "credits_stock": stock, "credits_archive": archive,
            }
    return out


def _analytics(channel, videos: list[dict], known_holds: dict) -> dict:
    """Per-video averages, daily channel numbers, and 3 s holds for videos
    that lack one. At most 2 + CURVES_PER_RUN queries."""
    from .retention import _at, _rows, _services

    analytics, _yt = _services(channel)
    today = date.today()
    out: dict = {"stats": {}, "daily": [], "holds": {}, "queries": 0, "errors": []}
    if videos:
        start = max(min(v["published"][:10] for v in videos), (today - timedelta(days=365)).isoformat())
        try:
            out["stats"] = {str(r.get("video")): r for r in _rows(analytics.reports().query(
                ids="channel==MINE", startDate=start, endDate=today.isoformat(),
                metrics="views,averageViewDuration,averageViewPercentage",
                dimensions="video", sort="-views", maxResults=200).execute())}
        except Exception as exc:
            out["errors"].append(f"video stats: {str(exc)[:120]}")
        out["queries"] += 1
    try:
        out["daily"] = _rows(analytics.reports().query(
            ids="channel==MINE", startDate=(today - timedelta(days=120)).isoformat(),
            endDate=today.isoformat(), metrics="views,subscribersGained,subscribersLost",
            dimensions="day", sort="day").execute())
    except Exception as exc:
        out["errors"].append(f"daily: {str(exc)[:120]}")
    out["queries"] += 1
    now = _now()
    todo = []
    for v in videos:
        age = (now - _parse_time(v["published"])).total_seconds() / 86400
        views = int((out["stats"].get(v["video_id"]) or {}).get("views") or v.get("views") or 0)
        if age < MIN_AGE_DAYS or views < CURVE_MIN_VIEWS or not v.get("duration"):
            continue
        held_at = _parse_time(known_holds.get(v["video_id"]))
        # One fetch after 3 days; one refresh a week later while the video is young.
        if held_at and (now - held_at < timedelta(days=7) or age > 35):
            continue
        todo.append((0 if not held_at else 1, -views, v))
    for _p, _v, v in sorted(todo, key=lambda t: (t[0], t[1]))[:CURVES_PER_RUN]:
        try:
            rows = _rows(analytics.reports().query(
                ids="channel==MINE", startDate=v["published"][:10], endDate=today.isoformat(),
                metrics="audienceWatchRatio", dimensions="elapsedVideoTimeRatio",
                filters=f"video=={v['video_id']}").execute())
        except Exception as exc:
            out["errors"].append(f"curve {v['video_id']}: {str(exc)[:100]}")
            out["queries"] += 1
            continue
        out["queries"] += 1
        curve = sorted((float(r["elapsedVideoTimeRatio"]), float(r["audienceWatchRatio"])) for r in rows)
        if len(curve) >= 10:
            out["holds"][v["video_id"]] = round(_at(curve, 3.0 / v["duration"]) * 100, 1)
    return out


def _retention_holds(conn, channel_id: str) -> dict[str, float]:
    """3 s holds retention.py already measured (when that table exists)."""
    try:
        rows = conn.execute("SELECT video_id, json FROM retention_videos WHERE channel = ?", (channel_id,)).fetchall()
    except sqlite3.Error:
        return {}
    out = {}
    for vid, raw in rows:
        try:
            hold = json.loads(raw).get("hold_3s")
        except Exception:
            continue
        if hold is not None:
            out[vid] = float(hold)
    return out


def refresh_channel(channel) -> dict:
    """Collect everything for one channel and store it. Returns counters."""
    channel = _channel(channel)
    info: dict = {"channel": channel.id, "videos": 0, "analytics": False, "ai_calls": 0, "errors": []}
    videos = _published_videos(channel.id)
    info["videos"] = len(videos)
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        stored = {r["video_id"]: dict(r) for r in conn.execute(
            "SELECT * FROM learning_videos WHERE channel = ?", (channel.id,))}
    finally:
        conn.close()
    for v in videos:
        old = stored.get(v["video_id"]) or {}
        for key in ("hook_text", "hook_type", "hook_source", "hold_3s", "hold_at", "script_words",
                    "avg_view_pct", "avg_view_seconds", "duration", "views", "views_at",
                    "credits_stock", "credits_archive"):
            v[key] = old.get(key)
    # Data API: views, duration, description credits (1 unit per 50 videos).
    if videos and channel.token_path.exists():
        try:
            api = _data_api(channel, [v["video_id"] for v in videos])
            stamp = _now().isoformat(timespec="seconds")
            for v in videos:
                if v["video_id"] in api:
                    v.update(api[v["video_id"]])
                    v["views_at"] = stamp
        except Exception as exc:
            info["errors"].append(f"Data API: {str(exc)[:160]}")
    # Analytics (when connected).
    daily = []
    try:
        from .youtube_analytics import is_connected

        connected = is_connected(channel)
    except Exception:
        connected = False
    if connected:
        try:
            got = _analytics(channel, videos, {v["video_id"]: v.get("hold_at") for v in videos if v.get("hold_3s") is not None})
            info["analytics"] = True
            info["analytics_queries"] = got["queries"]
            info["errors"] += got["errors"]
            stamp = _now().isoformat(timespec="seconds")
            for v in videos:
                row = got["stats"].get(v["video_id"])
                if row:
                    v["avg_view_pct"] = float(row.get("averageViewPercentage") or 0)
                    v["avg_view_seconds"] = float(row.get("averageViewDuration") or 0)
                if v["video_id"] in got["holds"]:
                    v["hold_3s"], v["hold_at"] = got["holds"][v["video_id"]], stamp
            daily = got["daily"]
        except Exception as exc:
            info["errors"].append(f"Analytics: {str(exc)[:160]}")
    # Hooks: rules, then one AI call for the unclear ones.
    unclear = {}
    for v in videos:
        if v.get("hook_type") and v.get("hook_text"):
            continue
        try:
            lines = _script_lines(channel, v["topic"])
        except Exception:
            lines = []
        if not lines:
            continue
        v["script_words"] = sum(len(x.split()) for x in lines)
        v["hook_text"] = hook_text(lines)
        kind = classify_hook(v["hook_text"])
        if kind:
            v["hook_type"], v["hook_source"] = kind, "rule"
        else:
            unclear[v["video_id"]] = v["hook_text"]
    if unclear:
        info["ai_calls"] += 1
        answers = _ai_classify(unclear)
        for v in videos:
            if v["video_id"] in unclear:
                if v["video_id"] in answers:
                    v["hook_type"], v["hook_source"] = answers[v["video_id"]], "ai"
                else:
                    v["hook_type"], v["hook_source"] = None, None   # tried again next run
    info["hooks_ai"] = len(unclear)
    # Store.
    conn = _connect()
    try:
        holds = _retention_holds(conn, channel.id)
        stamp = _now().isoformat(timespec="seconds")
        today = date.today().isoformat()
        for v in videos:
            if v.get("hold_3s") is None and v["video_id"] in holds:
                v["hold_3s"] = holds[v["video_id"]]
            conn.execute(
                "INSERT OR REPLACE INTO learning_videos (video_id, channel, kind, db_id, job_id, topic, title, "
                "published, duration, views, views_at, avg_view_pct, avg_view_seconds, hold_3s, hold_at, "
                "hook_text, hook_type, hook_source, script_words, credits_stock, credits_archive, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (v["video_id"], channel.id, v["kind"], v["db_id"], v["job_id"], v["topic"], v["title"],
                 v["published"], v.get("duration"), v.get("views"), v.get("views_at"), v.get("avg_view_pct"),
                 v.get("avg_view_seconds"), v.get("hold_3s"), v.get("hold_at"), v.get("hook_text"),
                 v.get("hook_type"), v.get("hook_source"), v.get("script_words"), v.get("credits_stock"),
                 v.get("credits_archive"), stamp))
            if v.get("views") is not None and v.get("views_at"):
                conn.execute("INSERT OR REPLACE INTO learning_view_snapshots (video_id, channel, day, views) "
                             "VALUES (?, ?, ?, ?)", (v["video_id"], channel.id, today, int(v["views"])))
        for row in daily:
            conn.execute("INSERT OR REPLACE INTO learning_daily (channel, day, views, subs_gained, subs_lost, source) "
                         "VALUES (?, ?, ?, ?, ?, 'analytics')",
                         (channel.id, str(row.get("day")), int(row.get("views") or 0),
                          int(row.get("subscribersGained") or 0), int(row.get("subscribersLost") or 0)))
        conn.commit()
        info["visuals_rebuilt"] = _visuals_from_qa(conn, channel)
    finally:
        conn.close()
    return info


# ---------------------------------------------------------------- analysis helpers

def _age_days(v: dict, now: datetime) -> float:
    published = _parse_time(v.get("published"))
    return (now - published).total_seconds() / 86400 if published else 0.0


def _with_norms(videos: list[dict]) -> list[dict]:
    """Adds age, views_per_day and index (views / median of same kind and age band).
    Keeps only videos MIN_AGE_DAYS+ old with a view count."""
    now = _now()
    out = []
    for v in videos:
        v = dict(v)
        v["age"] = _age_days(v, now)
        if v["age"] < MIN_AGE_DAYS or v.get("views") is None:
            continue
        v["views_per_day"] = v["views"] / v["age"]
        out.append(v)
    for kind in KINDS:
        group = [v for v in out if v["kind"] == kind]
        all_vpd = _median([v["views_per_day"] for v in group]) or 0
        for lo, hi in AGE_BANDS:
            band = [v for v in group if lo <= v["age"] < hi]
            med = _median([v["views"] for v in band]) if len(band) >= 4 else None
            for v in band:
                if med:
                    v["index"] = v["views"] / med
                else:   # band too small: compare views per day with the whole kind
                    v["index"] = (v["views_per_day"] / all_vpd) if all_vpd else None
    return out


def _group_stats(group: list[dict]) -> dict:
    holds = [v["hold_3s"] for v in group if v.get("hold_3s") is not None]
    avp = [v["avg_view_pct"] for v in group if v.get("avg_view_pct")]
    avs = [v["avg_view_seconds"] for v in group if v.get("avg_view_seconds")]
    return {
        "n": len(group),
        "median_views_per_day": _r(_median([v["views_per_day"] for v in group])),
        "median_index": _r(_median([v.get("index") for v in group]), 2),
        "median_views": _r(_median([v["views"] for v in group]), 0),
        "median_hold_3s": _r(_median(holds)), "n_hold": len(holds),
        "median_avg_view_pct": _r(_median(avp)), "n_avg_view_pct": len(avp),
        "median_avg_view_seconds": _r(_median(avs)), "n_avg_view_seconds": len(avs),
    }


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float | None:
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pairs) < 5:
        return None
    rx, ry = _ranks([p[0] for p in pairs]), _ranks([p[1] for p in pairs])
    mx, my = statistics.mean(rx), statistics.mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return round(num / den, 2) if den else None


# ---------------------------------------------------------------- F057 analysis

def _hooks_report(videos: list[dict]) -> dict:
    out = {}
    for kind in KINDS:
        all_kind = [v for v in videos if v["kind"] == kind]
        if not all_kind:
            continue
        ready = [v for v in _with_norms(all_kind) if v.get("hook_type")]
        types = {}
        for t in HOOK_TYPES:
            group = [v for v in ready if v["hook_type"] == t]
            total = sum(1 for v in all_kind if v.get("hook_type") == t)
            if total:
                types[t] = {"total": total, **_group_stats(group)}
        enough = {t: s for t, s in types.items() if s["n"] >= MIN_VIDEOS and s["median_index"] is not None}
        verdict = {"prefer": [], "avoid": [], "enough_data": len(enough) >= 2}
        if verdict["enough_data"]:
            ranked = sorted(enough, key=lambda t: enough[t]["median_index"], reverse=True)
            best, worst = ranked[0], ranked[-1]
            # Both normalisations must agree: 25%+ on the age-band index and
            # 15%+ on plain views per day.
            if (enough[best]["median_index"] >= 1.25 * enough[worst]["median_index"]
                    and (enough[best]["median_views_per_day"] or 0)
                    >= 1.15 * (enough[worst]["median_views_per_day"] or 0)):
                verdict["prefer"] = [best]
                verdict["avoid"] = [worst]
        else:
            lean = sorted(((t, s) for t, s in types.items() if s["n"] >= 3 and s["median_index"] is not None),
                          key=lambda x: x[1]["median_index"], reverse=True)
            verdict["leans"] = [t for t, _s in lean]
        out[kind] = {"types": types, "classified": sum(1 for v in all_kind if v.get("hook_type")),
                     "videos": len(all_kind), "compared": len(ready), "verdict": verdict}
    return out


# ---------------------------------------------------------------- F058 analysis

def _visuals_report(conn, channel_id: str, videos: list[dict]) -> dict:
    by_job = {}
    for row in conn.execute("SELECT job_id, source, scenes, counts_json FROM learning_visuals WHERE channel = ?",
                            (channel_id,)):
        by_job[row[0]] = {"source": row[1], "scenes": row[2], "counts": json.loads(row[3])}
    out = {"warning": CONFOUNDER_WARNING}
    for kind in KINDS:
        all_kind = [v for v in videos if v["kind"] == kind]
        if not all_kind:
            continue
        normed = {v["video_id"]: v for v in _with_norms(all_kind)}
        mixed, sources = [], {"run_dir": 0, "qa_storyboard": 0}
        share_sum = {k: 0.0 for k in VISUAL_KINDS}
        for v in all_kind:
            mix = by_job.get(v.get("job_id"))
            if not mix or not mix["scenes"]:
                continue
            sources[mix["source"]] = sources.get(mix["source"], 0) + 1
            shares = {k: mix["counts"].get(k, 0) / mix["scenes"] for k in VISUAL_KINDS}
            for k in VISUAL_KINDS:
                share_sum[k] += shares[k]
            if v["video_id"] in normed:
                mixed.append({**normed[v["video_id"]], **{f"share_{k}": s for k, s in shares.items()}})
        n_mix = sum(sources.values())
        section: dict = {
            "videos": len(all_kind), "with_scene_mix": n_mix, "sources": sources,
            "avg_share": {k: round(share_sum[k] / n_mix, 2) for k in VISUAL_KINDS if n_mix and share_sum[k]},
            "compared": len(mixed),
        }
        if mixed:
            section["spearman_stock_video_share"] = {
                "vs_index": spearman([v["share_stock_video"] for v in mixed], [v.get("index") for v in mixed]),
                "vs_avg_view_pct": spearman([v["share_stock_video"] for v in mixed],
                                            [v.get("avg_view_pct") for v in mixed]),
                "vs_hold_3s": spearman([v["share_stock_video"] for v in mixed], [v.get("hold_3s") for v in mixed]),
            }
            heavy = [v for v in mixed if v["share_stock_video"] >= 0.5]
            light = [v for v in mixed if v["share_stock_video"] < 0.5]
            section["footage_heavy"] = _group_stats(heavy)
            section["footage_light"] = _group_stats(light)
            section["enough_data"] = len(heavy) >= MIN_VIDEOS and len(light) >= MIN_VIDEOS
        # Every video: footage credited in the description or not (lower bound, approximate).
        credited = [v for v in normed.values() if v.get("credits_stock") is not None]
        with_f = [v for v in credited if (v.get("credits_stock") or 0) > 0]
        without = [v for v in credited if not v.get("credits_stock")]
        section["by_description_credits"] = {
            "with_stock_footage": _group_stats(with_f), "without_stock_footage": _group_stats(without),
            "enough_data": len(with_f) >= MIN_VIDEOS and len(without) >= MIN_VIDEOS,
            "spearman_footage_creators_vs_index": spearman([v.get("credits_stock") for v in credited],
                                                           [v.get("index") for v in credited]),
        }
        out[kind] = section
    return out


# ---------------------------------------------------------------- F059 analysis

def _bucket(seconds: float, kind: str) -> str | None:
    for lo, hi, name in (SHORT_BUCKETS if kind == "short" else LONG_BUCKETS):
        if lo <= seconds < hi:
            return name
    return None


def _words_per_second(videos: list[dict]) -> float:
    rates = [v["script_words"] / v["duration"] for v in videos
             if v["kind"] == "short" and v.get("script_words") and (v.get("duration") or 0) > 20]
    rate = _median(rates)
    return round(rate, 2) if rate and 1.5 <= rate <= 4.0 else DEFAULT_WORDS_PER_SECOND


def _length_report(videos: list[dict]) -> dict:
    out = {}
    for kind in KINDS:
        ready = [v for v in _with_norms([v for v in videos if v["kind"] == kind]) if v.get("duration")]
        if not ready:
            continue
        buckets = {}
        order = [b[2] for b in (SHORT_BUCKETS if kind == "short" else LONG_BUCKETS)]
        for name in order:
            group = [v for v in ready if _bucket(v["duration"], kind) == name]
            if group:
                buckets[name] = _group_stats(group)
        compared = {b: s for b, s in buckets.items() if s["n"] >= MIN_VIDEOS and s["median_index"] is not None}
        section: dict = {"buckets": buckets, "compared": len(ready), "recommendation": None}
        if len(compared) >= 2:
            ranked = sorted(compared, key=lambda b: compared[b]["median_index"], reverse=True)
            best, second = ranked[0], ranked[1]
            if compared[best]["median_index"] >= 1.15 * compared[second]["median_index"]:
                section["recommendation"] = best
                section["note"] = (f"{best} videos get {compared[best]['median_index']}x the usual views for their "
                                   f"age vs {compared[second]['median_index']}x for {second} "
                                   f"({compared[best]['n']} vs {compared[second]['n']} videos).")
            else:
                section["note"] = "Buckets with enough videos get about the same views for their age; no length change suggested."
            section["note"] += " Avg % viewed: " + ", ".join(
                f"{b} {s['median_avg_view_pct']}%" for b, s in compared.items() if s.get("median_avg_view_pct")) + "."
        else:
            lean = sorted(((b, s) for b, s in buckets.items() if s["n"] >= 3 and s["median_index"] is not None),
                          key=lambda x: x[1]["median_index"], reverse=True)
            section["note"] = "Not enough data (need 8+ videos in at least two length buckets)."
            if len(lean) >= 2:
                section["leans_to"] = lean[0][0]
                section["note"] += (f" The data leans to {lean[0][0]} ({lean[0][1]['median_index']}x, "
                                    f"{lean[0][1]['n']} videos) over {lean[-1][0]} "
                                    f"({lean[-1][1]['median_index']}x, {lean[-1][1]['n']} videos).")
        out[kind] = section
    return out


# ---------------------------------------------------------------- F064 forecast

def _ols(ts: list[float], ys: list[float]) -> tuple[float, float]:
    mt, my = statistics.mean(ts), statistics.mean(ys)
    den = sum((t - mt) ** 2 for t in ts)
    b = sum((t - mt) * (y - my) for t, y in zip(ts, ys)) / den if den else 0.0
    return my - b * mt, b


SPARSE_DAILY_MEDIAN = 5   # below this a day is mostly 0/1/2: no trend, resample whole weeks


def _model(series: list[float]) -> str:
    return "flat_weeks" if (_median(series) or 0) < SPARSE_DAILY_MEDIAN else "log_linear"


def _simulate(series: list[float], horizon: int, sims: int, rng: random.Random) -> list[float]:
    """Totals of the next `horizon` days.
    log_linear: trend on log(1 + daily) with weekly-block residual bootstrap
    (slope re-fitted on each resampled history, so trend uncertainty is in the range).
    flat_weeks (sparse counts such as 0-2 subscribers a day, where a log trend
    is meaningless): whole 7-day blocks of the last 4 weeks resampled, no trend."""
    if _model(series) == "flat_weeks":
        recent = series[-28:]
        weeks = [recent[i:i + 7] for i in range(len(recent) % 7, len(recent), 7)] or [recent]
        totals = []
        for _ in range(sims):
            days: list[float] = []
            while len(days) < horizon:
                days.extend(rng.choice(weeks))
            totals.append(sum(days[:horizon]))
        return sorted(totals)
    ys = [math.log1p(max(0.0, y)) for y in series]
    ts = list(range(len(ys)))
    a, b = _ols(ts, ys)
    resid = [y - (a + b * t) for t, y in zip(ts, ys)]
    blocks = [resid[i:i + 7] for i in range(len(resid) % 7, len(resid), 7)] or [resid]
    fitted = [a + b * t for t in ts]

    def draw(n):
        out = []
        while len(out) < n:
            out.extend(rng.choice(blocks))
        return out[:n]

    totals = []
    for _ in range(sims):
        a2, b2 = _ols(ts, [f + r for f, r in zip(fitted, draw(len(ts)))])
        b2 = max(-MAX_DAILY_LOG_SLOPE, min(MAX_DAILY_LOG_SLOPE, b2))
        future = draw(horizon)
        n = len(ts)
        totals.append(sum(max(0.0, math.expm1(a2 + b2 * (n + h) + future[h])) for h in range(horizon)))
    return sorted(totals)


def _pct(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    k = (len(sorted_values) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


def forecast_series(series: list[float], horizon: int = FORECAST_DAYS, sims: int = 2000, seed: int = 7) -> dict:
    """p10/p50/p90 of the next `horizon` days' total, plus a backtest on the
    `horizon` days before the end (or 7 days when history is short)."""
    series = [float(x) for x in series]
    if len(series) < FORECAST_MIN_DAYS:
        return {"status": "insufficient data", "days": len(series),
                "note": f"Need at least {FORECAST_MIN_DAYS} days of daily numbers; have {len(series)}."}
    rng = random.Random(seed)
    fit = series[-FORECAST_FIT_DAYS:]
    totals = _simulate(fit, horizon, sims, rng)
    out = {"status": "ok", "days": len(series), "fit_days": len(fit), "model": _model(fit),
           "last_30_days_actual": round(sum(series[-30:])),
           "p10": round(_pct(totals, 0.1)), "p50": round(_pct(totals, 0.5)), "p90": round(_pct(totals, 0.9))}
    hold = horizon if len(series) >= FORECAST_MIN_DAYS + horizon else (7 if len(series) >= FORECAST_MIN_DAYS + 7 else 0)
    if hold:
        train, test = series[:-hold][-FORECAST_FIT_DAYS:], series[-hold:]
        bt = _simulate(train, hold, sims, rng)
        actual = sum(test)
        p10, p50, p90 = _pct(bt, 0.1), _pct(bt, 0.5), _pct(bt, 0.9)
        out["backtest"] = {
            "days": hold, "actual": round(actual), "p10": round(p10), "p50": round(p50), "p90": round(p90),
            "error_pct": round(abs(p50 - actual) / actual * 100, 1) if actual else None,
            "inside_range": p10 <= actual <= p90,
        }
    else:
        out["backtest"] = {"days": 0, "note": "Not enough history yet to test the forecast on past days."}
    return out


def _daily_series(conn, channel_id: str) -> tuple[str, list[str], list[float], list[float]]:
    """(source, days, views, subs_gained). Analytics daily numbers when stored;
    otherwise day-to-day differences of our own view snapshots."""
    rows = conn.execute("SELECT day, views, subs_gained FROM learning_daily WHERE channel = ? AND source = "
                        "'analytics' ORDER BY day", (channel_id,)).fetchall()
    if rows:
        # Analytics lags 2-3 days: the newest days are incomplete.
        cutoff = (date.today() - timedelta(days=3)).isoformat()
        rows = [r for r in rows if r[0] <= cutoff]
        # Start where the channel became active: after its last run of 7+ days
        # without a view (a new channel has weeks of zeros, or one stray view
        # followed by weeks of zeros, before its first real video).
        start, zeros = 0, 0
        for i, r in enumerate(rows):
            zeros = zeros + 1 if not r[1] else 0
            if zeros >= 7:
                start = i + 1
        rows = rows[start:]
        while rows and not rows[0][1]:
            rows.pop(0)
        return "analytics", [r[0] for r in rows], [float(r[1] or 0) for r in rows], [float(r[2] or 0) for r in rows]
    totals = conn.execute("SELECT day, SUM(views) FROM learning_view_snapshots WHERE channel = ? GROUP BY day "
                          "ORDER BY day", (channel_id,)).fetchall()
    days, views = [], []
    for (d0, v0), (d1, v1) in zip(totals, totals[1:]):
        gap = (date.fromisoformat(d1) - date.fromisoformat(d0)).days
        if gap == 1:
            days.append(d1)
            views.append(float(max(0, (v1 or 0) - (v0 or 0))))
    return "video_snapshots", days, views, []


def _forecast_report(conn, channel_id: str) -> dict:
    source, days, views, subs = _daily_series(conn, channel_id)
    seed = sum(map(ord, channel_id))
    out = {"source": source, "first_day": days[0] if days else None, "last_day": days[-1] if days else None,
           "views": forecast_series(views, seed=seed),
           "subscribers": (forecast_series(subs, seed=seed + 1) if source == "analytics" else
                           {"status": "insufficient data", "note": "Subscriber numbers need Analytics."}),
           "disclaimer": "A projection from recent numbers, not a promise: one viral video or a quiet week "
                         "moves the real result outside this range."}
    return out


# ---------------------------------------------------------------- report building

def _load_videos(conn, channel_id: str) -> list[dict]:
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute("SELECT * FROM learning_videos WHERE channel = ?", (channel_id,))]


def build_report(channel_id: str) -> dict:
    conn = _connect()
    try:
        videos = _load_videos(conn, channel_id)
        conn.row_factory = None
        rep = {
            "channel": channel_id, "created_at": _now().isoformat(timespec="seconds"),
            "videos": len(videos), "min_videos": MIN_VIDEOS,
            "words_per_second": _words_per_second(videos),
            "hooks": _hooks_report(videos),
            "visuals": _visuals_report(conn, channel_id, videos),
            "length": _length_report(videos),
            "forecast": _forecast_report(conn, channel_id),
        }
        conn.execute("INSERT OR REPLACE INTO learning_reports (channel, created_at, json) VALUES (?, ?, ?)",
                     (channel_id, rep["created_at"], json.dumps(rep, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()
    return rep


# ---------------------------------------------------------------- run

def run(channel_ids=None, force: bool = False) -> list[str]:
    """Refresh every channel at most once a day (RUN_EVERY_HOURS). Returns
    human-readable messages; one channel's failure never stops the rest."""
    messages: list[str] = []
    try:
        from .channels import load_channels

        channels = [c for c in load_channels() if not getattr(c, "builtin", False)
                    and (not channel_ids or c.id in channel_ids)]
    except Exception as exc:
        return [f"Learning: could not list channels: {exc}"]
    for ch in channels:
        try:
            conn = _connect()
            try:
                row = conn.execute("SELECT ran_at FROM learning_runs WHERE channel = ?", (ch.id,)).fetchone()
            finally:
                conn.close()
            last = _parse_time(row[0]) if row else None
            if not force and last and _now() - last < timedelta(hours=RUN_EVERY_HOURS):
                messages.append(f"{ch.id}: learning refreshed {last:%Y-%m-%d %H:%M} UTC, next tomorrow.")
                continue
            info = refresh_channel(ch)
            rep = build_report(ch.id)
            fc = rep["forecast"]["views"]
            text = (f"{ch.id}: learning brain: {info['videos']} videos"
                    f"{', Analytics ' + str(info.get('analytics_queries', 0)) + ' queries' if info['analytics'] else ', no Analytics'}"
                    f", {info.get('hooks_ai', 0)} hooks sent to AI, {info.get('visuals_rebuilt', 0)} visual mixes "
                    f"rebuilt; forecast {fc.get('status')}.")
            if info["errors"]:
                text += f" {len(info['errors'])} errors: {'; '.join(info['errors'])[:240]}"
            conn = _connect()
            try:
                conn.execute("INSERT OR REPLACE INTO learning_runs (channel, ran_at, message) VALUES (?, ?, ?)",
                             (ch.id, _now().isoformat(), text))
                conn.commit()
            finally:
                conn.close()
            messages.append(text)
        except Exception as exc:
            messages.append(f"{ch.id}: learning brain failed: {str(exc)[:200]}")
    return messages


# ---------------------------------------------------------------- read side

def report(channel_id: str, db_path=None) -> dict:
    """The stored report for one channel (dashboard), {} when none. Never raises."""
    try:
        conn = _read_conn(db_path)
        if conn is None:
            return {}
        try:
            row = conn.execute("SELECT json FROM learning_reports WHERE channel = ?", (channel_id,)).fetchone()
            run_row = conn.execute("SELECT ran_at, message FROM learning_runs WHERE channel = ?",
                                   (channel_id,)).fetchone()
        finally:
            conn.close()
        if not row:
            return {}
        out = json.loads(row[0])
        if run_row:
            out["last_run"] = {"at": run_row[0], "message": run_row[1]}
        return out
    except Exception as exc:
        return {"channel": channel_id, "error": str(exc)[:200]}


def summary(db_path=None) -> list[dict]:
    """One row per channel for the dashboard table. Never raises."""
    try:
        conn = _read_conn(db_path)
        if conn is None:
            return []
        try:
            rows = conn.execute("SELECT channel, created_at, json FROM learning_reports ORDER BY channel").fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    out = []
    for channel_id, created_at, raw in rows:
        try:
            rep = json.loads(raw)
        except ValueError:
            continue
        hooks = (rep.get("hooks") or {}).get("short") or {}
        verdict = hooks.get("verdict") or {}
        length = (rep.get("length") or {}).get("short") or {}
        views = (rep.get("forecast") or {}).get("views") or {}
        subs = (rep.get("forecast") or {}).get("subscribers") or {}
        out.append({
            "channel": channel_id, "updated": created_at, "videos": rep.get("videos"),
            "hook_prefer": ", ".join(verdict.get("prefer") or []) or None,
            "hook_avoid": ", ".join(verdict.get("avoid") or []) or None,
            "hook_leans": ", ".join(verdict.get("leans") or []) or None,
            "short_length": length.get("recommendation") or (f"leans {length['leans_to']}" if length.get("leans_to") else None),
            "length_note": length.get("note"),
            "forecast_views": (f"{views['p50']:,} ({views['p10']:,}-{views['p90']:,})"
                               if views.get("status") == "ok" else views.get("status")),
            "forecast_subs": (f"{subs['p50']:,} ({subs['p10']:,}-{subs['p90']:,})"
                              if subs.get("status") == "ok" else subs.get("status")),
            "backtest_error_pct": (views.get("backtest") or {}).get("error_pct"),
        })
    return out


_HOOK_WORDS = {
    "question": "open with a question the video answers",
    "shocking_fact": "open with the single most surprising fact",
    "number_stat": "open with a striking number or size",
    "date_history": "open on a date or moment in history",
    "direct_address": "open by speaking to the viewer ('you', 'imagine')",
    "mystery_teaser": "open by teasing the mystery or secret",
    "statement": "open with a plain statement",
}


def prompt_note(channel, kind: str = "short") -> str:
    """Hook and length advice for the script prompt, only when the evidence
    meets MIN_VIDEOS per compared group; "" otherwise. Read-only, never raises."""
    try:
        rep = report(_channel_id(channel))
        if not rep or "error" in rep:
            return ""
        created = _parse_time(rep.get("created_at"))
        if not created or _now() - created > timedelta(days=14):
            return ""
        lines = []
        verdict = (((rep.get("hooks") or {}).get(kind) or {}).get("verdict") or {})
        types = ((rep.get("hooks") or {}).get(kind) or {}).get("types") or {}
        for t in verdict.get("prefer") or []:
            s = types.get(t) or {}
            lines.append(f"- Hook: prefer to {_HOOK_WORDS.get(t, t)}: such hooks got {s.get('median_index')}x the "
                         f"usual views for their age ({s.get('n')} videos).")
        for t in verdict.get("avoid") or []:
            s = types.get(t) or {}
            lines.append(f"- Hook: use fewer hooks that {_HOOK_WORDS.get(t, t)}: they got "
                         f"{s.get('median_index')}x ({s.get('n')} videos).")
        length = (rep.get("length") or {}).get(kind) or {}
        target = length.get("recommendation")
        if target:
            buckets = SHORT_BUCKETS if kind == "short" else LONG_BUCKETS
            lo, hi = next((b[0], b[1]) for b in buckets if b[2] == target)
            hi = hi if hi < 10 ** 5 else lo + (15 if kind == "short" else 300)
            mid = (lo + hi) / 2
            wps = float(rep.get("words_per_second") or DEFAULT_WORDS_PER_SECOND)
            words = int(round(mid * wps / 10.0) * 10)
            if kind == "short":
                from .genre_topics import SHORT_SCENES

                per_line = max(10, min(22, round(words / SHORT_SCENES)))
                lines.append(f"- Length: this channel's Shorts of {target} did best "
                             f"({length.get('note', '')}). Aim for about {words} narrated words in total: "
                             f"keep each of the {SHORT_SCENES} lines near {per_line} words.")
            else:
                lines.append(f"- Length: long videos of {target} did best. Aim for about {words} narrated words.")
        if not lines:
            return ""
        return ("\nWHAT WORKED ON THIS CHANNEL (hook and length data from its own videos):\n"
                + "\n".join(lines) + "\nFollow these where they fit; the fact and story rules above come first.\n")
    except Exception:
        return ""


def weekly_lines(channel_id: str) -> list[str]:
    """Short lines for the Monday Telegram report. Never raises."""
    try:
        rep = report(channel_id)
        if not rep or "error" in rep:
            return []
        out = ["", "🧠 Learning brain:"]
        for kind, label in (("short", "Shorts"), ("long", "Long")):
            hooks = (rep.get("hooks") or {}).get(kind)
            if not hooks:
                continue
            types = hooks.get("types") or {}
            top = sorted(((t, s) for t, s in types.items() if s.get("n")),
                         key=lambda x: x[1].get("median_index") or 0, reverse=True)
            text = ", ".join(f"{t} {s['median_index']}x ({s['n']})" for t, s in top[:4]) or "no 3+ day old videos yet"
            verdict = hooks.get("verdict") or {}
            tail = (f" → prefer {', '.join(verdict['prefer'])}" if verdict.get("prefer")
                    else "" if verdict.get("enough_data") else " (not enough data yet)")
            out.append(f"  Hooks {label}: {text}{tail}")
            length = (rep.get("length") or {}).get(kind) or {}
            if length.get("note"):
                out.append(f"  Length {label}: " + (f"target {length['recommendation']}. " if length.get("recommendation")
                                                    else "") + length["note"][:200])
            vis = (rep.get("visuals") or {}).get(kind) or {}
            if vis.get("with_scene_mix"):
                shares = ", ".join(f"{k} {int(v * 100)}%" for k, v in (vis.get("avg_share") or {}).items())
                rho = (vis.get("spearman_stock_video_share") or {}).get("vs_index")
                out.append(f"  Visuals {label}: {shares} over {vis['with_scene_mix']} videos"
                           + (f"; footage share vs views rho={rho} (correlation only)" if rho is not None else ""))
            cred = vis.get("by_description_credits") or {}
            w, wo = cred.get("with_stock_footage") or {}, cred.get("without_stock_footage") or {}
            if w.get("n") and wo.get("n"):
                out.append(f"  Footage {label} (from credits): with {w['median_index']}x ({w['n']}) vs without "
                           f"{wo['median_index']}x ({wo['n']})"
                           + ("" if cred.get("enough_data") else " (not enough data yet)")
                           + " (correlation only)")
        fc = rep.get("forecast") or {}
        views, subs = fc.get("views") or {}, fc.get("subscribers") or {}
        if views.get("status") == "ok":
            bt = views.get("backtest") or {}
            line = f"  Next 30 days (estimate): {views['p50']:,} views (likely {views['p10']:,}-{views['p90']:,})"
            if subs.get("status") == "ok":
                line += f", +{subs['p50']:,} subs ({subs['p10']:,}-{subs['p90']:,})"
            if bt.get("error_pct") is not None:
                line += f"; past {bt['days']}-day test was off by {bt['error_pct']}%"
            out.append(line)
        else:
            out.append(f"  Forecast: {views.get('note') or 'insufficient data'}")
        return out
    except Exception:
        return []
