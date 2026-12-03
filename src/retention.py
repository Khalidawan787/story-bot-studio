"""Retention analysis that teaches the script writer.

For each of a channel's own videos published 3-21 days ago, the YouTube
Analytics retention curve shows where viewers left. Each steep fall is mapped
to the script line that was playing then (line times are estimated from word
counts over the video's length, since run folders do not survive on GitHub).
The best and worst retaining videos are then compared by the AI, which writes
a few short, number-backed writing rules; prompt_note() hands the latest rules
to the script prompt (language.script_rules).

Tables (created on first use):
  retention_videos(video_id PK, channel, kind, analysed_at, json)
  retention_lessons(id PK, channel, kind, created_at, rules_json, based_on)
  retention_runs(channel PK, ran_at, message)   -- run() throttle

Analytics API cost: one top-videos query plus one curve query per video.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

from .config import settings

KINDS = ("short", "long")
RUN_EVERY_DAYS = 3
RULES_MAX_AGE_DAYS = 30
# run() threshold: small channels rarely reach 100 views per Short in 3 weeks,
# and lessons need at least 4 analysed videos of a kind.
RUN_MIN_VIEWS = 30
# Long videos end on a fixed end screen (end_screen.OUTRO_SECONDS) with no narration.
LONG_END_SCREEN_SECONDS = 20
_ID = re.compile(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})")


# ---------------------------------------------------------------- storage

def _connect() -> sqlite3.Connection:
    from .db import connect

    conn = connect()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS retention_videos ("
        " video_id TEXT PRIMARY KEY, channel TEXT NOT NULL, kind TEXT NOT NULL,"
        " analysed_at TEXT NOT NULL, json TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS retention_lessons ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, kind TEXT NOT NULL,"
        " created_at TEXT NOT NULL, rules_json TEXT NOT NULL, based_on TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS retention_runs ("
        " channel TEXT PRIMARY KEY, ran_at TEXT NOT NULL, message TEXT)"
    )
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


# ---------------------------------------------------------------- curve maths

def _iso_seconds(text: str) -> float:
    """ISO 8601 duration (PT1M5S) in seconds."""
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", str(text or ""))
    if not m:
        return 0.0
    d, h, mi, s = m.groups()
    return int(d or 0) * 86400 + int(h or 0) * 3600 + int(mi or 0) * 60 + float(s or 0)


def _at(curve: list[tuple[float, float]], x: float) -> float:
    """Audience watch ratio at fraction x of the video (linear interpolation).
    Before the first point the curve starts from 1.0 (everyone who started)."""
    if not curve:
        return 0.0
    if x <= curve[0][0]:
        x0, y0 = 0.0, max(1.0, curve[0][1])
        x1, y1 = curve[0]
        return y0 + (y1 - y0) * (x - x0) / (x1 - x0) if x1 > x0 else y1
    for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
        if x0 <= x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0) if x1 > x0 else y1
    return curve[-1][1]


def _line_windows(lines: list[str], speech_seconds: float) -> list[dict]:
    """Each narrated line's estimated time window, by its share of the words."""
    counts = [max(1, len(line.split())) for line in lines]
    total = sum(counts) or 1
    out, t = [], 0.0
    for index, (line, words) in enumerate(zip(lines, counts)):
        span = speech_seconds * words / total
        out.append({"index": index, "text": line, "start": round(t, 1), "end": round(t + span, 1)})
        t += span
    return out


def _line_at(windows: list[dict], seconds: float) -> dict | None:
    for window in windows:
        if window["start"] <= seconds < window["end"]:
            return window
    return windows[-1] if windows and seconds >= windows[-1]["end"] else None


def _drops(curve: list[tuple[float, float]], duration: float, top: int = 3) -> list[dict]:
    """The steepest falls: largest loss over a ~2 second window (at least one
    point), not overlapping, ignoring the first point (that is the hook, read
    from the 3 s hold) and the last 3% (people leave as the video ends)."""
    if len(curve) < 5 or duration <= 0:
        return []
    step = curve[1][0] - curve[0][0] or 0.01
    width = max(1, round((2.0 / duration) / step))
    falls = []
    for i in range(1, len(curve) - width):
        if curve[i][0] > 0.97:
            break
        falls.append((curve[i][1] - curve[i + width][1], i))
    falls.sort(reverse=True)
    picked: list[int] = []
    out = []
    for fall, i in falls:
        if fall < 0.02 or len(out) >= top:
            break
        if any(abs(i - j) <= width for j in picked):
            continue
        picked.append(i)
        start_x, end_x = curve[i][0], curve[i + width][0]
        out.append({
            "from_pct": round(start_x * 100), "to_pct": round(end_x * 100),
            "at_seconds": round(start_x * duration, 1),
            "fall_pp": round(fall * 100, 1),
            "before": round(curve[i][1] * 100, 1), "after": round(curve[i + width][1] * 100, 1),
        })
    return out


