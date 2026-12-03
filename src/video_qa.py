"""Video Quality Assurance Engine: every video is checked before it may publish.

Run on the finished render (pipeline.run_pipeline calls `run_qa`). Each check
returns issues with a severity, the scene and its time in the video, what is
wrong and what to do about it:

    critical  publishing is blocked (status quality_failed)
    review    a person must look (status awaiting_approval); approve/reject on
              the dashboard's Video QA tab or with `python -m src.cli qa-review`
    major     reported; blocks only together with others (see _verdict)
    minor     reported only

Checks:
  script      template filler sentences, repeated sentences, off-topic scenes,
              broken ending
  facts       history videos need a traceable source; every dated / named claim
              is checked against that source; future dates and impossible
              dates in history are flagged
  storyboard  scene timings + narration + the footage actually used; footage
              whose description shares nothing with its narration is flagged
  render      video + audio streams, silent audio, resolution, aspect ratio,
              codecs, duration against the narration
  subtitles   the subtitle text against the approved narration
  metadata    title/description repeats, hashtags, chapters against the real
              scene times, footage credits, source link

The report is saved as qa_report.json in the run folder and in the
video_qa table, and only a video whose verdict is "pass" is ready to publish.
"""
from __future__ import annotations

import difflib
import json
import re
import sqlite3
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import settings

SEVERITIES = ("critical", "review", "major", "minor")

# Sentences the script writer used to pad short scenes. Any of them in a
# narration, subtitle, title or description is filler, never content.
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

_STOP = set("""a an the and or but if then than so of to in on at by for with from into onto over under
about after before during while as is are was were be been being has have had do does did not no nor
this that these those it its it's he she they them his her their we our you your i me my who whom whose
which what when where why how all any each every some such more most other another one two three can could
would should will just only also very much many even still yet ever never there here up down out off again
once same own too few both between through against because until upon among within without across along
behind beyond around near now then today today's video story part scene shorts short long channel""".split())

_MONTHS = ("january february march april may june july august september october november december").split()
_DAYS_IN = dict(zip(_MONTHS, (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)))
_POSITIONAL = re.compile(r"^(part|scene|chapter|section)\s*\d+$", re.I)


@dataclass
class Issue:
    check: str
    severity: str
    message: str
    fix: str
    scene: int | None = None
    at: float | None = None       # seconds into the video
    evidence: str = ""


@dataclass
class Report:
    channel: str
    topic: str
    title: str
    content_type: str
    run_dir: str
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    verdict: str = "pass"           # pass | review | blocked
    issues: list[Issue] = field(default_factory=list)
    storyboard: list[dict] = field(default_factory=list)
    checks_run: list[str] = field(default_factory=list)

    def add(self, issue: Issue) -> None:
        self.issues.append(issue)

    def counts(self) -> dict[str, int]:
        return {s: sum(1 for i in self.issues if i.severity == s) for s in SEVERITIES}

    def to_dict(self) -> dict:
        data = asdict(self)
        data["counts"] = self.counts()
        return data


# ------------------------------------------------------------------ helpers

def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", str(text or "").lower())


def _stem(word: str) -> str:
    for suffix in ("ies", "es", "s", "ing", "ed"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)] + ("y" if suffix == "ies" else "")
    return word


def _keywords(text: str) -> set[str]:
    return {_stem(w) for w in _words(text) if len(w) > 2 and w not in _STOP and not w.isdigit()}


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", str(text or "")) if s.strip()]


def _norm(sentence: str) -> str:
    return " ".join(_words(sentence))


