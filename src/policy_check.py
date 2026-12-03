"""F094 - Monetization policy checker (YouTube Partner Program readiness).

Checks every video before upload, and each channel as a whole, against the
YouTube monetization policies a YPP reviewer applies, and feeds what it finds
back into the script/title writer (prompt_note -> language.script_rules).

POLICY BASIS (read 2026-12-03)
------------------------------
1. YouTube channel monetization policies
   https://support.google.com/youtube/answer/1311392
   * What reviewers look at: the channel's main theme, most viewed videos,
     NEWEST videos, biggest share of watch time, video METADATA (titles,
     thumbnails, descriptions) and the About section. Content must be "your
     original creation" and "not mass-produced, generic, repetitive, or
     manipulative".
   * Generic or Repetitive Content (the old "repetitious"/"inauthentic"):
     "content that looks like it's made with a template, or that may feel
     repetitive to viewers after watching several videos in a row";
     "channels where content feels interchangeable from video to video";
     not allowed: "similar or repetitive content with low educational value,
     commentary, narratives, or minimal variation across videos", "highly
     similar storyline template across multiple videos", "image slideshows,
     templated storylines, or scrolling text with minimal or no narrative",
     "AI-generated content made with generic or unoriginal templates giving
     the impression of mass production". Allowed: "same intro and outro ...
     but the bulk of your content is different"; a series where "each video
     has a distinct storyline, focus, or concept".
   * Reused content: repurposing content "without adding significant original
     commentary, substantive modifications, or educational or entertainment
     value"; applies to the channel as a whole. Not allowed: "clips ... edited
     together with little or no narrative", "content uploaded many times by
     other creators", "content downloaded ... without any substantive
     modifications", "content that exclusively features readings of other
     materials you did not originally create". Allowed: "edited footage ...
     where you add a storyline and commentary".
   * Unsatisfying or Off-putting Content: "emotionally manipulative formulas",
     "mimics existing formats or stories to a degree that the videos feel
     interchangeable", "lacks a clear narrative arc", "deceptive or misleading
     imagery or narratives". With AI/templates "the final product must still
     demonstrate your creative vision".
   * AI personas on sensitive topics (AI "doctor"/financial adviser) are not
     monetizable.
2. Disclosing use of GenAI content
   https://support.google.com/youtube/answer/14328491
   Disclose content that is realistic and AI-made or meaningfully altered:
   "Generates a realistic scene that didn't actually occur", "Alters footage
   of a real event or place", "Makes a real person appear to say or do
   something they didn't do", "Creates music that's the main focus". No
   disclosure for "non-realistic" content (animation, fantasy), production
   help (AI script/thumbnail/title/infographic), captions. "Disclosing AI
   content alone won't limit a video's audience or impact its eligibility to
   earn money"; creators who consistently fail to disclose risk "suspension
   from the YouTube Partner Program".
   API: videos.insert/update status.containsSyntheticMedia (boolean, writable
   on insert and update; not returned by videos.list)
   https://developers.google.com/youtube/v3/docs/videos
3. Spam, deceptive practices & scams - "Malicious clickbait": "maliciously
   misleading titles, thumbnails, descriptions ... to trick users"
   https://support.google.com/youtube/answer/2801973
4. Hashtags: "If a video ... has more than 60 hashtags, we'll ignore each
   hashtag"; "Don't add hashtags that are not directly related to the video"
   https://support.google.com/youtube/answer/6390658

CHECKABLE SIGNALS (what this module measures)
---------------------------------------------
Template sameness: share of recent titles that start with the same word or
fit one title template ("Could ... by 2045?", "The X of Y"); share of scripts
opening with the same frame; boilerplate sentences repeated across scripts;
script length variation; one music track in most videos; thumbnail layout
correlation; word-level script similarity (difflib) against the last ~50
scripts. Reused material: share of scenes that are third-party stock/archive
footage, the same stock clip reused across videos, narration density (words
per minute) over that footage. Value add: narration present, words/minute,
story arc and payoff (one AI judgement call). Metadata: title words found in
the script, clickbait words, hashtag/tag counts, fiction presented as fact.
Synthetic disclosure: photorealistic AI scenes -> containsSyntheticMedia.

Verdicts: "block" only for clear-cut cases (no narration; script > 0.85
similar to an earlier one); "review" for likely policy problems a person
should look at; sameness findings are "notes" fed to prompt_note(). Nothing
here ever raises into the pipeline.

Tables (created on first use, in settings.db_path):
  policy_checks(id PK, channel, job_id, topic, title, content_type, verdict,
                reasons, signals, script, synthetic, created_at)
  policy_audits(id PK, channel, created_at, score, result)
"""
from __future__ import annotations

import difflib
import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import settings

SOURCES = {
    "monetization_policies": "https://support.google.com/youtube/answer/1311392",
    "ai_disclosure": "https://support.google.com/youtube/answer/14328491",
    "api_contains_synthetic_media": "https://developers.google.com/youtube/v3/docs/videos",
    "spam_clickbait": "https://support.google.com/youtube/answer/2801973",
    "hashtags": "https://support.google.com/youtube/answer/6390658",
}

HISTORY = 50            # scripts compared against
TITLE_WINDOW = 40       # titles looked at for patterns
BLOCK_SIMILARITY = 0.85
REVIEW_SIMILARITY = 0.70
AUDIT_MAX_AGE_DAYS = 14
_SKIP_STATUSES = {"quality_failed", "duplicate_blocked"}

STOPWORDS = set("""a an the and or but if of to in on at by for with from into onto over under as is are was were be
been being it its this that these those there here what which who whom whose when where why how could would should
can will may might must do does did done have has had not no so than then too very just also about after before
again all any both each few more most other some such only own same up down out off once you your we our they their
he his she her him them i me my us one""".split())
CLICKBAIT = [
    "you won't believe", "you wont believe", "shocking", "insane", "mind-blowing", "mind blowing", "gone wrong",
    "nobody tells you", "they don't want you", "exposed", "terrifying truth", "100%", "must watch",
    "jaw-dropping", "unbelievable", "will blow your mind", "the truth about", "banned",
]
_ACRONYM_OK = {"AI", "USA", "UK", "US", "DNA", "RNA", "NASA", "CERN", "EU", "UN", "WWII", "WWI", "CO2", "MRNA", "LA"}
_WORD = re.compile(r"[a-z0-9']+")
_SENT = re.compile(r"(?<=[.!?])\s+")
_ID = re.compile(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})")
_REALISTIC = ("photoreal", "photograph", "realistic", "national geographic", "documentary", "cinematic",
              "8k", "real wildlife", "true colours", "true colors", "natural light", "film still")