def _analyse_curve(curve, duration, windows, stats, kind) -> dict:
    """Key numbers for one video. Ratios are % of starting viewers; above 100 on
    a Short means viewers re-watched (the loop counts again)."""
    pct = lambda v: round(v * 100, 1)  # noqa: E731
    x3 = 3.0 / duration if duration else 0.01
    result = {
        "duration": round(duration, 1),
        "hold_3s": pct(_at(curve, x3)),
        "hold_25": pct(_at(curve, 0.25)), "hold_50": pct(_at(curve, 0.50)),
        "hold_75": pct(_at(curve, 0.75)), "hold_100": pct(_at(curve, 1.0)),
        "peak": pct(max(v for _x, v in curve)),
    }
    result["rewatched"] = bool(kind == "short" and max(v for _x, v in curve) > 1.0)
    result["avg_view_pct"] = round(float(stats.get("averageViewPercentage") or 0), 1)
    result["avg_view_seconds"] = round(float(stats.get("averageViewDuration") or 0), 1)
    result["views"] = int(stats.get("views") or 0)
    drops = _drops(curve, duration)
    for drop in drops:
        mid = drop["at_seconds"] + 1.0
        line = _line_at(windows, mid) if windows else None
        drop["line_index"] = line["index"] if line else None
        drop["line"] = line["text"] if line else ""
    result["drops"] = drops
    hook = windows[0]["text"] if windows else ""
    result["hook"] = hook
    return result


# ---------------------------------------------------------------- data access

def _eligible_videos(channel_id: str, days: int) -> list[dict]:
    now = _now()
    conn = _connect()
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT topic, title, video_url, content_type, publish_at, upload_date FROM videos "
            "WHERE channel = ? AND COALESCE(video_url, '') != ''", (channel_id,),
        ).fetchall()
    finally:
        conn.close()
    out, seen = [], set()
    for row in rows:
        match = _ID.search(row["video_url"] or "")
        published = _parse_time(row["publish_at"]) or _parse_time(row["upload_date"])
        if not match or not published or match.group(1) in seen:
            continue
        age = (now - published).total_seconds() / 86400
        if not (3 <= age <= days):
            continue
        seen.add(match.group(1))
        out.append({
            "video_id": match.group(1), "topic": row["topic"], "title": row["title"],
            "kind": "long" if (row["content_type"] or "short") == "long" else "short",
            "published": published.isoformat(),
        })
    return out


def _script_lines(channel, topic: str) -> list[str]:
    from .lessons import load_lesson_for

    # Only the scene lines are voiced (pipeline: one voice clip per scene);
    # intro/outro go into the description, not the video.
    lesson = load_lesson_for(channel, topic)
    return [str(s.line).strip() for s in lesson.scenes if s.line and str(s.line).strip()]


def _services(channel):
    from googleapiclient.discovery import build

    from .youtube_analytics import _credentials

    creds = _credentials(channel, interactive=False)
    return (build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False),
            build("youtube", "v3", credentials=creds, cache_discovery=False))


def _rows(response: dict) -> list[dict]:
    headers = [h["name"] for h in response.get("columnHeaders", [])]
    return [dict(zip(headers, row)) for row in response.get("rows", [])]


