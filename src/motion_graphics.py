"""Motion graphics laid over scenes, drawn with Remotion (remotion/).

Per video, at most three overlays, each on a transparent canvas laid over its
scene clip before the scenes are joined:

  HookTitle    scene 1, every channel: the hook's words pop in one by one
  YearCounter  future channels: the first later scene naming a future year
               counts up from this year to it
  Timeline     history channels: the first later scene naming a past year
               shows a timeline with a marker travelling to it

Colours and fonts follow the channel's style. Remotion renders through Node
and a headless Chrome (about 40 seconds per overlay on a CPU). Anything that
fails leaves the scene as it was. Off with MOTION_GRAPHICS=off.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from .config import settings
from .visuals import ffmpeg_bin

REMOTION_DIR = settings.root / "remotion"

STYLES = {
    "future": {"font": "Montserrat-ExtraBold.ttf", "color": "#FFFFFF", "accent": "#FF6A00"},
    "mystery": {"font": "Cinzel-Black.ttf", "color": "#F1E4C3", "accent": "#D9A441"},
    "doodle": {"font": "ArchivoBlack-Regular.ttf", "color": "#FFFFFF", "accent": "#FFC928"},
}


def _style(channel) -> tuple[str, dict]:
    # Story Bot Studio's channels (2026-12-02): kids are doodle; crime, the
    # fact-checked history channel and the sleep stories take the serif
    # "mystery" look (with a timeline on a past year); the rest "future".
    genre = str(getattr(channel, "genre", "") or "")
    cid = str(getattr(channel, "id", "") or "")
    if getattr(channel, "made_for_kids", False) or genre == "kids":
        return "doodle", STYLES["doodle"]
    if genre == "crime" or getattr(channel, "verified_facts", False) or "snuggle" in cid or "sleep" in genre:
        return "mystery", STYLES["mystery"]
    if not getattr(channel, "thumbnail_style", ""):
        return "future", STYLES["future"]
    name = str(getattr(channel, "thumbnail_style", "") or "future")
    return name, STYLES.get(name, STYLES["future"])


def available() -> bool:
    if os.getenv("MOTION_GRAPHICS", "on").strip().lower() in ("off", "false", "0", "no"):
        return False
    return bool(shutil.which("npx")) and (REMOTION_DIR / "node_modules" / "remotion").exists()


def _hook_text(lesson) -> str:
    core = re.sub(r"\s*[|:–—]\s.*$", "", str(lesson.title or "")).strip()
    if 2 <= len(core.split()) <= 8:
        return core
    return " ".join(str(lesson.scenes[0].label or core).split()[:8])


def _subject(lesson) -> str:
    """'Could Gene Editing Cure Paralysis by 2040?' -> 'Gene Editing Cure Paralysis'."""
    core = re.sub(r"\s*[|:–—]\s.*$", "", str(lesson.title or "")).strip().rstrip("?")
    core = re.sub(r"^(could|can|will|would|how|why|what|is|are|did|does)\s+", "", core, flags=re.I)
    core = re.sub(r"\s+(by|in|before|until)\s+\d{4}$", "", core, flags=re.I)
    return " ".join(core.split()[:6])


def plan(lesson, channel, content_type: str) -> list[tuple[int, str, dict]]:
    """(scene index from 0, composition, props) for this video."""
    style_name, look = _style(channel)
    portrait = content_type == "short"
    size = {"width": 1080, "height": 1920} if portrait else {"width": 1920, "height": 1080}
    base = {**size, **look, "text": "", "from": 0, "to": 0, "label": "", "year": 0, "seconds": 3}
    out = [(0, "HookTitle", {**base, "text": _hook_text(lesson), "seconds": 3})]
    now = datetime.now().year
    for index, scene in enumerate(lesson.scenes[1:], start=1):
        years = [int(y) for y in re.findall(r"\b(1[0-9]{3}|2[0-2][0-9]{2})\b", str(scene.line))]
        label = " ".join(str(scene.label or "").split()[:6])
        if style_name == "future":
            future = [y for y in years if now < y <= 2200]
            if future:
                out.append((index, "YearCounter", {**base, "from": now, "to": future[0], "label": _subject(lesson),
                                                    "seconds": 2.5}))
                break
        elif style_name == "mystery":
            past = [y for y in years if 1000 <= y <= now]
            if past:
                out.append((index, "Timeline", {**base, "year": past[0], "label": label, "seconds": 2.5}))
                break
    # A future video whose year is only in its title ("... by 2040?") counts up
    # to it on the second scene.
    if style_name == "future" and len(out) == 1 and len(lesson.scenes) > 1:
        title_years = [int(y) for y in re.findall(r"\b(2[0-2][0-9]{2})\b", str(lesson.title)) if now < int(y) <= 2200]
        if title_years:
            out.append((1, "YearCounter", {**base, "from": now, "to": title_years[0],
                                           "label": _subject(lesson),
                                           "seconds": 2.5}))
    return out


def _render(composition: str, props: dict, out: Path) -> Path:
    out = Path(out).resolve()       # Remotion runs from remotion/, so paths must be absolute
    props_file = out.with_suffix(".json")
    props_file.write_text(json.dumps(props), encoding="utf-8")
    subprocess.run([shutil.which("npx"), "remotion", "render", "src/index.ts", composition, str(out),
                    "--codec=vp8", "--image-format=png", "--pixel-format=yuva420p",
                    f"--props={props_file}", "--log=error"],
                   cwd=REMOTION_DIR, check=True, timeout=600, capture_output=True, text=True)
    return out


def _overlay(scene_file: Path, overlay: Path, delay: float = 0.2) -> None:
    out = scene_file.with_name(scene_file.stem + "_mg.mp4")
    subprocess.run([ffmpeg_bin(), "-y", "-v", "error", "-i", str(scene_file), "-itsoffset", f"{delay}",
                    "-c:v", "libvpx", "-i", str(overlay),
                    "-filter_complex", "[0:v][1:v]overlay=0:0:eof_action=pass:format=auto[v]",
                    "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                    "-pix_fmt", "yuv420p", "-c:a", "copy", str(out)], check=True, timeout=600)
    out.replace(scene_file)


def hook_over(video_path: Path, run_dir: Path, text: str, lesson, channel, content_type: str) -> None:
    """The animated hook over the first seconds of the finished video (after the opener)."""
    if not available():
        return
    folder = Path(run_dir) / "motion"
    folder.mkdir(exist_ok=True)
    marker = folder / "video_hook.done"
    if marker.exists():
        return
    try:
        props = dict(plan(lesson, channel, content_type)[0][2])
        props["text"] = " ".join(re.sub(r"\s*\|.*$", "", str(text)).split()[:9])
        overlay = _render("HookTitle", props, folder / "video_HookTitle.webm")
        _overlay(Path(video_path), overlay)
        marker.write_text("HookTitle", encoding="utf-8")
        print(f"[motion] HookTitle over the opener: {props['text']}")
    except Exception as exc:
        detail = getattr(exc, "stderr", "") or ""
        print(f"[motion] hook left out: {exc} {str(detail)[-300:]}")


def apply(lesson, channel, content_type: str, run_dir: Path, scene_files: list[Path],
          skip_hook: bool = False) -> None:
    """Lay the planned overlays over their scene clips (once per scene)."""
    if not available():
        return
    folder = Path(run_dir) / "motion"
    folder.mkdir(exist_ok=True)
    for index, composition, props in plan(lesson, channel, content_type):
        if skip_hook and composition == "HookTitle":
            continue
        if index >= len(scene_files):
            continue
        scene_file = Path(scene_files[index])
        marker = folder / f"{scene_file.stem}.done"
        if marker.exists():
            continue
        try:
            overlay = _render(composition, props, folder / f"{scene_file.stem}_{composition}.webm")
            _overlay(scene_file, overlay)
            marker.write_text(composition, encoding="utf-8")
            print(f"[motion] {composition} on {scene_file.stem}")
        except Exception as exc:
            detail = getattr(exc, "stderr", "") or ""
            print(f"[motion] {composition} left out on {scene_file.stem}: {exc} {str(detail)[-300:]}")