# "fantasy" is deliberately not here: "cinematic dark fantasy ... historical
# documentary aesthetic, 8k" still renders as realistic scenes of real history.
_STYLIZED = ("cartoon", "doodle", "vector", "illustration", "flat bright", "flat colo", "webcomic", "anime",
             "clipart", "map style", "infographic", "hand-drawn", "pixel art", "watercolor", "comic")


# ---------------------------------------------------------------- storage

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _connect() -> sqlite3.Connection:
    from .db import connect

    conn = connect()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS policy_checks ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, job_id TEXT, topic TEXT,"
        " title TEXT, content_type TEXT, verdict TEXT NOT NULL, reasons TEXT, signals TEXT,"
        " script TEXT, synthetic INTEGER, created_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS policy_audits ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, created_at TEXT NOT NULL,"
        " score INTEGER NOT NULL, result TEXT NOT NULL)"
    )
    return conn


def _ro(db_path: Path | None = None) -> sqlite3.Connection | None:
    path = Path(db_path or settings.db_path)
    if not path.exists():
        return None
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=2)


def _has_table(conn, name: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _channel(channel):
    if isinstance(channel, str):
        from .channels import get_channel

        return get_channel(channel)
    return channel


def _cid(channel) -> str:
    return channel if isinstance(channel, str) else str(getattr(channel, "id", "") or "")


# ---------------------------------------------------------------- text helpers

def _words(text: str) -> list[str]:
    return _WORD.findall(str(text or "").lower().replace("’", "'"))


def _content(words) -> list[str]:
    return [w for w in words if w not in STOPWORDS and len(w) > 2]


def clean_title(title: str) -> str:
    """The title without the channel suffix ("... | Pondermals | Animal Facts")."""
    return str(title or "").split(" | ")[0].strip()


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT.split(re.sub(r"\s+", " ", str(text or ""))) if s.strip()]


def similarity(a: str, b: str) -> float:
    """Word-level similarity 0..1 (difflib ratio over the first 800 words)."""
    wa, wb = _words(a)[:800], _words(b)[:800]
    if not wa or not wb:
        return 0.0
    return difflib.SequenceMatcher(None, wa, wb, autojunk=False).ratio()


def _opening_frame(script: str) -> str:
    """The shape of the first sentence: its first two words with content words
    as '_' and the end mark, e.g. 'what _ ?' or '_ _ .'."""
    first = (_sentences(script) or [""])[0]
    words = _words(first)[:2]
    shape = " ".join(w if w in STOPWORDS else "_" for w in words)
    return f"{shape} {'?' if first.rstrip().endswith('?') else '.'}".strip()


def _neutral_frame(frame: str) -> bool:
    return frame.replace("_", "").replace(" ", "") in ("", ".")


def _norm_sentence(s: str) -> str:
    return " ".join(_words(s))


def title_patterns(titles: list[str]) -> dict:
    """Share of titles per first word and per template."""
    titles = [clean_title(t) for t in titles if str(t or "").strip()]
    n = len(titles) or 1
    first = Counter((_words(t)[:1] or [""])[0] for t in titles)
    templates = {
        "ends 'by <year>?'": lambda t: bool(re.search(r"\bby (?:19|20|21)\d\d\s*\??$", t, re.I)),
        "'The <...> of <...>'": lambda t: bool(re.match(r"^the\b", t, re.I)) and " of " in f" {t.lower()} "
        and len(t.split()) <= 8,
        "question title": lambda t: t.rstrip().endswith("?"),
    }
    out = {"count": len(titles), "first_word": {}, "templates": {}}
    for word, c in first.most_common(3):
        out["first_word"][word] = round(c / n, 2)
    for name, test in templates.items():
        out["templates"][name] = round(sum(1 for t in titles if test(t)) / n, 2)
    return out


def _clickbait(title: str) -> list[str]:
    low = title.lower()
    hits = [w for w in CLICKBAIT if w in low]
    caps = [w for w in re.findall(r"\b[A-Z]{3,}\b", title) if w not in _ACRONYM_OK]
    if len(caps) >= 2:
        hits.append("ALL-CAPS words: " + " ".join(caps[:4]))
    if "!!" in title or "??" in title:
        hits.append("repeated punctuation")
    emoji = sum(1 for ch in title if ord(ch) >= 0x1F000)
    if emoji > 3:
        hits.append(f"{emoji} emoji")
    return hits


def _title_overlap(title: str, script: str) -> float:
    """Share of the title's content words (5-letter stems) that occur in the script."""
    tw = {w[:5] for w in _content(_words(clean_title(title)))}
    if not tw:
        return 1.0
    sw = {w[:5] for w in _words(script)}
    return len(tw & sw) / len(tw)


# ---------------------------------------------------------------- history

def _run_dir_for(video_path: str) -> Path | None:
    if not video_path:
        return None
    p = Path(str(video_path))
    for cand in (p.parent, settings.runs_dir / p.parent.name):
        try:
            if cand.is_dir():
                return cand
        except Exception:
            continue
    return None


def _script_from_run(run_dir: Path) -> tuple[str, list[dict]]:
    """Narration and storyboard from a local run folder ("" / [] when none)."""
    try:
        qa = run_dir / "qa_report.json"
        if qa.exists():
            board = json.loads(qa.read_text(encoding="utf-8")).get("storyboard") or []
            text = " ".join(str(s.get("narration") or "") for s in board).strip()
            if text:
                return text, board
        lines = sorted(run_dir.glob("scene_*_line.txt"))
        if lines:
            text = " ".join(re.sub(r"\s+", " ", p.read_text(encoding="utf-8")) for p in lines).strip()
            board = [{"narration": "", "visual": "stock video" if (run_dir / f"clip_{p.name[:8]}.mp4").exists()
                      else "picture"} for p in lines]
            return text, board
        story = run_dir / "story.json"
        if story.exists():
            data = json.loads(story.read_text(encoding="utf-8"))
            text = " ".join(str(l.get("text") or "") for l in data.get("lines") or []).strip()
            return text, [{"narration": str(l.get("text") or ""), "visual": "map"} for l in data.get("lines") or []]
    except Exception:
        pass
    return "", []


def _music_of(run_dir: Path | None) -> str:
    try:
        if run_dir is not None:
            f = run_dir / "gen" / "music_track.wikimedia.json"
            if f.exists():
                return str(json.loads(f.read_text(encoding="utf-8")).get("title") or "")
    except Exception:
        pass
    return ""


def music_pool(channel) -> list[str]:
    """The owner's tracks this channel's videos draw from (music.py / map_video.py)."""
    try:
        from .music_moods import MUSIC_DIR, _NEAR, _tracks, mood_for

        if str(getattr(channel, "visuals", "")) == "map":
            folder = MUSIC_DIR / "history"
            return [p.name for p in (_tracks(folder) or _tracks(MUSIC_DIR / "epic"))]
        tracks = _tracks(MUSIC_DIR / str(getattr(channel, "id", "") or "_"))
        if not tracks:
            mood = mood_for(channel, None)
            tracks = _tracks(MUSIC_DIR / mood)
            for near in _NEAR.get(mood, ()):
                if len(tracks) >= 3:
                    break
                tracks += _tracks(MUSIC_DIR / near)
        return [p.name for p in tracks]
    except Exception:
        return []