def _clock(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def _is_history(channel) -> bool:
    genre = str(getattr(channel, "genre", "") or "").lower()
    return bool(getattr(channel, "verified_facts", False)) or any(
        word in genre for word in ("history", "historical", "documentary", "true crime", "biography"))


def _is_speculative(channel) -> bool:
    genre = str(getattr(channel, "genre", "") or "").lower()
    return "future" in genre or "sci-fi" in genre or "fiction" in genre


def scene_starts(run_dir: Path, scene_count: int) -> list[float | None]:
    """Start time of each scene from scene_timings.json written at render time."""
    try:
        starts = json.loads((Path(run_dir) / "scene_timings.json").read_text(encoding="utf-8"))["starts"]
        if len(starts) >= scene_count:
            return [float(s) for s in starts[:scene_count]]
    except Exception:
        pass
    return [None] * scene_count


# ------------------------------------------------------------------ script checks

def check_script(report: Report, lesson, channel, starts: list) -> None:
    report.checks_run.append("script")
    lines = [str(s.line or "") for s in lesson.scenes]

    # 1. template filler
    for index, line in enumerate(lines):
        low = line.lower()
        hits = [p for p in TEMPLATE_PHRASES if p in low]
        if hits:
            report.add(Issue("script", "critical", "Template filler sentence in the narration.",
                             "Rewrite the scene with real content about the subject; never pad a scene.",
                             index + 1, starts[index], hits[0]))

    # 2. repeated sentences across scenes
    seen: dict[str, list[int]] = {}
    for index, line in enumerate(lines):
        for sentence in _sentences(line):
            key = _norm(sentence)
            if len(key.split()) >= 6:
                seen.setdefault(key, []).append(index)
    for key, where in seen.items():
        scenes = sorted(set(where))
        if len(where) >= 2 and len(scenes) >= 2:
            severity = "critical" if len(where) >= 3 else "major"
            report.add(Issue("script", severity, f"The same sentence is narrated {len(where)} times.",
                             "Keep it once; replace the repeats with new information.",
                             scenes[1] + 1, starts[scenes[1]], key[:120]))

    # 3. near-identical scenes (one scene rewording another)
    for a in range(len(lines)):
        for b in range(a + 1, len(lines)):
            if len(lines[a].split()) >= 12 and difflib.SequenceMatcher(
                    None, _norm(lines[a]), _norm(lines[b])).ratio() > 0.8:
                report.add(Issue("script", "major", f"Scene {b + 1} nearly repeats scene {a + 1}.",
                                 "Cut it or give it its own point.", b + 1, starts[b], lines[b][:120]))

    # 4. off-topic scenes: nothing in common with the title, the topic or the neighbours
    anchor = _keywords(f"{lesson.title} {lesson.topic_key.replace('_', ' ')}")
    for index, line in enumerate(lines):
        own = _keywords(f"{line} {lesson.scenes[index].label}")
        near = set()
        for other in (index - 1, index + 1):
            if 0 <= other < len(lines):
                near |= _keywords(lines[other])
        if len(own) >= 5 and not (own & anchor) and len(own & near) == 0:
            # Minor: stories move between subjects, so this is a hint for the
            # reviewer, not a block (it fired on most genuine scripts).
            report.add(Issue("script", "minor", "Scene shares no subject with the title or the scenes around it.",
                             "Check it belongs to this story; rewrite or remove it.",
                             index + 1, starts[index], line[:120]))

    # 5. the ending
    if lines:
        last = lines[-1].lower()
        label = str(lesson.scenes[-1].label or "")
        if _POSITIONAL.match(label.strip()) and any(p in last for p in TEMPLATE_PHRASES):
            report.add(Issue("ending", "major", "The video ends on a filler scene, not a conclusion.",
                             "End with the answer / outcome of the story.", len(lines), starts[-1], lines[-1][:120]))
        if re.search(r"\b(to be continued|in the next part|continues in part)\b", last):
            report.add(Issue("ending", "major", "The ending promises a continuation that does not exist.",
                             "Close the story in this video.", len(lines), starts[-1], lines[-1][:120]))
        if len(lines) >= 6 and not (_keywords(lines[-1]) & (anchor | _keywords(lines[0]))):
            report.add(Issue("ending", "minor", "The last scene does not come back to the subject.",
                             "Make the ending answer the question the video opened with.",
                             len(lines), starts[-1], lines[-1][:120]))


# ------------------------------------------------------------------ fact checks

def _source_article(channel, lesson):
    """(title, text, url) of the source the script was written from, or None."""
    from .verified_facts import fetch_article, source_url

    url = source_url(channel, lesson.topic_key) if channel is not None else ""
    if not url:
        return None
    from urllib.parse import unquote

    title = unquote(url.rsplit("/", 1)[-1]).replace("_", " ")
    try:
        try:
            return fetch_article(title, long_form=True)
        except RuntimeError as exc:
            # A Short's source only has to be long enough for a Short.
            if "too short" not in str(exc):
                raise
            return fetch_article(title, long_form=False)
    except Exception as exc:
        print(f"[qa] source article unavailable: {exc}")
        return "unavailable"


def check_facts(report: Report, lesson, channel, starts: list) -> None:
    lines = [str(s.line or "") for s in lesson.scenes]
    year_now = datetime.now().year
    history = _is_history(channel)
    report.checks_run.append("facts")

    for index, line in enumerate(lines):
        low = line.lower()
        # impossible dates: "31 February", "February 30th"
        for month, day in re.findall(r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2})(?:st|nd|rd|th)?\b", low) + [
                (m, d) for d, m in re.findall(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(" + "|".join(_MONTHS) + r")\b", low)]:
            if int(day) > _DAYS_IN[month] or int(day) == 0:
                report.add(Issue("facts", "critical", f"Impossible date: {month.title()} {day}.",
                                 "Correct the date from the source.", index + 1, starts[index], line[:120]))
        if history and not _is_speculative(channel):
            for year in re.findall(r"\b(1[0-9]{3}|20[0-9]{2})\b", line):
                if int(year) > year_now:
                    report.add(Issue("facts", "critical", f"A history video states a future year ({year}).",
                                     "Check the date against the source.", index + 1, starts[index], line[:120]))

    if not history:
        return
    article = _source_article(channel, lesson)
    claims = [i for i, line in enumerate(lines)
              if re.search(r"\b(1[0-9]{3}|20[0-9]{2})\b", line) or re.search(r"\b[A-Z][a-z]+ [A-Z][a-z]+\b", line)]
    if article is None:
        report.add(Issue("facts", "critical",
                         f"Historical video with no traceable source; {len(claims)} scene(s) state dates or "
                         "names that nothing backs.",
                         "Write the script from a researched source (verified facts mode); events, people and "
                         "dates must come from it.", None, None,
                         "; ".join(lines[i][:80] for i in claims[:3])))
        return
    if article == "unavailable":
        report.add(Issue("facts", "review", "The source could not be fetched to check the claims.",
                         "A person checks the claims against the source before publishing."))
        return
    from .verified_facts import unsupported_reason

    unsupported = []
    for index, line in enumerate(lines):
        for sentence in _sentences(line):
            reason = unsupported_reason(sentence, article)
            if reason:
                unsupported.append((index, sentence, reason))
    if unsupported:
        share = len({i for i, _s, _r in unsupported}) / max(1, len(lines))
        severity = "critical" if share > 0.3 else "review"
        for index, sentence, reason in unsupported[:25]:
            report.add(Issue("facts", severity, f"Claim not supported by the source ({reason}).",
                             "Remove the claim or confirm it from the source "
                             f"({getattr(article, 'url', '')}).", index + 1, starts[index], sentence[:160]))


# ------------------------------------------------------------------ storyboard

def _visual_for(run_dir: Path, index: int, scene) -> dict:
    """What the viewer actually sees in a scene: the stock clip or the picture."""
    from .animation import qa_visual

    animated = qa_visual(run_dir, index)  # a 3D space shot (animation.py)
    if animated:
        return animated
    clip_meta = run_dir / f"clip_scene_{index:02}.pexels.json"
    if clip_meta.exists():
        try:
            meta = json.loads(clip_meta.read_text(encoding="utf-8"))
            page = str(meta.get("source_page") or "")
            slug = page.rstrip("/").rsplit("/", 1)[-1]
            words = " ".join(w for w in slug.split("-") if not w.isdigit())
            return {"kind": "stock video", "source": page, "description": words, "query": meta.get("query", "")}
        except Exception:
            pass
    for meta in sorted((run_dir / "gen").glob(f"*scene_{index:02}*.wikimedia.json")) if (run_dir / "gen").exists() else []:
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
            return {"kind": "archive picture", "source": data.get("url", ""),
                    "description": str(data.get("title", "")), "query": ""}
        except Exception:
            pass
    return {"kind": "generated picture", "source": "", "description": str(getattr(scene, "image_prompt", "") or ""),
            "query": ""}


def check_storyboard(report: Report, lesson, run_dir: Path, starts: list) -> None:
    report.checks_run.append("storyboard")
    run_dir = Path(run_dir)
    unrelated = 0
    for index, scene in enumerate(lesson.scenes, start=1):
        visual = _visual_for(run_dir, index, scene)
        narration = _keywords(f"{scene.line} {scene.label}")
        seen = _keywords(f"{visual['description']} {visual['query']}")
        overlap = sorted(narration & seen)
        score = round(len(overlap) / max(1, min(len(narration), len(seen))), 2) if seen else None
        start = starts[index - 1]
        report.storyboard.append({
            "scene": index, "start": start, "label": scene.label, "narration": scene.line,
            "visual": visual["kind"], "visual_description": visual["description"], "visual_source": visual["source"],
            "shared_words": overlap, "relevance": score,
        })
        # Generated pictures are drawn from the scene's own prompt; stock and archive
        # footage is what can drift. Only footage with a description is judged.
        if visual["kind"] != "generated picture" and seen and not overlap:
            unrelated += 1
            report.add(Issue("storyboard", "major", "Footage looks unrelated to the narration.",
                             "Pick footage that shows what this scene says.", index, start,
                             f"says: {scene.line[:70]} | shows: {visual['description'][:60]}"))
    judged = sum(1 for row in report.storyboard if row["visual"] != "generated picture" and row["visual_description"])
    if judged >= 3 and unrelated / judged > 0.5:
        report.add(Issue("storyboard", "critical",
                         f"{unrelated} of {judged} footage scenes do not match their narration.",
                         "Re-pick the footage scene by scene before publishing."))


# ------------------------------------------------------------------ render

def _probe(path: Path) -> dict:
    from .visuals import ffprobe_bin

    out = subprocess.run([ffprobe_bin(), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                         capture_output=True, text=True, timeout=60)
    return json.loads(out.stdout or "{}")


def _loudness(path: Path) -> float | None:
    """Peak level of the audio in dB (None when it cannot be measured)."""
    from .visuals import ffmpeg_bin

    out = subprocess.run([ffmpeg_bin(), "-hide_banner", "-nostats", "-i", str(path), "-vn",
                          "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True, timeout=300)
    match = re.search(r"max_volume:\s*(-?[\d.]+) dB", out.stderr or "")
    return float(match.group(1)) if match else None


def check_render(report: Report, video_path: Path, content_type: str, narration_seconds: float | None) -> float:
    report.checks_run.append("render")
    data = _probe(video_path)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = float((data.get("format") or {}).get("duration") or 0)
    if not video:
        report.add(Issue("render", "critical", "The file has no video stream.", "Render again."))
    if not audio:
        report.add(Issue("render", "critical", "The file has no audio stream.", "Render again with the narration."))
    else:
        peak = _loudness(video_path)
        if peak is not None and peak < -40:
            report.add(Issue("render", "critical", f"The audio is silent (peak {peak} dB).",
                             "Check the narration and the audio mix.", evidence=f"max_volume {peak} dB"))
        if audio.get("codec_name") not in ("aac", "mp3", "opus"):
            report.add(Issue("render", "minor", f"Unusual audio codec {audio.get('codec_name')}.", "Encode as AAC."))
    if video:
        w, h = int(video.get("width") or 0), int(video.get("height") or 0)
        short_side = min(w, h)
        if content_type == "long" and not w > h:
            report.add(Issue("render", "critical", f"Long video is not landscape ({w}x{h}).", "Render 1920x1080."))
        if content_type == "short" and not h > w:
            report.add(Issue("render", "critical", f"Short is not vertical ({w}x{h}).", "Render 1080x1920."))
        ratio = max(w, h) / max(1, short_side)
        if not 1.70 <= ratio <= 1.82:
            report.add(Issue("render", "major", f"Aspect ratio {ratio:.2f} is not 16:9 / 9:16 ({w}x{h}).",
                             "Render at 16:9 (long) or 9:16 (Short)."))
        if short_side < 720:
            report.add(Issue("render", "critical", f"Resolution {w}x{h} is too low.", "Render at 1080p."))
        elif short_side < 1080:
            report.add(Issue("render", "major", f"Resolution {w}x{h} is below 1080p.", "Render at 1080p."))
        if video.get("codec_name") != "h264":
            report.add(Issue("render", "minor", f"Video codec {video.get('codec_name')}, not H.264.", "Encode H.264."))
        if video.get("pix_fmt") not in (None, "yuv420p"):
            report.add(Issue("render", "minor", f"Pixel format {video.get('pix_fmt')}.", "Use yuv420p."))
    if content_type == "short" and duration > 180:
        report.add(Issue("render", "critical", f"Short is {duration:.0f}s; YouTube Shorts are at most 3 minutes.",
                         "Cut it or publish as a long video."))
    if narration_seconds and duration and duration < narration_seconds * 0.95:
        report.add(Issue("render", "critical",
                         f"Video ({duration:.0f}s) is shorter than its narration ({narration_seconds:.0f}s); "
                         "speech is cut off.", "Render again."))
    return duration


# ------------------------------------------------------------------ subtitles

def check_subtitles(report: Report, srt_path: Path | None, lesson) -> None:
    report.checks_run.append("subtitles")
    if not srt_path or not Path(srt_path).exists():
        report.add(Issue("subtitles", "minor", "No subtitle file was made.", "Generate subtitles."))
        return
    text = Path(srt_path).read_text(encoding="utf-8", errors="replace")
    spoken = " ".join(l for l in text.splitlines()
                      if l.strip() and not l.strip().isdigit() and "-->" not in l)
    if not spoken.strip():
        report.add(Issue("subtitles", "major", "The subtitle file is empty.", "Generate subtitles again."))
        return
    narration = " ".join(str(s.line or "") for s in lesson.scenes)
    ratio = difflib.SequenceMatcher(None, _words(spoken), _words(narration), autojunk=False).ratio()
    if ratio < 0.85:
        report.add(Issue("subtitles", "major", f"Subtitles match the approved narration only {ratio:.0%}.",
                         "Rebuild subtitles from the final narration.", evidence=f"similarity {ratio:.2f}"))
    low = spoken.lower()
    for phrase in TEMPLATE_PHRASES:
        if phrase in low:
            report.add(Issue("subtitles", "critical", "Template filler sentence in the subtitles.",
                             "Remove the filler from the script and rebuild.", evidence=phrase))
            break


# ------------------------------------------------------------------ chapters + metadata

def chapters_from_timings(lesson, starts: list, duration: float | None = None) -> list[str]:
    """YouTube chapters from the real scene times: first at 0:00, each >= 10 s, ascending.

    Neighbouring scenes are merged so no chapter is shorter than 10 seconds and
    there are at most ~12 chapters."""
    if not starts or any(s is None for s in starts):
        return []
    target = max(10.0, (duration or (starts[-1] + 10)) / 12)
    chapters: list[tuple[float, str]] = []
    for scene, start in zip(lesson.scenes, starts):
        label = str(scene.label or "").strip()
        if _POSITIONAL.match(label) or not label:
            label = " ".join(str(scene.line or "").split()[:6]).rstrip(",.;:") or "Part"
        if not chapters:
            chapters.append((0.0, label))
        elif start - chapters[-1][0] >= target:
            chapters.append((start, label))
    if duration:
        while len(chapters) > 1 and duration - chapters[-1][0] < 10:
            chapters.pop()
    if len(chapters) < 3:
        return []
    return [f"{_clock(t)} {label}" for t, label in chapters]


def _chapter_lines(description: str) -> list[tuple[int, str]]:
    found = []
    for line in description.splitlines():
        match = re.match(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s+(.+)$", line)
        if match:
            a, b, c = match.group(1), match.group(2), match.group(3)
            seconds = int(a) * 3600 + int(b) * 60 + int(c) if c else int(a) * 60 + int(b)
            found.append((seconds, match.group(4)))
    return found


def check_metadata(report: Report, metadata: dict, lesson, channel, run_dir: Path, starts: list,
                   duration: float | None, content_type: str) -> None:
    report.checks_run.append("metadata")
    title = str(metadata.get("title") or "")
    description = str(metadata.get("description") or "")
    low = f"{title}\n{description}".lower()
    for phrase in TEMPLATE_PHRASES:
        if phrase in low:
            report.add(Issue("metadata", "critical", "Template filler sentence in the title or description.",
                             "Write the description from the real script.", evidence=phrase))
            break
    if not 1 <= len(title) <= 100:
        report.add(Issue("metadata", "critical", f"Title length {len(title)} (YouTube allows 1-100).", "Fix the title."))
    counts: dict[str, int] = {}
    for sentence in _sentences(description):
        key = _norm(sentence)
        if len(key.split()) >= 6:
            counts[key] = counts.get(key, 0) + 1
    for key, n in counts.items():
        if n >= 2:
            report.add(Issue("metadata", "major", f"A description sentence appears {n} times.", "Keep it once.",
                             evidence=key[:120]))
    hashtags = re.findall(r"(?<!\w)#\w+", description + " " + title)
    if len(hashtags) > 15:
        report.add(Issue("metadata", "major", f"{len(hashtags)} hashtags; YouTube ignores them all above 15.",
                         "Keep 3-8 relevant hashtags."))
    if len({h.lower() for h in hashtags}) < len(hashtags):
        report.add(Issue("metadata", "minor", "Repeated hashtags.", "Remove duplicates."))
    chapters = _chapter_lines(description)
    if content_type == "long" and chapters:
        times = [t for t, _ in chapters]
        problems = []
        if times[0] != 0:
            problems.append("first chapter is not 0:00")
        if any(b - a < 10 for a, b in zip(times, times[1:])):
            problems.append("a chapter is shorter than 10 s")
        if times != sorted(times):
            problems.append("chapters are out of order")
        if duration and times[-1] >= duration:
            problems.append("a chapter starts after the video ends")
        if len(times) < 3:
            problems.append("fewer than 3 chapters (YouTube shows none)")
        known = [s for s in starts if s is not None]
        if known:
            off = [t for t in times[1:] if min(abs(t - s) for s in known) > 2.5]
            if off:
                problems.append(f"{len(off)} chapter time(s) do not match any scene start")
        if problems:
            report.add(Issue("metadata", "major", "Chapters are wrong: " + "; ".join(problems) + ".",
                             "Build chapters from the real scene timings.",
                             evidence=" | ".join(f"{_clock(t)} {n[:20]}" for t, n in chapters[:6])))
    run_dir = Path(run_dir)
    stock = list(run_dir.glob("clip_scene_*.pexels.json"))
    if stock and "pexels" not in low:
        report.add(Issue("metadata", "major", f"{len(stock)} Pexels clip(s) used but not credited.",
                         "Add the footage credits to the description."))
    if _is_history(channel) and "source" not in low:
        report.add(Issue("metadata", "major", "History video without a source in the description.",
                         "Add the source link the script was written from."))


# ------------------------------------------------------------------ verdict, storage

def _verdict(report: Report) -> str:
    counts = report.counts()
    # Footage is judged from the stock page's own words, which miss synonyms;
    # per-scene footage flags are reported but only block through the
    # storyboard's own critical rule (more than half the footage unrelated).
    majors = sum(1 for i in report.issues if i.severity == "major" and i.check != "storyboard")
    if counts["critical"] or majors >= 4:
        return "blocked"
    if counts["review"]:
        return "review"
    return "pass"


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.execute("""CREATE TABLE IF NOT EXISTS video_qa (
        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, video_id INTEGER, channel TEXT,
        topic TEXT, title TEXT, content_type TEXT, verdict TEXT, critical INTEGER, review INTEGER,
        major INTEGER, minor INTEGER, report TEXT, created_at TEXT,
        decision TEXT, decided_by TEXT, decided_at TEXT, note TEXT)""")
    return conn


def save(report: Report, job_id: str) -> int:
    data = report.to_dict()
    Path(report.run_dir, "qa_report.json").write_text(json.dumps(data, indent=2, ensure_ascii=False),
                                                       encoding="utf-8")
    counts = report.counts()
    conn = _conn()
    try:
        cur = conn.execute(
            """INSERT INTO video_qa (job_id, channel, topic, title, content_type, verdict, critical, review,
                   major, minor, report, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, report.channel, report.topic, report.title, report.content_type, report.verdict,
             counts["critical"], counts["review"], counts["major"], counts["minor"],
             json.dumps(data, ensure_ascii=False), report.created_at))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def link_video(qa_id: int, video_id: int) -> None:
    conn = _conn()
    try:
        conn.execute("UPDATE video_qa SET video_id = ? WHERE id = ?", (video_id, qa_id))
        conn.commit()
    finally:
        conn.close()


def summary_line(report: Report) -> str:
    c = report.counts()
    top = [i for s in SEVERITIES for i in report.issues if i.severity == s][:3]
    detail = "; ".join(f"[{i.severity}] {i.message}" + (f" (scene {i.scene} @ {_clock(i.at)})" if i.scene else "")
                       for i in top)
    return (f"QA {report.verdict}: {c['critical']} critical, {c['review']} to review, {c['major']} major, "
            f"{c['minor']} minor. {detail}")[:900]


def run_qa(lesson, channel, content_type: str, video_path: Path, run_dir: Path, metadata: dict,
           subtitle_path: Path | None, narration_seconds: float | None = None) -> Report:
    """Run every check; the report is saved by the caller with save()."""
    run_dir = Path(run_dir)
    report = Report(channel=getattr(channel, "id", "kids") if channel else "kids", topic=lesson.topic_key,
                    title=str(metadata.get("title") or lesson.title), content_type=content_type,
                    run_dir=str(run_dir))
    starts = scene_starts(run_dir, len(lesson.scenes))
    for name, check in (
        ("script", lambda: check_script(report, lesson, channel, starts)),
        ("facts", lambda: check_facts(report, lesson, channel, starts)),
        ("storyboard", lambda: check_storyboard(report, lesson, run_dir, starts)),
        ("subtitles", lambda: check_subtitles(report, subtitle_path, lesson)),
    ):
        try:
            check()
        except Exception as exc:
            report.add(Issue(name, "review", f"The {name} check could not run: {exc}",
                             "A person checks this part before publishing."))
    duration = None
    try:
        duration = check_render(report, Path(video_path), content_type, narration_seconds)
    except Exception as exc:
        report.add(Issue("render", "critical", f"The render could not be inspected: {exc}", "Render again."))
    try:
        check_metadata(report, metadata, lesson, channel, run_dir, starts, duration, content_type)
    except Exception as exc:
        report.add(Issue("metadata", "review", f"The metadata check could not run: {exc}",
                         "A person checks the description before publishing."))
    order = {s: i for i, s in enumerate(SEVERITIES)}
    report.issues.sort(key=lambda i: (order.get(i.severity, 9), i.at if i.at is not None else -1))
    report.verdict = _verdict(report)
    print(f"[qa] {summary_line(report)}")
    return report


# ------------------------------------------------------------------ human review

def recent(limit: int = 50, db_path: Path | None = None) -> list[dict]:
    path = Path(db_path or settings.db_path)
    if not path.exists():
        return []
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT q.*, v.status AS video_status, v.video_url FROM video_qa q
               LEFT JOIN videos v ON v.id = q.video_id ORDER BY q.id DESC LIMIT ?""", (limit,)).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["report"] = json.loads(item.get("report") or "{}")
        except ValueError:
            item["report"] = {}
        out.append(item)
    return out


def decide(qa_id: int, decision: str, who: str = "dashboard", note: str = "") -> str:
    """approve: a video waiting for review goes to the upload queue. reject: it never publishes.

    A blocked video (critical issue) cannot be approved: it must be fixed and made again."""
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be approve or reject")
    conn = _conn()
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM video_qa WHERE id = ?", (qa_id,)).fetchone()
        if row is None:
            raise ValueError(f"no QA report #{qa_id}")
        if decision == "approve" and row["verdict"] == "blocked":
            raise ValueError("this video failed a critical check; it cannot be approved, only remade")
        if row["decision"]:
            raise ValueError(f"already decided: {row['decision']}")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn.execute("UPDATE video_qa SET decision = ?, decided_by = ?, decided_at = ?, note = ? WHERE id = ?",
                     (decision, who, now, note[:300], qa_id))
        if row["video_id"]:
            if decision == "approve":
                conn.execute("""UPDATE videos SET status = 'daily_upload_pending', error = ?
                                WHERE id = ? AND status = 'awaiting_approval'""",
                             (f"QA approved by {who}", row["video_id"]))
            else:
                conn.execute("""UPDATE videos SET status = 'quality_failed', error = ?
                                WHERE id = ? AND video_url IS NULL""",
                             (f"QA rejected by {who}: {note[:200]}", row["video_id"]))
        conn.commit()
        return f"QA #{qa_id}: {decision}d"
    finally:
        conn.close()


# ------------------------------------------------------------------ re-edit

REEDIT_LIMIT = 2


def reedit_plan(report: Report) -> list[int] | None:
    """Scene numbers to make again when a blocked video can be fixed by re-editing.

    Only footage problems are fixed this way: those scenes are made again with
    their own picture (drawn from the scene's line) instead of stock footage.
    A video blocked for anything else (facts, script, render) returns None."""
    if report.verdict != "blocked":
        return None
    blocking = [i for i in report.issues if i.severity == "critical"]
    if any(i.check != "storyboard" for i in blocking):
        return None
    majors = [i for i in report.issues if i.severity == "major" and i.check not in ("storyboard",)]
    if len(majors) >= 4:
        return None
    scenes = sorted({i.scene for i in report.issues if i.check == "storyboard" and i.scene})
    return scenes or None