def _durations(youtube, video_ids: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for i in range(0, len(video_ids), 50):
        try:
            resp = youtube.videos().list(part="contentDetails", id=",".join(video_ids[i:i + 50])).execute()
        except Exception:
            continue
        for item in resp.get("items", []):
            out[item["id"]] = _iso_seconds(item.get("contentDetails", {}).get("duration", ""))
    return out


# ---------------------------------------------------------------- 1. analyse

def analyse_channel(channel, days: int = 21, min_views: int = 100) -> dict:
    """Fetch and analyse the retention curve of each eligible video; store the
    results in retention_videos. Returns {"short": [...], "long": [...],
    "skipped": [...], "errors": [...]}."""
    channel = _channel(channel)
    videos = _eligible_videos(channel.id, days)
    result: dict = {"channel": channel.id, "short": [], "long": [], "skipped": [], "errors": []}
    if not videos:
        return result
    analytics, youtube = _services(channel)
    end = date.today().isoformat()
    start = min(v["published"][:10] for v in videos)
    stats = {
        str(row.get("video")): row for row in _rows(analytics.reports().query(
            ids="channel==MINE", startDate=start, endDate=end,
            metrics="views,averageViewDuration,averageViewPercentage",
            dimensions="video", sort="-views", maxResults=200,
        ).execute())
    }
    ready = []
    for video in videos:
        views = int((stats.get(video["video_id"]) or {}).get("views") or 0)
        if views < min_views:
            result["skipped"].append({"video_id": video["video_id"], "title": video["title"], "views": views})
        else:
            ready.append(video)
    durations = _durations(youtube, [v["video_id"] for v in ready])
    conn = _connect()
    try:
        for video in ready:
            vid = video["video_id"]
            row_stats = stats[vid]
            duration = durations.get(vid) or 0.0
            if not duration:
                avg_s = float(row_stats.get("averageViewDuration") or 0)
                avg_p = float(row_stats.get("averageViewPercentage") or 0)
                duration = avg_s / (avg_p / 100) if avg_p else 0.0
            if duration <= 0:
                result["errors"].append(f"{vid}: unknown duration")
                continue
            try:
                curve_rows = _rows(analytics.reports().query(
                    ids="channel==MINE", startDate=video["published"][:10], endDate=end,
                    metrics="audienceWatchRatio", dimensions="elapsedVideoTimeRatio",
                    filters=f"video=={vid}",
                ).execute())
            except Exception as exc:
                result["errors"].append(f"{vid}: {str(exc)[:160]}")
                continue
            curve = sorted((float(r["elapsedVideoTimeRatio"]), float(r["audienceWatchRatio"]))
                           for r in curve_rows)
            if len(curve) < 10:
                result["errors"].append(f"{vid}: no retention curve yet")
                continue
            try:
                lines = _script_lines(channel, video["topic"])
            except Exception:
                lines = []
            speech = duration - (LONG_END_SCREEN_SECONDS if video["kind"] == "long" and
                                 duration > 3 * LONG_END_SCREEN_SECONDS else 0)
            windows = _line_windows(lines, speech) if lines else []
            item = {**video, **_analyse_curve(curve, duration, windows, row_stats, video["kind"]),
                    "lines": windows, "curve": [round(v, 3) for _x, v in curve],
                    "analysed_at": _now().isoformat()}
            conn.execute(
                "INSERT OR REPLACE INTO retention_videos (video_id, channel, kind, analysed_at, json) "
                "VALUES (?, ?, ?, ?, ?)",
                (vid, channel.id, video["kind"], item["analysed_at"], json.dumps(item, ensure_ascii=False)),
            )
            conn.commit()
            result[video["kind"]].append(item)
    finally:
        conn.close()
    return result


# ---------------------------------------------------------------- 2. lessons

def _stored_videos(channel_id: str, kind: str, days: int = 30) -> list[dict]:
    cutoff = (_now() - timedelta(days=days)).isoformat()
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT json FROM retention_videos WHERE channel = ? AND kind = ? AND analysed_at >= ?",
            (channel_id, kind, cutoff),
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(r[0]) for r in rows]


def _score(video: dict) -> float:
    """How well a video held viewers: the 3 s hold and the average share watched."""
    return 0.5 * video.get("hold_3s", 0) + 0.5 * min(150.0, video.get("avg_view_pct", 0))


def _brief(video: dict, kind: str) -> dict:
    out = {k: video.get(k) for k in ("video_id", "title", "duration", "views", "hold_3s", "hold_25",
                                     "hold_50", "hold_75", "hold_100", "avg_view_pct", "rewatched")}
    out["drops"] = [{k: d.get(k) for k in ("at_seconds", "fall_pp", "line")} for d in video.get("drops", [])]
    lines = [w["text"] for w in video.get("lines", [])]
    out["script"] = lines if kind == "short" else lines[:5]
    return out


