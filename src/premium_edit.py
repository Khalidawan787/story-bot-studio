"""Premium editing passes, applied by rules (no editor in the loop).

    punch-in     a quick zoom on the important words (numbers, names, strong words)
    emphasis     the important word of each caption group bigger and in another colour
                 (used by video._write_karaoke_ass)
    callouts     a label (a year, a number, a name) slides in when it is said
    chapters     long videos: a chapter card at each YouTube chapter
    progress     long videos: a thin progress bar along the bottom
    pacing       long pauses in each scene's voice are shortened (word times follow)
    beat         the music is shifted so its beats land on the scene cuts

Every pass is switchable (PREMIUM_EDIT=false turns all of them off, or e.g.
PREMIUM_PUNCH=false only one) and anything that fails leaves the video as it was.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from .config import settings
from .visuals import escape_filter_path, ffmpeg_bin, ffprobe_bin, font_path

FEATURES = ("punch", "emphasis", "callouts", "chapters", "progress", "pacing", "beat", "grade")
HOOK_SECONDS = 5.5  # the preview montage / animated hook owns the first seconds


def on(feature: str) -> bool:
    def flag(name: str) -> bool:
        return os.getenv(name, "true").strip().lower() not in ("false", "0", "off", "no")

    return flag("PREMIUM_EDIT") and flag(f"PREMIUM_{feature.upper()}")


# ---------------------------------------------------------------- word picking

_STRONG = {
    "never", "only", "first", "last", "biggest", "largest", "smallest", "secret", "shocking",
    "deadliest", "dangerous", "impossible", "forbidden", "nobody", "everyone", "million",
    "billion", "thousand", "hundred", "killed", "dead", "death", "war", "lost", "hidden",
    "mystery", "truth", "real", "fastest", "oldest", "richest", "strongest", "worst", "best",
    "every", "forever", "suddenly", "finally", "why", "huge", "giant", "tiny", "warning",
}
_NOT_NAMES = {
    "i", "the", "a", "an", "and", "but", "or", "so", "if", "in", "on", "at", "of", "to",
    "this", "that", "these", "those", "it", "its", "he", "she", "they", "we", "you", "his",
    "her", "their", "our", "your", "what", "when", "where", "who", "how", "why", "then",
    "now", "here", "there", "today", "one", "some", "many", "most", "all", "no", "yes",
}
_UNITS = {
    "ad", "bc", "bce", "ce", "years", "year", "million", "billion", "thousand", "hundred",
    "percent", "%", "km", "kilometres", "kilometers", "miles", "metres", "meters", "feet",
    "people", "soldiers", "men", "days", "hours", "minutes", "tons", "tonnes", "dollars",
    "degrees", "times", "species", "kg", "pounds",
}


def _clean(word: str) -> str:
    return re.sub(r"^[^\w$%]+|[^\w$%]+$", "", str(word or ""))


def _is_number(word: str) -> bool:
    return bool(re.search(r"\d", _clean(word)))


def _sentence_starts(words: list) -> set[int]:
    starts, new = set(), True
    for i, item in enumerate(words):
        if new:
            starts.add(i)
        new = str(item[0]).rstrip("\"')").endswith((".", "!", "?", ":"))
    return starts


def word_scores(words: list) -> list[int]:
    """0 = plain, 1 = name, 2 = strong word, 3 = number. `words` = [(word, start, dur), ...]."""
    first = _sentence_starts(words)
    scores = []
    for i, item in enumerate(words):
        clean = _clean(item[0])
        low = clean.lower()
        if not clean:
            scores.append(0)
        elif _is_number(clean):
            scores.append(3)
        elif low in _STRONG:
            scores.append(2)
        elif (clean[:1].isupper() and len(clean) >= 3 and low not in _NOT_NAMES
              and i not in first and not clean.isupper()):
            scores.append(1)
        else:
            scores.append(0)
    return scores


def emphasis_index(group: list) -> int | None:
    """The one word of a caption group to emphasise, or None."""
    if not on("emphasis") or not group:
        return None
    scores = word_scores(group)
    best = max(range(len(group)), key=lambda i: (scores[i], len(_clean(group[i][0]))))
    return best if scores[best] > 0 else None


def global_words(run_dir: Path, scene_marks: list | None) -> list[tuple[str, float, float]]:
    """Every spoken word with its time in the finished video (scene_timings.json + marks)."""
    try:
        starts = json.loads((Path(run_dir) / "scene_timings.json").read_text(encoding="utf-8"))["starts"]
    except Exception:
        return []
    words: list[tuple[str, float, float]] = []
    for start, marks in zip(starts, scene_marks or []):
        for word, at, dur in marks or []:
            if str(word).strip():
                words.append((str(word).strip(), float(start) + float(at), float(dur)))
    return words


def pick_punches(words: list, duration: float, content_type: str) -> list[tuple[float, float]]:
    """(start, end) windows for a punch-in, at least 3 s apart, never in the hook."""
    scores = word_scores(words)
    limit = 40 if content_type == "long" else 12
    picked: list[tuple[float, float]] = []
    for (word, start, dur), score in zip(words, scores):
        if score < 2 and not (score == 1 and content_type == "short"):
            continue
        if start < HOOK_SECONDS or start > duration - 1.5:
            continue
        if picked and start - picked[-1][0] < 3.0:
            continue
        picked.append((round(start, 3), round(min(duration - 0.5, start + max(0.8, dur + 0.45)), 3)))
        if len(picked) >= limit:
            break
    return picked


def pick_callouts(words: list, duration: float, content_type: str) -> list[tuple[float, float, str]]:
    """(start, end, LABEL): a year or number with its unit, or a name of 1-3 words."""
    scores = word_scores(words)
    limit = 15 if content_type == "long" else 5
    gap = 9.0 if content_type == "long" else 6.0
    out: list[tuple[float, float, str]] = []
    seen: set[str] = set()
    i = 0
    while i < len(words):
        word, start, _ = words[i]
        label, used = "", 1
        if scores[i] == 3:
            label = _clean(word)
            nxt = _clean(words[i + 1][0]).lower() if i + 1 < len(words) else ""
            if nxt in _UNITS:
                label, used = f"{label} {_clean(words[i + 1][0])}", 2
        elif scores[i] == 1:
            parts = [_clean(word)]
            while len(parts) < 3 and i + len(parts) < len(words) and scores[i + len(parts)] == 1:
                parts.append(_clean(words[i + len(parts)][0]))
            label, used = " ".join(parts), len(parts)
        key = label.lower()
        if (label and len(label) >= 3 and key not in seen and start >= HOOK_SECONDS
                and start < duration - 3 and (not out or start - out[-1][0] >= gap)):
            out.append((round(start, 3), round(min(duration - 0.5, start + 2.4), 3), label.upper()[:28]))
            seen.add(key)
            if len(out) >= limit:
                break
        i += used
    return out


# ---------------------------------------------------------------- visual pass

def _duration(path: Path) -> float:
    out = subprocess.run([ffprobe_bin(), "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True, timeout=60)
    return float(out.stdout.strip() or 0)


def _size(path: Path) -> tuple[int, int]:
    out = subprocess.run([ffprobe_bin(), "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
                         capture_output=True, text=True, timeout=60)
    w, h = out.stdout.strip().split("x")[:2]
    return int(w), int(h)


def punch_filter(punches: list, width: int, height: int, fps: int, strength: float = 0.10) -> str:
    """zoompan over the finished video: 1.0 normally, eases to 1+strength within 0.08 s on a punch."""
    terms = "+".join(f"between(it,{a},{b})*min(1,(it-{a})/0.08)" for a, b in punches)
    return (f"zoompan=z='1+{strength:.3f}*({terms})':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"s={width}x{height}:fps={fps}")


def _text_file(folder: Path, name: str, text: str) -> str:
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return escape_filter_path(str(path.resolve()))


def callout_filters(callouts: list, folder: Path, width: int, height: int, content_type: str,
                    bg: str = "0xFFC400", fg: str = "black") -> list[str]:
    font = font_path()
    font_arg = f"fontfile='{escape_filter_path(font)}':" if font else ""
    size = 58 if content_type == "short" else 44
    y = int(height * (0.15 if content_type == "short" else 0.08))
    out = []
    for n, (a, b, label) in enumerate(callouts):
        textfile = _text_file(folder, f"callout_{n:02}.txt", label)
        # Slides in from the left in 0.25 s, fades out over the last 0.25 s.
        x = f"if(lt(t-{a},0.25),-tw+(60+tw)*(t-{a})/0.25,60)"
        alpha = f"if(lt(t,{b}-0.25),1,max(0,({b}-t)/0.25))"
        out.append(
            f"drawtext={font_arg}textfile='{textfile}':fontsize={size}:fontcolor={fg}:"
            f"box=1:boxcolor={bg}@0.95:boxborderw=22:x='{x}':y={y}:alpha='{alpha}':"
            f"enable='between(t,{a},{b})'"
        )
    return out


def chapter_cards(lesson, run_dir: Path, duration: float) -> list[tuple[float, str]]:
    """The same chapters the description lists (video_qa.chapters_from_timings), minus 0:00."""
    try:
        from .video_qa import chapters_from_timings

        data = json.loads((Path(run_dir) / "scene_timings.json").read_text(encoding="utf-8"))
        lines = chapters_from_timings(lesson, data["starts"][: len(lesson.scenes)], duration)
    except Exception:
        return []
    cards = []
    for line in lines:
        match = re.match(r"^(\d+):(\d{2})(?::(\d{2}))?\s+(.+)$", line)
        if not match:
            continue
        a, b, c = match.group(1), match.group(2), match.group(3)
        at = int(a) * 3600 + int(b) * 60 + int(c) if c else int(a) * 60 + int(b)
        if at >= HOOK_SECONDS and at < duration - 6:
            cards.append((float(at), match.group(4).strip()))
    return cards


def chapter_filters(cards: list, folder: Path, width: int, height: int) -> list[str]:
    import textwrap

    font = font_path()
    font_arg = f"fontfile='{escape_filter_path(font)}':" if font else ""
    out = []
    for n, (at, title) in enumerate(cards, start=2):
        a, b = at + 0.2, at + 3.0
        alpha = f"if(lt(t,{a}+0.3),(t-{a})/0.3,if(gt(t,{b}-0.4),({b}-t)/0.4,1))"
        small = _text_file(folder, f"chapter_{n:02}_n.txt", f"CHAPTER {n}")
        big = _text_file(folder, f"chapter_{n:02}_t.txt", "\n".join(textwrap.wrap(title.upper(), 30)[:2]))
        y = int(height * 0.36)
        out.append(
            f"drawtext={font_arg}textfile='{small}':fontsize=34:fontcolor=0xFFC400:borderw=3:bordercolor=black:x=(w-tw)/2:y={y}:"
            f"alpha='{alpha}':enable='between(t,{a},{b})'"
        )
        out.append(
            f"drawtext={font_arg}textfile='{big}':fontsize=60:fontcolor=white:line_spacing=10:"
            f"box=1:boxcolor=black@0.55:boxborderw=26:x=(w-tw)/2:y={y + 60}:"
            f"alpha='{alpha}':enable='between(t,{a},{b})'"
        )
    return out


def apply(video_path: Path, run_dir: Path, lesson, scene_marks: list | None, content_type: str,
          channel=None) -> Path:
    """One extra encode of the finished picture with punch-ins, callouts and, on
    long videos, chapter cards and a progress bar. Audio is copied as it is."""
    if os.getenv("PREMIUM_EDIT", "true").strip().lower() in ("false", "0", "off", "no"):
        return video_path
    try:
        from .channel_style import style_for

        style = style_for(channel) if channel is not None else {}
        strength = float(style.get("punch", 0.10))
        grade = str(style.get("grade") or "") if on("grade") else ""
        duration = _duration(video_path)
        width, height = _size(video_path)
        words = global_words(run_dir, scene_marks)
        punches = pick_punches(words, duration, content_type) if on("punch") and strength > 0 else []
        callouts = pick_callouts(words, duration, content_type) if on("callouts") else []
        long = content_type == "long"
        cards = chapter_cards(lesson, run_dir, duration) if long and on("chapters") else []
        progress = long and on("progress") and duration > 60
        if not (punches or callouts or cards or progress or grade):
            print("[edit] nothing to add")
            return video_path
        folder = Path(run_dir) / "premium_edit"
        folder.mkdir(exist_ok=True)
        fps = int(settings.video_fps)
        chain = []
        if punches:
            chain.append(punch_filter(punches, width, height, fps, strength))
        if grade:
            chain.append(grade)  # the channel's own colour look
        chain += callout_filters(callouts, folder, width, height, content_type,
                                 str(style.get("callout_bg") or "0xFFC400"), str(style.get("callout_fg") or "black"))
        chain += chapter_filters(cards, folder, width, height)
        graph = f"[0:v]{','.join(chain) if chain else 'null'}[v0]"
        out_label = "v0"
        if progress:
            bar = 8
            graph += (
                f";[v0]drawbox=x=0:y=ih-{bar}:w=iw:h={bar}:color=white@0.25:t=fill[v1]"
                f";color=c=0xFFC400:s={width}x{bar}:r={fps}:d={duration:.3f}[bar]"
                f";[v1][bar]overlay=x='-w+w*t/{duration:.3f}':y=H-{bar}:eval=frame:shortest=1[v2]"
            )
            out_label = "v2"
        from .video import _video_encode_args

        out = Path(run_dir) / "video_premium.mp4"
        subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(video_path),
                        "-filter_complex", graph, "-map", f"[{out_label}]", "-map", "0:a?",
                        "-r", str(fps), *_video_encode_args(), "-c:a", "copy", str(out)],
                       check=True, timeout=3600)
        if _duration(out) < duration - 1.0:
            raise RuntimeError("the edited video came out shorter")
        out.replace(video_path)
        print(f"[edit] {style.get('name', 'default')} style: {len(punches)} punch-in(s), {len(callouts)} callout(s)"
              + (f", {len(cards)} chapter card(s)" if long else "")
              + (", progress bar" if progress else ""))
    except Exception as exc:
        print(f"[edit] premium editing skipped: {exc}")
    return video_path


# ---------------------------------------------------------------- pacing

def _silences(path: Path, noise_db: int = -38, min_len: float = 0.45) -> list[tuple[float, float]]:
    run = subprocess.run([ffmpeg_bin(), "-hide_banner", "-nostats", "-i", str(path), "-af",
                          f"silencedetect=noise={noise_db}dB:d={min_len}", "-f", "null", "-"],
                         capture_output=True, text=True, timeout=120)
    found, start = [], None
    for line in run.stderr.splitlines():
        m = re.search(r"silence_start: (-?[\d.]+)", line)
        if m:
            start = max(0.0, float(m.group(1)))
        m = re.search(r"silence_end: ([\d.]+)", line)
        if m and start is not None:
            found.append((start, float(m.group(1))))
            start = None
    if start is not None:
        found.append((start, _duration(path)))
    return found


def keep_segments(silences: list, total: float, inner_keep: float = 0.28,
                  lead_keep: float = 0.05, tail_keep: float = 0.12) -> list[tuple[float, float]]:
    """The parts of the audio to keep: every pause shortened to `inner_keep`."""
    keep, at = [], 0.0
    for s, e in silences:
        if s <= 0.02:                       # leading silence
            cut_from, cut_to = 0.0, max(0.0, e - lead_keep)
        elif e >= total - 0.02:             # trailing silence
            cut_from, cut_to = s + tail_keep, total
        else:
            cut_from, cut_to = s + inner_keep / 2, e - inner_keep / 2
        if cut_to - cut_from < 0.08:
            continue
        if cut_from > at:
            keep.append((at, cut_from))
        at = cut_to
    if at < total:
        keep.append((at, total))
    return keep


def remap(t: float, keep: list[tuple[float, float]]) -> float:
    """Where original time `t` lands once only the `keep` segments remain."""
    new = 0.0
    for a, b in keep:
        if t <= a:
            return new
        if t <= b:
            return new + (t - a)
        new += b - a
    return new


def tighten_voice(path: Path, marks: list | None) -> list | None:
    """Shorten long pauses in one scene's voice; returns the word marks moved to match."""
    if not on("pacing"):
        return marks
    try:
        total = _duration(path)
        keep = keep_segments(_silences(path), total)
        kept = sum(b - a for a, b in keep)
        if not keep or total - kept < 0.15 or kept < 0.5:
            return marks
        parts = [f"[0:a]atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS[s{i}]" for i, (a, b) in enumerate(keep)]
        parts.append("".join(f"[s{i}]" for i in range(len(keep))) + f"concat=n={len(keep)}:v=0:a=1[a]")
        tmp = path.with_name(path.stem + "_tight" + path.suffix)
        subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
                        "-filter_complex", ";".join(parts), "-map", "[a]", "-q:a", "2", str(tmp)],
                       check=True, timeout=300)
        tmp.replace(path)
        print(f"[edit] {path.name}: {total - kept:.2f} s of pauses cut")
        if not marks:
            return marks
        moved = []
        for word, start, dur in marks:
            a = remap(float(start), keep)
            b = remap(float(start) + float(dur), keep)
            moved.append((word, round(a, 3), round(max(0.05, b - a), 3)))
        return moved
    except Exception as exc:
        print(f"[edit] pauses left as they were ({path.name}): {exc}")
        return marks