def _estimated_music(channel, topic: str) -> str:
    try:
        import random

        if str(getattr(channel, "visuals", "")) == "map":
            return ""  # random per run, cannot be re-derived
        from .music_moods import mood_for, own_track

        track = own_track(channel, mood_for(channel, None), topic)
        return f"Music: {track.stem.partition(' - ')[0].strip()}" if track else "generated"
    except Exception:
        return ""


def history(channel, limit: int = HISTORY, exclude_topic: str = "", db_path: Path | None = None) -> list[dict]:
    """The channel's recent videos, newest first, each with its script where one
    can be found (this module's own records, Video QA storyboards, local run
    folders, the lesson files). Read-only."""
    cid = _cid(channel)
    try:
        ch = _channel(channel)
    except Exception:
        ch = None
    conn = _ro(db_path)
    if conn is None:
        return []
    out: list[dict] = []
    try:
        conn.row_factory = sqlite3.Row
        vids = conn.execute(
            "SELECT * FROM videos WHERE channel = ? ORDER BY id DESC LIMIT ?", (cid, limit * 2)).fetchall()
        checks, boards = {}, {}
        if _has_table(conn, "policy_checks"):
            for r in conn.execute("SELECT topic, script, signals FROM policy_checks WHERE channel = ? "
                                  "ORDER BY id", (cid,)):
                checks[r["topic"]] = (r["script"] or "", json.loads(r["signals"] or "{}"))
        if _has_table(conn, "video_qa"):
            for r in conn.execute("SELECT topic, report FROM video_qa WHERE channel = ? ORDER BY id", (cid,)):
                try:
                    boards[r["topic"]] = json.loads(r["report"]).get("storyboard") or []
                except Exception:
                    continue
    finally:
        conn.close()
    lessons: dict = {}
    if ch is not None:
        try:
            from .lessons import load_topics_for

            lessons = load_topics_for(ch)
        except Exception:
            lessons = {}
    seen = set()
    for v in vids:
        keys = v.keys()
        status = str(v["status"] or "")
        topic = str(v["topic"] or "")
        if status in _SKIP_STATUSES or topic == exclude_topic or (topic, v["content_type"]) in seen:
            continue
        seen.add((topic, v["content_type"]))
        item = {"topic": topic, "title": v["title"], "content_type": v["content_type"] or "short",
                "status": status, "created_at": v["created_at"], "video_url": v["video_url"] or "",
                "script": "", "board": [], "duration": None, "music": "", "music_estimated": False}
        raw_q = v["quality_report"] if "quality_report" in keys else None
        if raw_q:
            try:
                q = json.loads(raw_q)
            except Exception:
                try:  # stored as a Python dict repr
                    import ast

                    q = ast.literal_eval(raw_q)
                except Exception:
                    q = {}
            try:
                item["duration"] = float((q or {}).get("duration") or 0) or None
            except Exception:
                pass
        run_dir = _run_dir_for(v["video_path"])
        if topic in checks and checks[topic][0]:
            item["script"] = checks[topic][0]
            item["music"] = checks[topic][1].get("music") or ""
        if topic in boards:
            item["board"] = boards[topic]
            if not item["script"]:
                item["script"] = " ".join(str(s.get("narration") or "") for s in boards[topic]).strip()
        if run_dir is not None and (not item["script"] or not item["board"]):
            text, board = _script_from_run(run_dir)
            item["script"] = item["script"] or text
            item["board"] = item["board"] or board
        if not item["script"] and topic in lessons:
            raw = lessons[topic]
            item["script"] = " ".join(str(s.get("line") or "") for s in raw.get("scenes") or []).strip()
        item["music"] = item["music"] or _music_of(run_dir)
        if not item["music"] and ch is not None:
            item["music"] = _estimated_music(ch, topic)
            item["music_estimated"] = bool(item["music"])
        out.append(item)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- per-video measures

def _visual_stats(board: list[dict], run_dir: Path | None = None) -> dict:
    scenes = len(board)
    third = sum(1 for s in board if str(s.get("visual") or "") in ("stock video", "archive picture"))
    generated = [s for s in board if str(s.get("visual") or "") == "generated picture"]
    sources = [str(s.get("visual_source") or "") for s in board if s.get("visual_source")]
    if not scenes and run_dir is not None:
        try:
            scenes = len(list(run_dir.glob("scene_*_line.txt")))
            third = len(list(run_dir.glob("clip_scene_*.mp4")))
        except Exception:
            pass
    return {"scenes": scenes, "third_party_scenes": third,
            "third_party_share": round(third / scenes, 2) if scenes else 0.0,
            "generated_scenes": len(generated),
            "generated_styles": [str(s.get("visual_description") or "")[-200:] for s in generated][:6],
            "clip_sources": sources}


def _channel_json_flag(cid: str, key: str):
    """A key from the channel's raw channels.json entry (Channel drops unknown keys)."""
    try:
        data = json.loads((settings.root / "channels.json").read_text(encoding="utf-8"))
        for entry in data.get("channels") or []:
            if entry.get("id") == cid:
                return entry.get(key)
    except Exception:
        pass
    return None


def _is_realistic(style: str) -> bool:
    low = f" {style.lower()} "
    return any(w in low for w in _REALISTIC) and not any(w in low for w in _STYLIZED)