def lessons_for(channel, kind: str | None = None) -> dict:
    """Ask the AI for 3-6 writing rules per kind from the best vs worst videos;
    keep rules backed by at least 2 videos; store them. Returns {kind: [rules]}."""
    from .genre_topics import _script_json

    channel_id = _channel_id(channel)
    channel_obj = _channel(channel)
    out: dict = {}
    for k in ([kind] if kind else KINDS):
        videos = [v for v in _stored_videos(channel_id, k) if v.get("lines")]
        if len(videos) < 4:
            continue
        videos.sort(key=_score, reverse=True)
        n = min(6, len(videos) // 2)
        best, worst = videos[:n], videos[-n:]
        known = {v["video_id"] for v in best + worst}
        prompt = (
            f"You coach the script writer of the YouTube channel '{channel_obj.name}' "
            f"(genre: {channel_obj.genre}). These are its {'Shorts' if k == 'short' else 'long videos'}. "
            "Retention numbers are % of viewers who started the video and are still watching "
            "(hold_3s = at 3 seconds, hold_50 = halfway; above 100 on a Short = viewers re-watched). "
            "avg_view_pct = average share of the video watched. 'drops' are the steepest falls "
            "with the script line that was playing (line times are estimated from word counts).\n\n"
            f"BEST RETAINING VIDEOS:\n{json.dumps([_brief(v, k) for v in best], ensure_ascii=False)}\n\n"
            f"WORST RETAINING VIDEOS:\n{json.dumps([_brief(v, k) for v in worst], ensure_ascii=False)}\n\n"
            "Compare them and write 3 to 6 concrete, short, actionable WRITING rules for this "
            "channel's next scripts: how to word the hook, sentence length, pacing, what to put "
            "where, what to avoid. Each rule must name the pattern and the number it comes from, e.g. "
            "\"Hooks that state a number in the first 5 words held 15% more viewers at 3 s\" or "
            "\"Lines that list dates back-to-back lost viewers; tell one date per line\". "
            "Only rules the data supports, each seen in at least 2 of the videos above (list their "
            "video_id values). No rules about topics, facts, thumbnails or titles; max 25 words per rule.\n"
            'Return JSON: {"rules": [{"rule": "...", "evidence": "the numbers, one sentence", '
            '"video_ids": ["..."]}]}'
        )
        try:
            data = _script_json(prompt)
        except Exception as exc:
            out[k] = {"error": str(exc)[:200]}
            continue
        rules = []
        for rule in (data or {}).get("rules", []) if isinstance(data, dict) else []:
            if not isinstance(rule, dict) or not str(rule.get("rule", "")).strip():
                continue
            ids = sorted({str(i) for i in rule.get("video_ids") or []} & known)
            if len(ids) < 2:
                continue
            rules.append({"rule": str(rule["rule"]).strip(), "evidence": str(rule.get("evidence", "")).strip(),
                          "video_ids": ids})
        rules = rules[:6]
        if not rules:
            out[k] = []
            continue
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO retention_lessons (channel, kind, created_at, rules_json, based_on) "
                "VALUES (?, ?, ?, ?, ?)",
                (channel_id, k, _now().isoformat(), json.dumps(rules, ensure_ascii=False),
                 json.dumps({"videos": len(videos), "best": [v["video_id"] for v in best],
                             "worst": [v["video_id"] for v in worst]})),
            )
            conn.commit()
        finally:
            conn.close()
        out[k] = rules
    return out


# ---------------------------------------------------------------- 3. prompt note

