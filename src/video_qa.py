"""Video QA gate: every video is checked between "rendered" and "published".

Growth prompt 1 (the owner's choice, 2026-12-02). Each check returns issues
with a severity, the scene, the time in the video, the evidence and the fix:

  critical  the video is blocked: never uploaded or cross-posted anywhere, and
            it can never be approved
  review    something to look at; the video STILL goes up and the owner gets a
            Telegram warning (the owner's decision, 2026-12-02: a video never
            waits for a review item)
  major     4 or more majors block the video
  minor     noted only

Checks: script (old padding sentences, a sentence reused in 2+ other videos, a
sentence in two scenes, near-duplicate scenes, an ending that trails off),
facts (fact-checked channels: every dated or named line against the FULL
Wikipedia article; impossible dates and future years in the past tense on every
channel), storyboard (each scene's real start, its narration and the footage
on screen), render, subtitles and metadata (hashtags, size, chapters, credits,
source link).

The checked metadata is saved as metadata.json next to the video and the queued
uploader uploads exactly that; qa_report.json and scene_timings.json stay in the
run folder and in the kept artifact. Videos made before the gate have no report
and keep the old behaviour.
"""
from __future__ import annotations

import difflib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

SEVERITIES = ("critical", "review", "major", "minor")
REPORT_FILE = "qa_report.json"
METADATA_FILE = "metadata.json"
TIMINGS_FILE = "scene_timings.json"

# The only stock padding the bot ever wrote (removed 2026-11-03), and phrases
# of the same kind. A script that contains them was padded, not written.
_FILLER = [
    r"\bthis scene (?:also )?(?:reinforces|shows|highlights|illustrates|demonstrates)\b",
    r"\bthe central idea of\b",
    r"\beasy-to-follow detail\b",
    r"\bfresh,? easy-to-follow\b",
    # Older long-video padding (Crime, SnuggleMoon up to 2 Nov), found in real
    # scripts by this gate (2026-12-02).
    r"\bthis detail matters because it changes how\b",
    r"\bthis moment adds useful context\b",
    r"\bthe lesson becomes practical when we connect it\b",
    r"\bthis part matters because it shows\b",
]
_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], start=1)}
_MONTH_DAYS = {1: 31, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30, 7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}
_PAST = re.compile(r"\b(?:was|were|had|did|became|died|won|lost|began|ended|fought|killed|born|happened)\b", re.I)
_FUTURE = re.compile(r"\b(?:will|expected|expects|plans?|planned|scheduled|until|could|would|may|might|"
                     r"set to|by the end of|projected|forecast|aims?|target)\b", re.I)
# Capitalised words that are not names.
_NOT_NAMES = {
    "the", "a", "an", "he", "she", "it", "they", "we", "you", "i", "his", "her", "their", "its", "our",
    "this", "that", "these", "those", "there", "then", "when", "while", "after", "before", "but", "and",
    "or", "so", "yet", "in", "on", "at", "by", "for", "from", "with", "as", "of", "to", "into", "over",
    "during", "within", "without", "under", "between", "among", "one", "two", "three", "four", "five",
    "first", "second", "third", "last", "next", "today", "tonight", "yesterday", "tomorrow", "now",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "god", "mr", "mrs",
    "ms", "dr", "sir", "saint", "st", "no", "yes", "not", "if", "what", "why", "how", "who", "where",
    "which", "even", "still", "only", "just", "all", "some", "many", "most", "each", "every", "both",
    "like", "share", "subscribe", "comment", "comments", "youtube", "video", "story", "episode",
    "american", "americans", "english", "british", "french", "german", "italian", "spanish", "irish",
    "mexican", "chinese", "japanese", "russian", "soviet", "european", "african", "indian", "asian",
    "christmas", "easter", "war", "world", "army", "navy", "president", "general", "captain", "king",
    "queen", "prince", "princess", "lord", "lady", "chapter", "part", "act", "ok", "okay", *_MONTHS,
}
_STOP = {
    "the", "and", "with", "from", "that", "this", "into", "over", "under", "about", "their", "there",
    "which", "while", "where", "when", "what", "were", "have", "been", "being", "they", "them", "then",
    "than", "your", "will", "would", "could", "should", "just", "like", "very", "more", "most", "some",
    "video", "stock", "footage", "free", "close", "view", "shot", "background", "slow", "motion",
}