def synthetic_decision(channel, run_dir: Path | None = None, board: list[dict] | None = None,
                       judgement: dict | None = None) -> tuple[bool, str]:
    """Must this upload set status.containsSyntheticMedia = True?

    True when the video shows AI-generated pictures in a photorealistic style
    (a realistic scene that did not occur / a real place or event depicted),
    or the AI judgement says realistic AI visuals of real people or events.
    False for maps, cartoons/doodles, real stock footage, TTS narration and
    the owner's music (none of these is "realistic AI content" under
    support.google.com/youtube/answer/14328491). A channel can force the answer
    with "ai_disclosure": true/false in channels.json. Never raises.
    """
    try:
        ch = _channel(channel)
        forced = getattr(ch, "ai_disclosure", None)
        if forced is None:
            forced = _channel_json_flag(_cid(ch), "ai_disclosure")
        if isinstance(forced, bool):
            return forced, "set by the channel (ai_disclosure)"
        if run_dir is not None and (Path(run_dir) / "synthetic_media.txt").is_file():
            # anchor_lipsync.py left its marker: the AI news anchor is in the video.
            return True, "the AI news anchor (lip-synced) is in the video"
        if judgement and judgement.get("realistic_ai_visuals"):
            return True, "AI judgement: realistic AI visuals of real people, places or events"
        if board is None and run_dir is not None:
            _text, board = _script_from_run(Path(run_dir))
        board = board or []
        generated = [str(s.get("visual_description") or "") for s in board
                     if str(s.get("visual") or "") == "generated picture"]
        if generated:
            real = [g for g in generated if _is_realistic(g)]
            if real:
                return True, f"{len(real)} photorealistic AI-generated scene(s)"
            return False, "AI pictures are stylised (not realistic)"
        if run_dir is not None:
            gen = Path(run_dir) / "gen"
            if gen.is_dir() and any(gen.glob("*_fresh_*")):
                style = str(getattr(ch, "image_style", "") or "")
                return (_is_realistic(style),
                        "AI scene pictures in the channel's "
                        + ("photorealistic" if _is_realistic(style) else "stylised") + " style")
        if str(getattr(ch, "visuals", "")) == "map":
            return False, "map animation (not realistic)"
        if board:
            return False, "real footage / archive pictures only"
        style = str(getattr(ch, "image_style", "") or "")
        return _is_realistic(style), "from the channel's image style (no storyboard)"
    except Exception as exc:
        return False, f"could not decide: {str(exc)[:80]}"


def contains_synthetic_media(channel, video_path=None, metadata: dict | None = None) -> bool | None:
    """For youtube_upload.upload_video: the value for status.containsSyntheticMedia,
    or None to leave it unset. metadata["contains_synthetic_media"] (set by
    check_video's caller) wins; else decided from the run folder of video_path."""
    try:
        if metadata and isinstance(metadata.get("contains_synthetic_media"), bool):
            return metadata["contains_synthetic_media"]
        if channel is None:
            return None
        run_dir = Path(video_path).parent if video_path else None
        return synthetic_decision(channel, run_dir=run_dir)[0]
    except Exception:
        return None