def latest_rules(channel, kind: str = "short", max_age_days: int = RULES_MAX_AGE_DAYS) -> list[dict]:
    """The newest stored rules for a channel and kind, [] when none or too old.
    Read-only, never raises."""
    try:
        path = settings.db_path
        if not path.exists():
            return []
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=2)
        try:
            row = conn.execute(
                "SELECT created_at, rules_json FROM retention_lessons WHERE channel = ? AND kind = ? "
                "ORDER BY created_at DESC LIMIT 1", (_channel_id(channel), kind),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return []
        created = _parse_time(row[0])
        if not created or _now() - created > timedelta(days=max_age_days):
            return []
        rules = json.loads(row[1])
        return [r for r in rules if isinstance(r, dict) and str(r.get("rule", "")).strip()]
    except Exception:
        return []


def prompt_note(channel, kind: str = "short") -> str:
    """The latest rules as a block for the script prompt, or "" (cheap, never raises)."""
    try:
        rules = latest_rules(channel, kind)
        if not rules:
            return ""
        lines = "\n".join(f"- {r['rule'].strip()}" for r in rules[:6])
        return (
            "\nWHAT OUR VIEWERS SHOWED US (retention data from this channel's own videos):\n"
            f"{lines}\n"
            "Follow these where they fit; the fact and story rules above still come first.\n"
        )
    except Exception:
        return ""


# ---------------------------------------------------------------- 5. run

def _connected_channels(channel_ids=None) -> list:
    from .channels import load_channels
    from .youtube_analytics import is_connected

    out = []
    for ch in load_channels():
        if channel_ids and ch.id not in channel_ids:
            continue
        try:
            if is_connected(ch):
                out.append(ch)
        except Exception:
            continue
    return out


def run(channel_ids=None, force: bool = False) -> list[str]:
    """Analyse and refresh lessons, at most once per RUN_EVERY_DAYS per channel.
    Returns human-readable messages; one channel's failure never stops the rest."""
    messages: list[str] = []
    try:
        channels = _connected_channels(channel_ids)
    except Exception as exc:
        return [f"Retention: could not list channels: {exc}"]
    for ch in channels:
        try:
            conn = _connect()
            try:
                row = conn.execute("SELECT ran_at FROM retention_runs WHERE channel = ?", (ch.id,)).fetchone()
            finally:
                conn.close()
            last = _parse_time(row[0]) if row else None
            if not force and last and _now() - last < timedelta(days=RUN_EVERY_DAYS):
                messages.append(f"{ch.id}: retention checked {last:%Y-%m-%d}, next in "
                                f"{RUN_EVERY_DAYS} days.")
                continue
            res = analyse_channel(ch, min_views=RUN_MIN_VIEWS)
            n_short, n_long = len(res["short"]), len(res["long"])
            text = (f"{ch.id}: analysed {n_short} Shorts and {n_long} long videos "
                    f"({len(res['skipped'])} too few views")
            text += f", {len(res['errors'])} errors)." if res["errors"] else ")."
            rules = lessons_for(ch)
            for kind, got in rules.items():
                if isinstance(got, dict):
                    text += f" {kind} rules failed: {got.get('error')}."
                else:
                    text += f" {len(got)} new {kind} rules."
            conn = _connect()
            try:
                conn.execute("INSERT OR REPLACE INTO retention_runs (channel, ran_at, message) VALUES (?, ?, ?)",
                             (ch.id, _now().isoformat(), text))
                conn.commit()
            finally:
                conn.close()
            messages.append(text)
        except Exception as exc:
            messages.append(f"{ch.id}: retention analysis failed: {str(exc)[:200]}")
    return messages


# ---------------------------------------------------------------- 6. report

def report(channel_id: str) -> dict:
    """Dashboard data from the database only: per-video key numbers and the
    current rules per kind."""
    out: dict = {"channel": channel_id, "videos": [], "rules": {}, "last_run": None}
    try:
        conn = _connect()
        try:
            rows = conn.execute("SELECT json FROM retention_videos WHERE channel = ?", (channel_id,)).fetchall()
            run_row = conn.execute("SELECT ran_at, message FROM retention_runs WHERE channel = ?",
                                   (channel_id,)).fetchone()
            for kind in KINDS:
                lesson = conn.execute(
                    "SELECT created_at, rules_json, based_on FROM retention_lessons WHERE channel = ? "
                    "AND kind = ? ORDER BY created_at DESC LIMIT 1", (channel_id, kind)).fetchone()
                if lesson:
                    out["rules"][kind] = {"created_at": lesson[0], "rules": json.loads(lesson[1]),
                                          "based_on": json.loads(lesson[2])}
        finally:
            conn.close()
    except Exception as exc:
        out["error"] = str(exc)[:200]
        return out
    if run_row:
        out["last_run"] = {"at": run_row[0], "message": run_row[1]}
    for (raw,) in rows:
        v = json.loads(raw)
        drop = max(v.get("drops") or [{}], key=lambda d: d.get("fall_pp", 0))
        out["videos"].append({
            "video_id": v["video_id"], "title": v.get("title"), "kind": v.get("kind"),
            "published": v.get("published"), "views": v.get("views"),
            "hold_3s": v.get("hold_3s"), "hold_50": v.get("hold_50"), "avg_view_pct": v.get("avg_view_pct"),
            "rewatched": v.get("rewatched"),
            "biggest_drop": ({"at_seconds": drop.get("at_seconds"), "fall_pp": drop.get("fall_pp"),
                              "line": drop.get("line")} if drop else None),
            "url": f"https://www.youtube.com/watch?v={v['video_id']}",
        })
    out["videos"].sort(key=lambda v: v.get("published") or "", reverse=True)
    return out