# ------------------------------------------------------------------ helpers
def _issue(check: str, severity: str, evidence: str, fix: str, scene: int | None = None,
           time: float | None = None) -> dict:
    return {"check": check, "severity": severity, "scene": scene,
            "time": None if time is None else round(float(time), 1),
            "evidence": str(evidence)[:400], "fix": fix}


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", str(text or "").lower()).split())


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?۔])\s+", str(text or "").strip()) if s.strip()]


def _plain(text: str) -> str:
    """Accents dropped, so Guzmán in a script matches Guzman or Guzmán in the article."""
    import unicodedata

    text = str(text or "").translate(_LETTERS)
    return "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))


# Letters that are not "a letter plus an accent", so NFKD leaves them (Skłodowska).
_LETTERS = str.maketrans({"ł": "l", "Ł": "L", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D", "ß": "ss",
                          "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ı": "i"})


def _stem(word: str) -> str:
    """Words match on their first five letters (volcano / volcanic)."""
    return _plain(word).lower()[:5]


def _in_article(name: str, stems: set[str]) -> bool:
    """Every part of a name (O'Banion, All-Star, Héctor) is a word of the article."""
    parts = [p for p in re.split(r"[-'’]", _plain(name)) if len(p) >= 3 and p.isalpha()]
    for part in parts:
        key = part.lower()[:5]
        if key not in stems and not (len(key) < 5 and any(s.startswith(key) for s in stems)):
            return False
    return True


def _content_stems(text: str) -> set[str]:
    return {_stem(w) for w in re.findall(r"[A-Za-z]{4,}", str(text or "")) if w.lower() not in _STOP}


def _end_calls() -> set[str]:
    try:
        from .pipeline import _END_CALL, _END_CALL_UR

        return {_norm(s) for call in [*_END_CALL.values(), _END_CALL_UR[0]] for s in sentences(call)}
    except Exception:
        return set()


def _without_end_call(line: str, calls: set[str]) -> str:
    return " ".join(s for s in sentences(line) if _norm(s) not in calls)