# ---------------------------------------------------------------- beat

def beat_grid(music_path: Path, seconds: float = 90.0) -> tuple[float, float, float] | None:
    """(period, phase, confidence) of the music's beat, from its first `seconds`."""
    import numpy as np

    sr, hop, size = 11025, 256, 1024
    raw = subprocess.run([ffmpeg_bin(), "-v", "error", "-t", f"{seconds}", "-i", str(music_path),
                          "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
                         capture_output=True, timeout=180).stdout
    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if audio.size < sr * 8:
        return None
    frames = 1 + (audio.size - size) // hop
    index = np.arange(size)[None, :] + hop * np.arange(frames)[:, None]
    spectrum = np.abs(np.fft.rfft(audio[index] * np.hanning(size), axis=1))
    spectrum = np.log1p(spectrum * 10)
    flux = np.maximum(0.0, np.diff(spectrum, axis=0)).sum(axis=1)
    flux = flux - np.convolve(flux, np.ones(16) / 16, mode="same")
    flux = np.maximum(flux, 0.0)
    if not flux.any():
        return None
    rate = sr / hop
    lags = np.arange(int(rate * 60 / 180), int(rate * 60 / 60) + 1)  # 60-180 BPM
    corr = np.array([float(np.dot(flux[:-lag], flux[lag:])) / (len(flux) - lag) for lag in lags])
    best = int(lags[int(np.argmax(corr))])
    confidence = float(corr.max() / (corr.mean() + 1e-9))
    phases = [float(flux[p::best].mean()) for p in range(best)]
    phase = int(np.argmax(phases))
    return best / rate, phase / rate, confidence


def music_offset(music_path: Path, cuts: list[float]) -> float:
    """Seconds to skip into the music so its beats fall on the scene cuts (0 = leave it)."""
    if not on("beat") or not cuts:
        return 0.0
    try:
        grid = beat_grid(music_path)
        if not grid or grid[2] < 1.3:
            return 0.0
        period, phase, _ = grid
        best, best_score = 0.0, None
        for step in range(100):
            offset = period * step / 100
            score = 0.0
            for cut in cuts:
                d = ((cut + offset - phase) % period) / period
                score += min(d, 1 - d)
            if best_score is None or score < best_score:
                best, best_score = offset, score
        print(f"[edit] music beat {60 / period:.0f} BPM; starts {best:.2f} s in so cuts land on beats")
        return round(best, 3)
    except Exception as exc:
        print(f"[edit] beat alignment skipped: {exc}")
        return 0.0


def scene_cuts(run_dir: Path) -> list[float]:
    try:
        starts = json.loads((Path(run_dir) / "scene_timings.json").read_text(encoding="utf-8"))["starts"]
        return [float(s) for s in starts[1:]]
    except Exception:
        return []