def remember_disclosure(video_url_or_id: str, channel, value: bool) -> None:
    """Store the containsSyntheticMedia sent on upload, so a later status update
    (youtube_upload.release_video) sends it again: videos.update(part=status)
    clears status fields it is not given, and videos.list does not return it."""
    try:
        m = _ID.search(str(video_url_or_id or ""))
        vid = m.group(1) if m else str(video_url_or_id or "")
        if not vid:
            return
        conn = _connect()
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS policy_disclosures (video_id TEXT PRIMARY KEY, channel TEXT,"
                         " synthetic INTEGER NOT NULL, at TEXT NOT NULL)")
            conn.execute("INSERT OR REPLACE INTO policy_disclosures VALUES (?,?,?,?)",
                         (vid, _cid(channel), int(bool(value)), _now().isoformat()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def disclosure_for(video_url_or_id: str, channel) -> bool | None:
    """The value stored at upload, else the channel-level decision, else None. Never raises."""
    try:
        m = _ID.search(str(video_url_or_id or ""))
        vid = m.group(1) if m else str(video_url_or_id or "")
        conn = _ro()
        if conn is not None:
            try:
                if _has_table(conn, "policy_disclosures"):
                    row = conn.execute("SELECT synthetic FROM policy_disclosures WHERE video_id = ?",
                                       (vid,)).fetchone()
                    if row:
                        return bool(row[0])
            finally:
                conn.close()
        return contains_synthetic_media(channel) if channel is not None else None
    except Exception:
        return None


def _thumb_vec(image_or_path, portrait: bool | None = None):
    import cv2
    import numpy as np

    img = cv2.imread(str(image_or_path)) if not hasattr(image_or_path, "shape") else image_or_path
    if img is None:
        return None
    if portrait is None:
        portrait = img.shape[0] > img.shape[1]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    small = cv2.resize(gray, (36, 64) if portrait else (64, 36), interpolation=cv2.INTER_AREA)
    return portrait, small.astype(np.float32).ravel()


def _corr(a, b) -> float:
    import numpy as np

    if a is None or b is None or a.shape != b.shape:
        return 0.0
    a, b = a - a.mean(), b - b.mean()
    d = float(np.sqrt((a * a).sum() * (b * b).sum()))
    return float((a * b).sum() / d) if d else 0.0


def _channel_cards(cid: str, limit: int = 30, db_path: Path | None = None) -> list[tuple[bool, object]]:
    """(portrait, vector) of the channel's stored thumbnail cards, newest first."""
    out = []
    try:
        import cv2
        import numpy as np

        conn = _ro(db_path)
        if conn is None:
            return []
        try:
            rows = []
            for table in ("thumbnail_cards", "thumbnail_memory"):
                if _has_table(conn, table):
                    rows += conn.execute(f"SELECT video_id, image FROM {table} WHERE channel = ? "
                                         "ORDER BY saved_at DESC LIMIT ?", (cid, limit)).fetchall()
        finally:
            conn.close()
        seen = set()
        for vid, blob in rows:
            if vid in seen or not blob:
                continue
            seen.add(vid)
            img = cv2.imdecode(np.frombuffer(blob, np.uint8), cv2.IMREAD_COLOR)
            vec = _thumb_vec(img) if img is not None else None
            if vec:
                out.append(vec)
            if len(out) >= limit:
                break
    except Exception:
        return out
    return out


def thumbnail_sameness(cards: list) -> dict:
    """Mean pairwise layout correlation within each card shape."""
    pairs, high = [], 0
    for i in range(len(cards)):
        for j in range(i + 1, len(cards)):
            if cards[i][0] != cards[j][0]:
                continue
            c = _corr(cards[i][1], cards[j][1])
            pairs.append(c)
            high += c > 0.75
    if not pairs:
        return {"cards": len(cards), "mean_corr": None, "near_same_share": None}
    return {"cards": len(cards), "mean_corr": round(sum(pairs) / len(pairs), 2),
            "near_same_share": round(high / len(pairs), 2)}


# ---------------------------------------------------------------- AI judgement

def _judge(title: str, script: str, channel, visuals: dict) -> dict:
    """One AI call: story, payoff, title honesty, fiction-as-fact, realistic AI visuals."""
    from .genre_topics import _script_json

    ch = channel
    prompt = (
        "You review one YouTube video before upload for the YouTube Partner Program policies "
        "(reused / generic-repetitive / misleading content). Channel: "
        f"'{getattr(ch, 'name', '')}' (genre: {getattr(ch, 'genre', '')}).\n"
        f"TITLE: {clean_title(title)}\n"
        f"NARRATION (AI-written, read by a TTS voice):\n{script[:3500]}\n"
        f"VISUALS: {visuals.get('third_party_scenes', 0)} of {visuals.get('scenes', 0)} scenes are stock/archive "
        f"footage; {visuals.get('generated_scenes', 0)} are AI pictures in these styles: "
        f"{json.dumps(visuals.get('generated_styles', [])[:3], ensure_ascii=False)}\n\n"
        "Answer strictly:\n"
        "- story_arc: does the narration have a clear arc (hook, development, ending), not a list of loose facts?\n"
        "- payoff: does it answer/resolve what the opening promised?\n"
        "- insight: 0-10, how much explanation/perspective it adds beyond reading out facts.\n"
        "- title_matches: is the title's promise delivered by the narration?\n"
        "- clickbait: is the title maliciously misleading or sensational beyond the content?\n"
        "- fiction_as_fact: does it present invented people, events, artefacts or studies as real history/science?\n"
        "- realistic_ai_visuals: would the AI pictures look like REAL photos/footage of real people, places or "
        "events that a viewer could mistake for real?\n"
        "- notes: one sentence, the main fix if any.\n"
        'Return JSON: {"story_arc": true, "payoff": true, "insight": 6, "title_matches": true, '
        '"clickbait": false, "fiction_as_fact": false, "realistic_ai_visuals": false, "notes": "..."}'
    )
    data = _script_json(prompt)
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------- per-video check

def _add(reasons: list, level: str, code: str, text: str) -> None:
    reasons.append({"level": level, "code": code, "text": text})


def check_video(lesson, channel, content_type: str = "short", run_dir=None, metadata: dict | None = None,
                thumbnail_path=None, narration_seconds: float | None = None, duration: float | None = None,
                job_id: str = "", use_ai: bool = True, save: bool = True) -> dict:
    """Check one finished video before upload. Returns
    {"verdict": "pass"|"review"|"block", "reasons": [{"level","code","text"}],
     "signals": {...}, "contains_synthetic_media": bool, "synthetic_reason": str}.
    level is "block", "review" or "note". Never raises: on an internal error
    the verdict is "pass" with a note."""
    result = {"verdict": "pass", "reasons": [], "signals": {}, "contains_synthetic_media": False,
              "synthetic_reason": ""}
    try:
        ch = _channel(channel)
        cid = _cid(ch)
        run_dir = Path(run_dir) if run_dir else None
        metadata = metadata or {}
        title = str(metadata.get("title") or getattr(lesson, "title", "") or "")
        topic = str(getattr(lesson, "topic_key", "") or "")
        scenes = list(getattr(lesson, "scenes", []) or [])
        script = " ".join(str(getattr(s, "line", "") or "") for s in scenes).strip()
        board: list[dict] = []
        if run_dir is not None:
            run_text, board = _script_from_run(run_dir)
            script = script or run_text
        reasons, sig = result["reasons"], result["signals"]
        words = _words(script)
        sig["words"] = len(words)
        sig["music"] = _music_of(run_dir)

        # Duration and narration density.
        if duration is None and run_dir is not None:
            try:
                from .video import _audio_duration

                vp = run_dir / "video.mp4"
                duration = _audio_duration(vp) if vp.exists() else None
            except Exception:
                duration = None
        if not duration and narration_seconds:
            duration = narration_seconds
        sig["duration"] = round(duration, 1) if duration else None
        wpm = (len(words) / (duration / 60)) if duration else None
        sig["words_per_minute"] = round(wpm) if wpm else None
        if narration_seconds is not None and duration:
            sig["narration_coverage"] = round(min(1.0, narration_seconds / duration), 2)

        if not words or (narration_seconds is not None and narration_seconds < 1.0):
            _add(reasons, "block", "no_narration",
                 "No narration: a video without original voice-over is reused/slideshow content.")

        # Reused material.
        vis = _visual_stats(board, run_dir)
        sig.update({k: v for k, v in vis.items() if k != "generated_styles"})
        if vis["third_party_share"] >= 0.5 and wpm is not None and wpm < 90:
            _add(reasons, "review", "thin_narration_over_stock",
                 f"{vis['third_party_share']:.0%} of scenes are stock/archive footage but narration is only "
                 f"{wpm:.0f} words/min: too little commentary over third-party clips.")
        elif wpm is not None and wpm < 70 and words:
            _add(reasons, "review", "thin_narration", f"Only {wpm:.0f} words of narration per minute.")

        hist = history(cid, exclude_topic=topic)
        # Same stock clip in earlier videos.
        if vis["clip_sources"]:
            used = {src for h in hist for src in
                    (str(s.get("visual_source") or "") for s in h.get("board") or []) if src}
            again = [s for s in vis["clip_sources"] if s in used]
            sig["clips_used_before"] = len(again)
            if len(again) >= max(2, len(vis["clip_sources"]) // 3):
                _add(reasons, "note", "clip_reuse",
                     f"{len(again)} of {len(vis['clip_sources'])} stock clips were already used in earlier videos.")

        # Near-identical scripts.
        best, best_title = 0.0, ""
        for h in hist:
            if not h.get("script"):
                continue
            s = similarity(script, h["script"])
            if s > best:
                best, best_title = s, h["title"]
        sig["max_similarity"] = round(best, 2)
        sig["most_similar_title"] = clean_title(best_title)
        if best > BLOCK_SIMILARITY:
            _add(reasons, "block", "near_duplicate_script",
                 f"Script is {best:.0%} identical to '{clean_title(best_title)}'.")
        elif best > REVIEW_SIMILARITY:
            _add(reasons, "review", "similar_script",
                 f"Script is {best:.0%} similar to '{clean_title(best_title)}'.")

        # Template sameness (notes; they feed prompt_note).
        recent_titles = [h["title"] for h in hist[:TITLE_WINDOW]]
        if recent_titles:
            pats = title_patterns(recent_titles)
            first = (_words(clean_title(title))[:1] or [""])[0]
            share = pats["first_word"].get(first, 0.0)
            sig["title_first_word_share"] = share
            if share >= 0.5 and len(recent_titles) >= 8:
                _add(reasons, "note", "title_template",
                     f"Title starts with '{first.capitalize()}' like {share:.0%} of the last {len(recent_titles)} titles.")
            for name, s in pats["templates"].items():
                if name == "question title":
                    continue
                if s >= 0.5 and title_patterns([title])["templates"].get(name):
                    _add(reasons, "note", "title_template", f"Title fits the template {name} like {s:.0%} of recent titles.")
            frames = Counter(_opening_frame(h["script"]) for h in hist if h.get("script"))
            mine = _opening_frame(script)
            total = sum(frames.values())
            if total >= 8 and not _neutral_frame(mine) and frames.get(mine, 0) / total >= 0.4:
                _add(reasons, "note", "opening_template",
                     f"Opening line has the same shape ('{mine}') as {frames[mine] / total:.0%} of recent scripts.")
        if sig["music"]:
            same = sum(1 for h in hist[:20] if h.get("music") == sig["music"])
            if same >= 8:
                _add(reasons, "note", "same_music", f"Same music ({sig['music']}) as {same} of the last 20 videos.")

        # Thumbnail layout vs the channel's recent cards.
        if thumbnail_path:
            mine = _thumb_vec(thumbnail_path)
            if mine:
                corrs = [_corr(mine[1], v) for p, v in _channel_cards(cid, 20) if p == mine[0]]
                if corrs:
                    sig["thumbnail_max_corr"] = round(max(corrs), 2)
                    near = sum(1 for c in corrs if c > 0.75)
                    if near >= max(3, len(corrs) // 2):
                        _add(reasons, "note", "thumbnail_template",
                             f"Thumbnail layout matches {near} of the last {len(corrs)} cards.")

        # Metadata.
        bait = _clickbait(clean_title(title))
        if bait:
            _add(reasons, "review", "clickbait", "Clickbait in title: " + ", ".join(bait))
        overlap = _title_overlap(title, script)
        sig["title_script_overlap"] = round(overlap, 2)
        if words and overlap < 0.34:
            _add(reasons, "review", "title_script_mismatch",
                 f"Only {overlap:.0%} of the title's key words occur in the narration (misleading title?).")
        tags = metadata.get("tags") or []
        tag_chars = sum(len(str(t)) + 1 for t in tags)
        hashtags = len(re.findall(r"#\w+", f"{title} {metadata.get('description') or ''}"))
        sig.update({"tags": len(tags), "tag_chars": tag_chars, "hashtags": hashtags})
        if hashtags > 60:
            _add(reasons, "review", "hashtags", f"{hashtags} hashtags: over 60 and YouTube ignores all of them.")
        elif hashtags > 15:
            _add(reasons, "note", "hashtags", f"{hashtags} hashtags; keep 3-5 relevant ones.")
        if len(tags) > 30 or tag_chars > 500:
            _add(reasons, "note", "tags", f"{len(tags)} tags ({tag_chars} chars): trim to the relevant ones.")

        # One AI judgement.
        judgement: dict = {}
        if use_ai and words:
            try:
                judgement = _judge(title, script, ch, vis)
                sig["ai"] = {k: judgement.get(k) for k in ("story_arc", "payoff", "insight", "title_matches",
                                                           "clickbait", "fiction_as_fact", "realistic_ai_visuals",
                                                           "notes")}
            except Exception as exc:
                sig["ai_error"] = str(exc)[:160]
        if judgement:
            if judgement.get("fiction_as_fact"):
                _add(reasons, "review", "fiction_as_fact",
                     "Presents invented people/events/studies as real: " + str(judgement.get("notes") or "")[:200])
            if judgement.get("clickbait") or judgement.get("title_matches") is False:
                _add(reasons, "review", "misleading_title", "AI: the title over-promises or does not match the video.")
            if judgement.get("story_arc") is False and judgement.get("payoff") is False:
                _add(reasons, "review" if (wpm or 999) < 100 else "note", "no_story",
                     "No clear story arc or payoff: reads like loose facts.")

        synthetic, why = synthetic_decision(ch, run_dir=run_dir, board=board or None, judgement=judgement)
        result["contains_synthetic_media"], result["synthetic_reason"] = synthetic, why

        levels = {r["level"] for r in reasons}
        result["verdict"] = "block" if "block" in levels else "review" if "review" in levels else "pass"
        if save:
            try:
                conn = _connect()
                try:
                    conn.execute(
                        "INSERT INTO policy_checks (channel, job_id, topic, title, content_type, verdict, reasons,"
                        " signals, script, synthetic, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, job_id or (run_dir.name if run_dir else ""), topic, title, content_type,
                         result["verdict"], json.dumps(reasons, ensure_ascii=False),
                         json.dumps(sig, ensure_ascii=False, default=str), script, int(synthetic),
                         _now().isoformat()))
                    conn.commit()
                finally:
                    conn.close()
            except Exception as exc:
                sig["save_error"] = str(exc)[:160]
    except Exception as exc:
        result["verdict"] = "pass"
        result["reasons"].append({"level": "note", "code": "check_failed", "text": f"policy check failed: {exc}"[:240]})
    return result


# ---------------------------------------------------------------- channel audit

def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def audit_channel(channel_id: str, use_ai: bool = False, save: bool = True, db_path: Path | None = None) -> dict:
    """YPP readiness of one channel: a 0-100 score, the measured signals and the
    top fixes (largest penalty first). use_ai=True adds one AI call over the
    recent titles (fiction presented as fact / misleading titles)."""
    out: dict = {"channel": channel_id, "score": None, "fixes": [], "signals": {}, "sources": SOURCES,
                 "created_at": _now().isoformat()}
    try:
        ch = _channel(channel_id)
        hist = history(channel_id, db_path=db_path)
        sig = out["signals"]
        penalties: list[tuple[float, str]] = []
        sig["videos"] = len(hist)
        if not hist:
            out["score"] = 100
            out["fixes"] = ["No videos yet."]
            return out

        # Titles.
        titles = [h["title"] for h in hist[:TITLE_WINDOW]]
        pats = title_patterns(titles)
        sig["titles"] = pats
        if pats["first_word"] and pats["count"] >= 8:
            word, share = next(iter(pats["first_word"].items()))
            p = 20 * _clamp((share - 0.3) / 0.6)
            if p >= 1:
                penalties.append((p, f"{share:.0%} of the last {pats['count']} titles start with "
                                     f"'{word.capitalize()}'. Vary the title form (how/what/number/statement)."))
        for name, share in pats["templates"].items():
            if name == "question title" or pats["count"] < 8:
                continue
            p = 10 * _clamp((share - 0.4) / 0.5)
            if p >= 1:
                penalties.append((p, f"{share:.0%} of recent titles fit the template {name}."))

        scripts = [h for h in hist if h.get("script")]
        sig["scripts_found"] = len(scripts)
        # Openings.
        frames = Counter(_opening_frame(h["script"]) for h in scripts)
        # "_ _ ." (opens on a content word, a statement) is the neutral case, not a template.
        frames = Counter({f: c for f, c in frames.items() if not _neutral_frame(f)}) or Counter()
        if frames:
            frame, n = frames.most_common(1)[0]
            share = n / len(scripts)
            sig["opening"] = {"top_frame": frame, "share": round(share, 2),
                              "first_words": dict(Counter((_words(h["script"])[:1] or [""])[0]
                                                          for h in scripts).most_common(3))}
            p = 10 * _clamp((share - 0.4) / 0.5)
            if p >= 1 and len(scripts) >= 6:
                penalties.append((p, f"{share:.0%} of scripts open the same way ('{frame}'). "
                                     "Vary the hook: a scene, a number, a claim, a person."))
        # Similarity.
        sims, dupes = [], []
        for i in range(len(scripts)):
            for j in range(i + 1, len(scripts)):
                if scripts[i]["content_type"] != scripts[j]["content_type"]:
                    continue
                s = similarity(scripts[i]["script"], scripts[j]["script"])
                sims.append(s)
                if s > BLOCK_SIMILARITY:
                    dupes.append((round(s, 2), clean_title(scripts[i]["title"]), clean_title(scripts[j]["title"])))
        if sims:
            mean = sum(sims) / len(sims)
            sig["script_similarity"] = {"mean": round(mean, 2), "max": round(max(sims), 2), "pairs": len(sims),
                                        "near_duplicates": dupes[:5]}
            p = 15 * _clamp((mean - 0.2) / 0.3)
            if p >= 1:
                penalties.append((p, f"Average script similarity {mean:.2f}: scripts read alike."))
            if dupes:
                penalties.append((10, f"{len(dupes)} near-duplicate script pair(s) (>{BLOCK_SIMILARITY}), e.g. "
                                      f"'{dupes[0][1]}' vs '{dupes[0][2]}'."))
        # Boilerplate sentences.
        if len(scripts) >= 5:
            counts = Counter()
            per = []
            for h in scripts:
                sents = {_norm_sentence(s) for s in _sentences(h["script"]) if len(_words(s)) >= 4}
                per.append(sents)
                counts.update(sents)
            common = {s for s, c in counts.items() if c >= max(3, 0.3 * len(scripts))}
            shares = []
            for h, sents in zip(scripts, per):
                total = len(_words(h["script"])) or 1
                shares.append(sum(len(s.split()) for s in sents & common) / total)
            b = sum(shares) / len(shares)
            sig["boilerplate"] = {"share": round(b, 2), "sentences": sorted(common, key=lambda s: -counts[s])[:3]}
            p = 10 * _clamp((b - 0.08) / 0.2)
            if p >= 1:
                penalties.append((p, f"{b:.0%} of each script is the same repeated sentences "
                                     f"(e.g. '{sig['boilerplate']['sentences'][0][:70]}')."))
        # Length variation (shorts only, informational).
        lengths = [len(_words(h["script"])) for h in scripts if h["content_type"] == "short"]
        if len(lengths) >= 6:
            m = sum(lengths) / len(lengths)
            sd = (sum((x - m) ** 2 for x in lengths) / len(lengths)) ** 0.5
            sig["short_script_words"] = {"mean": round(m), "cv": round(sd / m, 2) if m else 0}
            if m and sd / m < 0.08:
                penalties.append((3, f"Every Short is ~{m:.0f} words (variation {sd / m:.0%}): same length each time."))
        # Music.
        music = Counter(h["music"] for h in hist[:20] if h.get("music") and h["music"] != "generated")
        pool = music_pool(ch)
        sig["music"] = {"pool": pool, "top": music.most_common(2),
                        "estimated": any(h.get("music_estimated") for h in hist[:20])}
        if pool and len(pool) <= 2:
            penalties.append((5, f"Only {len(pool)} music track(s) available to this channel "
                                 f"({', '.join(pool)}): every video sounds the same. Add more tracks."))
        elif music:
            track, n = music.most_common(1)[0]
            share = n / max(1, sum(music.values()))
            if share >= 0.5:
                penalties.append((5 * _clamp((share - 0.4) / 0.6) + 1, f"{share:.0%} of recent videos use {track}."))
        # Thumbnails.
        th = thumbnail_sameness(_channel_cards(channel_id, 20, db_path))
        sig["thumbnails"] = th
        if th.get("mean_corr") is not None:
            p = 10 * _clamp((th["mean_corr"] - 0.45) / 0.4)
            if p >= 1:
                penalties.append((p, f"Thumbnails look alike (layout correlation {th['mean_corr']:.2f}, "
                                     f"{th['near_same_share']:.0%} of pairs near-identical)."))
        # Reused material and narration density.
        boards = [h for h in hist if h.get("board")]
        if boards:
            shares = [_visual_stats(h["board"])["third_party_share"] for h in boards]
            sig["third_party_share"] = round(sum(shares) / len(shares), 2)
            src = Counter(str(s.get("visual_source") or "") for h in boards for s in h["board"]
                          if s.get("visual_source"))
            reused = sum(c for c in src.values() if c > 1)
            total = sum(src.values())
            sig["clip_reuse"] = {"clips": total, "in_more_than_one_video": reused,
                                 "share": round(reused / total, 2) if total else 0}
            if total and reused / total > 0.1:
                penalties.append((5 * _clamp(reused / total / 0.3) + 1,
                                  f"{reused / total:.0%} of stock clips appear in more than one video."))
        wpms = [len(_words(h["script"])) / (h["duration"] / 60) for h in hist if h.get("script") and h.get("duration")]
        if wpms:
            w = sum(wpms) / len(wpms)
            sig["words_per_minute"] = round(w)
            stock = sig.get("third_party_share", 0)
            if w < 100 and stock >= 0.5:
                penalties.append((10, f"Narration averages {w:.0f} words/min over {stock:.0%} stock footage: "
                                      "too little commentary for reused clips."))
            elif w < 90:
                penalties.append((5, f"Narration averages only {w:.0f} words/min."))
        missing = [h for h in hist if not h.get("script")]
        sig["no_script_found"] = len(missing)
        # Metadata.
        bait = [clean_title(t) for t in titles if _clickbait(clean_title(t))]
        if bait:
            penalties.append((min(5, len(bait)), f"{len(bait)} clickbait-style titles, e.g. '{bait[0]}'."))
        # Synthetic disclosure.
        recent_boards = [s for h in hist[:15] for s in (h.get("board") or [])]
        need = synthetic_decision(ch, board=recent_boards or None)
        sig["synthetic_disclosure"] = {"needed": need[0], "why": need[1]}
        if need[0]:
            disclosed = 0
            try:
                conn = _ro(db_path)
                if conn is not None and _has_table(conn, "policy_checks"):
                    disclosed = conn.execute("SELECT COUNT(*) FROM policy_checks WHERE channel=? AND synthetic=1",
                                             (channel_id,)).fetchone()[0]
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            uploaded = sum(1 for h in hist if h.get("video_url"))
            if uploaded > disclosed:
                penalties.append((8, f"Photorealistic AI pictures ({need[1]}) but {uploaded - disclosed} uploaded "
                                     "videos carry no AI disclosure: set 'Altered or synthetic content' = Yes "
                                     "(containsSyntheticMedia)."))
        # Optional AI read of the titles.
        if use_ai and titles:
            try:
                from .genre_topics import _script_json

                data = _script_json(
                    "These are the latest YouTube titles of the channel "
                    f"'{getattr(ch, 'name', channel_id)}' (genre: {getattr(ch, 'genre', '')}):\n"
                    + "\n".join(f"- {clean_title(t)}" for t in titles[:30])
                    + "\n\nWhich titles present as PAST or PRESENT fact an event, person, place or artefact that "
                      "probably does not exist (invented history/science passed off as real)? A question about a "
                      "possible FUTURE technology is not invented; real but obscure subjects are not invented. "
                      "Which titles are maliciously misleading clickbait (promise something the topic cannot "
                      "deliver)? Dramatic but accurate framing is fine. Return JSON: "
                      '{"invented": ["title", ...], "misleading": ["title", ...], "note": "one sentence"}')
                invented = [t for t in (data or {}).get("invented") or [] if isinstance(t, str)]
                sig["ai_titles"] = {"invented": invented[:10], "misleading": (data or {}).get("misleading") or [],
                                    "note": (data or {}).get("note")}
                if invented:
                    penalties.append((min(15, 3 * len(invented)),
                                      f"{len(invented)} titles look like invented history/facts presented as real, "
                                      f"e.g. '{invented[0]}'."))
            except Exception as exc:
                sig["ai_error"] = str(exc)[:160]

        penalties.sort(key=lambda p: -p[0])
        out["score"] = max(0, round(100 - sum(p for p, _ in penalties)))
        out["fixes"] = [text for _p, text in penalties[:8]]
        out["penalties"] = [{"points": round(p, 1), "fix": text} for p, text in penalties]
        out["notes"] = _notes_from(sig)
        if save:
            conn = _connect()
            try:
                conn.execute("INSERT INTO policy_audits (channel, created_at, score, result) VALUES (?,?,?,?)",
                             (channel_id, out["created_at"], out["score"],
                              json.dumps(out, ensure_ascii=False, default=str)))
                conn.commit()
            finally:
                conn.close()
    except Exception as exc:
        out["error"] = str(exc)[:240]
    return out


def audit_all(use_ai: bool = False) -> dict:
    """audit_channel for every non-builtin channel: {channel_id: result}."""
    results = {}
    try:
        from .channels import load_channels

        channels = [c for c in load_channels() if not getattr(c, "builtin", False)]
    except Exception as exc:
        return {"error": str(exc)[:200]}
    for ch in channels:
        results[ch.id] = audit_channel(ch.id, use_ai=use_ai)
    return results


def summary(db_path: Path | None = None) -> dict:
    """Dashboard data: each channel's latest audit and the last 7 days of checks."""
    out: dict = {"channels": {}, "checks_7d": {}, "sources": SOURCES}
    try:
        conn = _ro(db_path)
        if conn is None:
            return out
        try:
            if _has_table(conn, "policy_audits"):
                for cid, created, score, result in conn.execute(
                        "SELECT channel, created_at, score, result FROM policy_audits a WHERE id = "
                        "(SELECT MAX(id) FROM policy_audits b WHERE b.channel = a.channel)"):
                    data = json.loads(result)
                    out["channels"][cid] = {"score": score, "created_at": created, "fixes": data.get("fixes", [])[:5]}
            if _has_table(conn, "policy_checks"):
                since = (_now() - timedelta(days=7)).isoformat()
                for cid, verdict, n in conn.execute(
                        "SELECT channel, verdict, COUNT(*) FROM policy_checks WHERE created_at >= ? GROUP BY 1, 2",
                        (since,)):
                    out["checks_7d"].setdefault(cid, {})[verdict] = n
        finally:
            conn.close()
    except Exception as exc:
        out["error"] = str(exc)[:200]
    return out


# ---------------------------------------------------------------- prompt note

def _notes_from(sig: dict) -> list[str]:
    notes = []
    titles = sig.get("titles") or {}
    if titles.get("first_word"):
        word, share = next(iter(titles["first_word"].items()))
        if share >= 0.4 and titles.get("count", 0) >= 8:
            notes.append(f"Do not start the title with '{word.capitalize()}' ({share:.0%} of recent titles do); "
                         "use another form, e.g. a 'How', a 'What if', a number or a plain statement.")
    for name, share in (titles.get("templates") or {}).items():
        if name != "question title" and share >= 0.5:
            notes.append(f"Avoid the title template {name} ({share:.0%} of recent titles).")
    op = sig.get("opening") or {}
    if op.get("share", 0) >= 0.4:
        first = ", ".join(f"'{w}'" for w in list((op.get("first_words") or {}).keys())[:2])
        notes.append(f"Vary the opening line: {op['share']:.0%} of recent scripts open the same way "
                     f"(starting {first}). Open with a scene, a person, a number or a claim instead.")
    bp = sig.get("boilerplate") or {}
    if bp.get("share", 0) >= 0.12 and bp.get("sentences"):
        notes.append(f"Do not reuse stock sentences such as '{bp['sentences'][0][:80]}'; write each line for this story.")
    sim = sig.get("script_similarity") or {}
    if sim.get("mean", 0) >= 0.3:
        notes.append("Recent scripts read alike: give this one its own structure, angle and ending.")
    if (sig.get("ai_titles") or {}).get("invented"):
        notes.append("Only real, verifiable people, places, events and artefacts; never invent them.")
    return notes


def _live_title_notes(cid: str) -> list[str]:
    """Title/opening notes straight from the videos table (no audit yet)."""
    conn = _ro()
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT title FROM videos WHERE channel = ? AND status NOT IN "
                            "('quality_failed','duplicate_blocked') ORDER BY id DESC LIMIT ?",
                            (cid, TITLE_WINDOW)).fetchall()
    finally:
        conn.close()
    return _notes_from({"titles": title_patterns([r[0] for r in rows])})


def prompt_note(channel_id) -> str:
    """What the next script/title should vary, as a block for the script prompt,
    or "" when nothing (read-only, cheap, never raises)."""
    try:
        cid = _cid(channel_id)
        if not cid:
            return ""
        notes: list[str] = []
        conn = _ro()
        if conn is not None:
            try:
                row = None
                if _has_table(conn, "policy_audits"):
                    row = conn.execute("SELECT created_at, result FROM policy_audits WHERE channel = ? "
                                       "ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
            finally:
                conn.close()
            if row:
                created = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if _now() - created <= timedelta(days=AUDIT_MAX_AGE_DAYS):
                    notes = list(json.loads(row[1]).get("notes") or [])
        if not notes:
            notes = _live_title_notes(cid)
        if not notes:
            return ""
        lines = "\n".join(f"- {n}" for n in notes[:5])
        return ("\nVARY THIS VIDEO (YouTube rejects channels whose videos look template-made):\n"
                f"{lines}\n"
                "Keep the channel's voice and the rules above; change the form, not the facts.\n")
    except Exception:
        return ""