def _clock(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def load_timings(run_dir: Path) -> list[dict]:
    try:
        rows = json.loads((Path(run_dir) / TIMINGS_FILE).read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def _scene_time(timings: list[dict], scene: int) -> float | None:
    for row in timings:
        if int(row.get("scene") or 0) == scene:
            return float(row.get("start") or 0)
    return None


# ------------------------------------------------------------------ chapters from real scene starts
def chapter_points(timings: list[dict]) -> list[tuple[float, str]]:
    """(start, label) chapters at real scene starts: 0:00 first, at least 10 s
    apart (more on a long video, so there are about 12), at least three, or none."""
    if len(timings) < 3:
        return []
    total = float(timings[-1].get("end") or timings[-1].get("start") or 0)
    gap = max(10.0, total / 12)
    points: list[tuple[float, str]] = [(0.0, str(timings[0].get("label") or "Introduction"))]
    for row in timings[1:]:
        start = float(row.get("start") or 0)
        if start - points[-1][0] >= gap and total - start >= 10:
            points.append((start, str(row.get("label") or f"Part {len(points) + 1}")))
    return points if len(points) >= 3 else []


def chapters_text(timings: list[dict]) -> str:
    return "\n".join(f"{_clock(start)} {label}" for start, label in chapter_points(timings))


# ------------------------------------------------------------------ 1. script
_CORPUS: dict[str, dict[str, set[str]]] = {}


def _channel_corpus(channel) -> dict[str, set[str]]:
    """{topic key: normalised sentences of 8+ words} of the channel's other scripts."""
    key = str(getattr(channel, "id", "") or "")
    if key in _CORPUS:
        return _CORPUS[key]
    corpus: dict[str, set[str]] = {}
    try:
        from .lessons import load_topics_for

        for topic, raw in load_topics_for(channel).items():
            if not isinstance(raw, dict):
                continue
            lines = [str(row.get("line") or "") for row in raw.get("scenes") or [] if isinstance(row, dict)]
            corpus[topic] = {_norm(s) for line in lines for s in sentences(line) if len(s.split()) >= 8}
    except Exception as exc:
        print(f"[qa] other scripts not read ({exc})")
    _CORPUS[key] = corpus
    return corpus


def check_script(lesson, channel, timings: list[dict]) -> list[dict]:
    issues: list[dict] = []
    calls = _end_calls()
    lines = [_without_end_call(scene.line, calls) for scene in lesson.scenes]
    for number, line in enumerate(lines, start=1):
        when = _scene_time(timings, number)
        for pattern in _FILLER:
            found = re.search(pattern, line, re.I)
            if found:
                issues.append(_issue("script", "major", f"stock filler: \"{found.group(0)}\" in \"{line[:160]}\"",
                                     "write the scene again in its own words", number, when))
                break
        else:
            # The Chronovanta bot's list of padding phrases (TEMPLATE_PHRASES, copied).
            hit = next((phrase for phrase in TEMPLATE_PHRASES if phrase in line.lower()), None)
            if hit:
                issues.append(_issue("script", "major", f"stock filler: \"{hit}\" in \"{line[:160]}\"",
                                     "write the scene again in its own words", number, when))
    # The same sentence in two scenes.
    seen: dict[str, int] = {}
    for number, line in enumerate(lines, start=1):
        for sentence in sentences(line):
            key = _norm(sentence)
            if len(key.split()) < 6:
                continue
            if key in seen and seen[key] != number:
                issues.append(_issue("script", "major", f"scenes {seen[key]} and {number} both say \"{sentence[:140]}\"",
                                     "say it once", number, _scene_time(timings, number)))
            seen.setdefault(key, number)
    # Near-duplicate scenes.
    normed = [_norm(line) for line in lines]
    for a in range(len(normed)):
        for b in range(a + 1, len(normed)):
            if len(normed[a]) > 30 and difflib.SequenceMatcher(None, normed[a], normed[b]).ratio() >= 0.85:
                issues.append(_issue("script", "major", f"scenes {a + 1} and {b + 1} are nearly the same",
                                     "rewrite one of them", b + 1, _scene_time(timings, b + 1)))
    # A sentence used in 2+ other videos of this channel.
    if channel is not None:
        corpus = _channel_corpus(channel)
        for number, line in enumerate(lines, start=1):
            for sentence in sentences(line):
                key = _norm(sentence)
                if len(key.split()) < 8 or key in calls:
                    continue
                others = [t for t, s in corpus.items() if t != lesson.topic_key and key in s]
                if len(others) >= 2:
                    issues.append(_issue("script", "major",
                                         f"\"{sentence[:140]}\" is also in {len(others)} other videos ({others[0]}, ...)",
                                         "write a sentence of its own", number, _scene_time(timings, number)))
    # An ending that trails off.
    last = lines[-1].strip() if lines else ""
    if last and (not re.search(r"[.!?۔][\"'”’)]*$", last) or last.endswith(("...", "…"))):
        issues.append(_issue("script", "major", f"the last scene trails off: \"...{last[-100:]}\"",
                             "finish the story with an answer", len(lines), _scene_time(timings, len(lines))))
    return issues


# ------------------------------------------------------------------ 2. facts
_ARTICLES: dict[str, str] = {}


def article_text(url: str) -> str:
    """The FULL plain text of a Wikipedia article (not the shortened story text)."""
    if url in _ARTICLES:
        return _ARTICLES[url]
    from .verified_facts import _api

    parsed = urlparse(url)
    title = unquote(parsed.path.rsplit("/", 1)[-1]).replace("_", " ")
    base = f"{parsed.scheme or 'https'}://{parsed.netloc or 'en.wikipedia.org'}/w/api.php"
    data = _api({"action": "query", "prop": "extracts", "explaintext": "1", "redirects": "1", "titles": title}, base)
    pages = (data.get("query") or {}).get("pages") or []
    text = " ".join(str(page.get("extract") or "") for page in pages)
    if not text.strip():
        raise RuntimeError(f"the article '{title}' came back empty")
    _ARTICLES[url] = text
    return text


def _names(line: str) -> list[str]:
    """Capitalised words that are not the first word of a sentence: the names."""
    found: list[str] = []
    for sentence in sentences(line):
        words = re.findall(r"[A-Za-z][\w'’-]*", sentence)
        for word in words[1:]:
            clean = re.sub(r"['’]s$", "", word).strip("'’-")
            if clean[:1].isupper() and len(clean) >= 3 and clean.lower() not in _NOT_NAMES:
                found.append(clean)
    return found


def date_problems(lesson, timings: list[dict], now: datetime | None = None) -> list[dict]:
    """Impossible dates (Feb 30) and a future year told in the past tense: on every channel."""
    issues: list[dict] = []
    year_now = (now or datetime.now(timezone.utc)).year
    for number, scene in enumerate(lesson.scenes, start=1):
        when = _scene_time(timings, number)
        for sentence in sentences(scene.line):
            low = sentence.lower()
            for month, day in [*re.findall(r"\b([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?\b", low),
                               *[(m, d) for d, m in re.findall(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]+)\b", low)]]:
                if month in _MONTHS and not 1 <= int(day) <= _MONTH_DAYS[_MONTHS[month]]:
                    issues.append(_issue("facts", "critical", f"impossible date: {month.title()} {day} in \"{sentence[:140]}\"",
                                         "check the date in the source", number, when))
            for year in re.findall(r"\b(20\d{2}|2[1-9]\d{2})\b", sentence):
                if int(year) > year_now and _PAST.search(sentence) and not _FUTURE.search(sentence):
                    issues.append(_issue("facts", "critical", f"{year} is in the future but told as past: \"{sentence[:140]}\"",
                                         "fix the year or the tense", number, when))
    return issues


def check_facts(lesson, channel, timings: list[dict]) -> list[dict]:
    issues = date_problems(lesson, timings)
    try:
        from .verified_facts import is_verified_channel, source_url

        verified = channel is not None and is_verified_channel(channel)
    except Exception:
        verified = False
    if not verified:
        return issues
    url = source_url(channel, lesson.topic_key)
    if not url:
        issues.append(_issue("facts", "critical", "this fact-checked script has no source article",
                             "write it again from a Wikipedia article"))
        return issues
    try:
        text = article_text(url)
    except Exception as exc:
        issues.append(_issue("facts", "review", f"the source could not be read ({exc})",
                             "check the facts by hand", None, None))
        return issues
    article_years = set(re.findall(r"\b\d{4}\b", text))
    article_stems = {_stem(w) for w in re.findall(r"[A-Za-z]{3,}", _plain(text))}
    calls = _end_calls()
    unsupported = 0
    for number, scene in enumerate(lesson.scenes, start=1):
        line = _without_end_call(scene.line, calls)
        years = re.findall(r"\b(1[0-9]{3}|20[0-9]{2})\b", line)
        names = _names(line)
        if not years and not names:
            continue
        missing = [y for y in years if y not in article_years] + \
                  [n for n in dict.fromkeys(names) if not _in_article(n, article_stems)]
        if missing:
            unsupported += 1
            issues.append(_issue("facts", "review", f"not in the article: {', '.join(missing[:6])} (\"{line[:120]}\")",
                                 "check this line against the source", number, _scene_time(timings, number)))
    scenes = max(1, len(lesson.scenes))
    if unsupported / scenes > 0.30:
        issues.append(_issue("facts", "critical",
                             f"{unsupported} of {scenes} scenes have names or years the article does not have",
                             "write the script again from the article"))
    return issues


# ------------------------------------------------------------------ 3. storyboard
def _footage(run_dir: Path, number: int) -> list[dict]:
    """What is really on screen in a scene: stock clips and archive films."""
    shown: list[dict] = []
    for path in sorted(run_dir.glob(f"clip_scene_{number:02}*.pexels.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        slug = urlparse(str(row.get("source_page") or "")).path.strip("/").rsplit("/", 1)[-1]
        words = [w for w in slug.split("-") if w.isalpha()]
        shown.append({"kind": "pexels", "description": " ".join(words), "creator": row.get("creator") or "",
                      "url": row.get("source_page") or ""})
    for path in sorted((run_dir / "gen").glob(f"*scene_{number:02}*.wikimedia.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        shown.append({"kind": "archive", "description": str(row.get("title") or ""),
                      "creator": row.get("creator") or "", "url": row.get("source_page") or ""})
    return shown


def check_storyboard(lesson, run_dir: Path, timings: list[dict]) -> tuple[list[dict], list[dict]]:
    issues: list[dict] = []
    board: list[dict] = []
    if not timings:
        issues.append(_issue("storyboard", "minor", "no scene timings were written", "re-render the video"))
    calls = _end_calls()
    title_stems = _content_stems(lesson.title)
    try:
        from .stock_video import _planned_shots
    except Exception:
        _planned_shots = None
    unrelated = 0
    for number, scene in enumerate(lesson.scenes, start=1):
        line = _without_end_call(scene.line, calls)
        row = next((t for t in timings if int(t.get("scene") or 0) == number), {})
        shown = _footage(run_dir, number)
        planned = " ".join(s.get("q", "") for s in (_planned_shots(scene, run_dir) if _planned_shots else []))
        wanted = _content_stems(line) | title_stems | _content_stems(planned) | _content_stems(scene.label)
        judged = []
        for item in shown:
            words = _content_stems(item["description"])
            if not words:
                item["related"] = None  # only an id: cannot be judged
            else:
                item["related"] = bool(words & wanted)
            judged.append(item)
        bad = [item for item in judged if item["related"] is False]
        if bad and not any(item["related"] for item in judged):
            unrelated += 1
            issues.append(_issue("footage", "minor",
                                 f"footage \"{bad[0]['description'][:80]}\" shares no word with \"{line[:100]}\"",
                                 "show a picture made from this line", number, row.get("start")))
        board.append({"scene": number, "start": row.get("start"), "end": row.get("end"), "label": scene.label,
                      "narration": line, "footage": judged or [{"kind": "picture", "description": "own picture",
                                                                "related": True}]})
    if unrelated > len(lesson.scenes) / 2:
        issues.append(_issue("footage", "critical",
                             f"{unrelated} of {len(lesson.scenes)} scenes show footage unrelated to their narration",
                             "re-edit those scenes with pictures made from their lines"))
    return issues, board


# ------------------------------------------------------------------ 4. render
def check_render(video_path: Path, content_type: str, quality_report: dict, timings: list[dict]) -> list[dict]:
    issues = [_issue("render", "critical", problem, "render the video again")
              for problem in quality_report.get("issues") or []]
    width, height = int(quality_report.get("width") or 0), int(quality_report.get("height") or 0)
    if width and height and min(width, height) < 1080:
        issues.append(_issue("render", "major", f"{width}x{height} is under 1080p", "render at 1080p"))
    if quality_report.get("video_codec") and quality_report["video_codec"] != "h264":
        issues.append(_issue("render", "major", f"video codec is {quality_report['video_codec']}", "encode as H.264"))
    if quality_report.get("audio_codec") and quality_report["audio_codec"] != "aac":
        issues.append(_issue("render", "major", f"audio codec is {quality_report['audio_codec']}", "encode as AAC"))
    peak = quality_report.get("max_volume_db")
    if peak is not None and peak < -50:
        issues.append(_issue("render", "critical", f"the audio is silent (peak {peak} dB)", "render the voice again"))
    duration = float(quality_report.get("duration") or 0)
    if timings and duration:
        narration = float(timings[-1].get("end") or 0)
        if duration + 1.0 < narration:
            issues.append(_issue("render", "critical", f"video is {duration:.1f}s but the narration needs {narration:.1f}s",
                                 "render again; the end is cut off", None, duration))
    return issues


# ------------------------------------------------------------------ 5. subtitles
def _srt_text(path: Path) -> str:
    lines = []
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.isdigit() or "-->" in line:
            continue
        lines.append(line)
    return " ".join(lines)


def check_subtitles(subtitle_path: Path | None, lesson) -> list[dict]:
    if not subtitle_path or not Path(subtitle_path).exists():
        return [_issue("subtitles", "minor", "no subtitle file", "write the subtitles again")]
    said = _norm(lesson.narration).split()
    shown = _norm(_srt_text(Path(subtitle_path))).split()
    if not said:
        return []
    ratio = difflib.SequenceMatcher(None, said, shown, autojunk=False).ratio()
    if ratio < 0.85:
        return [_issue("subtitles", "major", f"subtitles match the narration only {ratio:.0%}",
                       "write the subtitles from the final narration")]
    return []


# ------------------------------------------------------------------ 6. metadata
def check_metadata(metadata: dict, run_dir: Path, lesson, channel, timings: list[dict], content_type: str) -> list[dict]:
    issues: list[dict] = []
    title = str(metadata.get("title") or "")
    description = str(metadata.get("description") or "")
    tags = {t.lower() for t in re.findall(r"#\w+", f"{title}\n{description}")}
    if len(tags) > 15:
        issues.append(_issue("metadata", "major", f"{len(tags)} hashtags (YouTube ignores them all over 15)",
                             "keep at most 15 hashtags"))
    size = len(description.encode("utf-8"))
    if size > 5000:
        issues.append(_issue("metadata", "minor", f"description is {size} bytes; YouTube's limit is 5000",
                             "it is trimmed at upload; shorten the story part"))
    for pattern in _FILLER:
        found = re.search(pattern, description, re.I)
        if found:
            issues.append(_issue("metadata", "minor", f"filler in the description: \"{found.group(0)}\"",
                                 "remove it"))
            break
    counts: dict[str, int] = {}
    for sentence in sentences(description):
        key = _norm(sentence)
        if len(key.split()) >= 6:
            counts[key] = counts.get(key, 0) + 1
    repeated = [k for k, n in counts.items() if n > 1]
    if repeated:
        issues.append(_issue("metadata", "minor", f"repeated in the description: \"{repeated[0][:100]}\"",
                             "say it once"))
    # Chapters: 0:00 first, 10 s apart, at real scene starts.
    marks = []
    for line in description.splitlines():
        found = re.match(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{2})\s+\S", line)
        if found:
            hours, minutes, seconds = int(found.group(1) or 0), int(found.group(2)), int(found.group(3))
            marks.append(hours * 3600 + minutes * 60 + seconds)
    if marks:
        starts = [float(t.get("start") or 0) for t in timings]
        problems = []
        if marks[0] != 0:
            problems.append("the first chapter is not 0:00")
        if any(b - a < 10 for a, b in zip(marks, marks[1:])):
            problems.append("chapters less than 10 s apart")
        if len(marks) < 3:
            problems.append("fewer than 3 chapters")
        if not starts:
            problems.append("chapters without scene timings")
        elif any(min(abs(m - s) for s in starts) > 1.5 for m in marks):
            problems.append("chapters that are not at a scene start")
        if problems:
            issues.append(_issue("metadata", "major", "; ".join(problems), "build chapters from the scene timings"))
    # Every stock clip credited.
    missing = []
    for number in range(1, len(lesson.scenes) + 1):
        for item in _footage(run_dir, number):
            creator = str(item.get("creator") or "").strip()
            if creator and creator not in description and creator not in missing:
                missing.append(creator)
    if missing:
        issues.append(_issue("metadata", "minor", f"not credited: {', '.join(missing[:5])}",
                             "credit every stock clip"))
    try:
        from .verified_facts import is_verified_channel, source_url

        if channel is not None and is_verified_channel(channel):
            url = source_url(channel, lesson.topic_key)
            if url and url not in description:
                issues.append(_issue("metadata", "major", "the fact video's source link is missing",
                                     f"add Source: {url}"))
    except Exception:
        pass
    return issues


# ------------------------------------------------------------------ verdict, report, gate
def verdict(issues: list[dict]) -> str:
    counts = {s: sum(1 for i in issues if i["severity"] == s) for s in SEVERITIES}
    if counts["critical"] or counts["major"] >= 4:
        return "blocked"
    if counts["review"]:
        return "held"
    return "pass"


def summary(report: dict) -> str:
    """One line: 'QA blocked: 1 critical, 2 major. render: the audio is silent...'"""
    counts = report.get("counts") or {}
    parts = [f"{counts[s]} {s}" for s in SEVERITIES if counts.get(s)]
    worst = next((i for s in SEVERITIES for i in report.get("issues") or [] if i["severity"] == s), None)
    head = f"QA {report.get('verdict')}: {', '.join(parts) or 'no issues'}"
    return f"{head}. {worst['check']}: {worst['evidence']}" if worst else head


def run_gate(lesson, channel, content_type: str, run_dir: Path, video_path: Path, metadata: dict,
             quality_report: dict, subtitle_path: Path | None) -> dict:
    """Every check; a check that crashes becomes a review item, never a pass."""
    run_dir = Path(run_dir)
    timings = load_timings(run_dir)
    issues: list[dict] = []
    board: list[dict] = []
    steps = [
        ("script", lambda: check_script(lesson, channel, timings)),
        ("facts", lambda: check_facts(lesson, channel, timings)),
        ("render", lambda: check_render(video_path, content_type, quality_report, timings)),
        ("subtitles", lambda: check_subtitles(subtitle_path, lesson)),
        ("metadata", lambda: check_metadata(metadata, run_dir, lesson, channel, timings, content_type)),
    ]
    for name, step in steps:
        try:
            issues.extend(step())
        except Exception as exc:
            issues.append(_issue(name, "review", f"the {name} check could not run ({exc})", "look at the video"))
    try:
        found, board = check_storyboard(lesson, run_dir, timings)
        issues.extend(found)
    except Exception as exc:
        issues.append(_issue("storyboard", "review", f"the storyboard check could not run ({exc})", "look at the video"))
    order = {s: n for n, s in enumerate(SEVERITIES)}
    issues.sort(key=lambda i: (order[i["severity"]], i["scene"] or 0))
    return {"version": 1, "verdict": verdict(issues),
            "counts": {s: sum(1 for i in issues if i["severity"] == s) for s in SEVERITIES},
            "issues": issues, "storyboard": board, "title": lesson.title, "topic": lesson.topic_key,
            "content_type": content_type, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def crash_report(exc: Exception, lesson=None) -> dict:
    """The gate itself failed: a review item (the video still goes up, with a warning)."""
    issue = _issue("gate", "review", f"the QA gate crashed ({type(exc).__name__}: {exc})", "look at the video")
    return {"version": 1, "verdict": "held", "counts": {"critical": 0, "review": 1, "major": 0, "minor": 0},
            "issues": [issue], "storyboard": [], "title": getattr(lesson, "title", ""),
            "topic": getattr(lesson, "topic_key", ""), "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def write_files(run_dir: Path, metadata: dict, report: dict) -> None:
    run_dir = Path(run_dir)
    (run_dir / METADATA_FILE).write_text(json.dumps(metadata, ensure_ascii=False, indent=1, default=str),
                                         encoding="utf-8")
    (run_dir / REPORT_FILE).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")


def _table(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS qa_reports (
        video_id INTEGER PRIMARY KEY, job_id TEXT, channel TEXT, verdict TEXT,
        critical INTEGER, review INTEGER, major INTEGER, minor INTEGER,
        report TEXT, created_at TEXT)""")


def save_report(video_id: int, job_id: str, channel_id: str, report: dict) -> None:
    from .db import connect

    conn = connect()
    try:
        _table(conn)
        counts = report.get("counts") or {}
        conn.execute("INSERT OR REPLACE INTO qa_reports VALUES (?,?,?,?,?,?,?,?,?,?)", (
            int(video_id), job_id, channel_id, report.get("verdict"),
            *[int(counts.get(s) or 0) for s in SEVERITIES],
            json.dumps(report, ensure_ascii=False), report.get("checked_at")))
        conn.commit()
    finally:
        conn.close()


def stored_report(video_id: int, run_dir: Path | None = None) -> dict | None:
    """The video's QA report (run folder first, then the database); None for videos made before the gate."""
    if run_dir is not None:
        try:
            return json.loads((Path(run_dir) / REPORT_FILE).read_text(encoding="utf-8"))
        except Exception:
            pass
    try:
        from .db import connect

        conn = connect()
        try:
            _table(conn)
            row = conn.execute("SELECT report FROM qa_reports WHERE video_id = ?", (int(video_id),)).fetchone()
        finally:
            conn.close()
        return json.loads(row[0]) if row else None
    except Exception:
        return None


def blocked_reason(video_id: int, run_dir: Path | None = None) -> str:
    """Why this video may not be published anywhere ("" when it may)."""
    report = stored_report(video_id, run_dir)
    return summary(report) if report and report.get("verdict") == "blocked" else ""


def saved_metadata(run_dir: Path) -> dict | None:
    """The checked metadata, uploaded exactly as it was checked."""
    try:
        data = json.loads((Path(run_dir) / METADATA_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("title") else None
    except Exception:
        return None


# ------------------------------------------------------------------ re-edit (growth prompt 2)
REEDIT_FILE = "reedit_state.json"
MAX_REEDITS = 2


def _reedit_state(run_dir: Path) -> dict:
    try:
        state = json.loads((Path(run_dir) / REEDIT_FILE).read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def no_stock_scenes(run_dir: Path) -> set[int]:
    """Scenes a re-edit took off stock footage; a resumed render honours it too."""
    return {int(n) for n in _reedit_state(run_dir).get("no_stock") or []}


def reeditable(report: dict) -> bool:
    """Blocked ONLY by footage: every critical is a footage one and under 4 majors.

    Facts, script, render and metadata problems are never re-edited."""
    issues = report.get("issues") or []
    critical = [i for i in issues if i["severity"] == "critical"]
    majors = sum(1 for i in issues if i["severity"] == "major")
    return (report.get("verdict") == "blocked" and bool(critical)
            and all(i["check"] == "footage" for i in critical) and majors < 4)


def prepare_reedit(run_dir: Path, report: dict) -> list[int]:
    """Mark the flagged scenes for pictures made from their own lines and delete
    their rendered scene, clips and records, so the next render remakes only
    them. [] when the video may not (or may no longer) be re-edited."""
    run_dir = Path(run_dir)
    if not reeditable(report):
        return []
    state = _reedit_state(run_dir)
    attempts = int(state.get("attempts") or 0)
    if attempts >= MAX_REEDITS:
        return []
    flagged = sorted({int(i["scene"]) for i in report.get("issues") or []
                      if i["check"] == "footage" and i.get("scene")})
    if not flagged:
        return []
    state["attempts"] = attempts + 1
    state["no_stock"] = sorted(no_stock_scenes(run_dir) | set(flagged))
    state.setdefault("history", []).append({"attempt": attempts + 1, "scenes": flagged,
                                            "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    (run_dir / REEDIT_FILE).write_text(json.dumps(state, indent=1), encoding="utf-8")
    for number in flagged:
        # The rendered scene, its clips and their records, and anything else
        # made for that scene (captions, cut-out layers): a remade scene must
        # get every overlay again, so nothing "already done" may stay behind.
        for path in [*run_dir.glob(f"scene_{number:02}.*"), *run_dir.glob(f"scene_{number:02}_*"),
                     *run_dir.glob(f"clip_scene_{number:02}.*"), *run_dir.glob(f"clip_scene_{number:02}_*"),
                     *(run_dir / "gen").glob(f"*scene_{number:02}.*wikimedia.json"),
                     *(run_dir / "gen").glob(f"*scene_{number:02}_*wikimedia.json")]:
            if path.is_file():
                path.unlink(missing_ok=True)
    return flagged


def warning_text(report: dict | None) -> str:
    """Telegram lines for a video that went up with review items."""
    if not report or report.get("verdict") != "held":
        return ""
    items = [i for i in report.get("issues") or [] if i["severity"] == "review"][:3]
    total = sum(1 for i in report.get("issues") or [] if i["severity"] == "review")
    lines = [f"⚠️ QA: {total} item(s) to check (the video still went up):"]
    lines += [f"• {('scene ' + str(i['scene']) + ': ') if i['scene'] else ''}{i['evidence'][:160]}" for i in items]
    return "\n".join(lines)


# ---- copied from the Chronovanta bot (2026-12-02)
TEMPLATE_PHRASES = (
    "this moment adds useful context",
    "explains why the detail matters",
    "connects it clearly to the next part of the story",
    "this detail matters because it changes how the evidence",
    "the atmosphere grows more unsettling as small details gain meaning",
    "this moment reveals more about the characters, their feelings",
    "the lesson becomes practical when we connect it to one clear action",
    "this part matters because it shows how the situation developed",
    "look closely at the details, think about what they teach us",
    "this next moment builds on",
    "we look at what changes, why it matters, and how it connects with the main idea",
    "keep the central subject",
    "as the explanation continues step by step",
    "this scene also reinforces the central idea",
    "with a fresh, easy-to-follow detail for the viewer",
    "let us begin our complete look at",
    "that completes our journey through",
)
