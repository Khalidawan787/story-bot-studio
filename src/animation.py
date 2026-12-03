"""Free animated scenes drawn with Remotion (remotion/src/anim/).

Off by default. A channel switches it on with its `animation` field in
channels.json:

  "space"    a 3D space shot (SpaceScene: a planet, the Sun, a galaxy, a star
             field, a moon in orbit, an asteroid, a spaceship, a black hole)
             becomes the scene's footage, in place of a stock clip or a still.
             It goes through the same encode as a stock clip (fit, grade,
             captions), so the rest of the pipeline sees an ordinary clip.
  "animals"  a doodle animal sticker with a reaction (?, idea, heart, zzz,
             surprise) (LottieScene) laid over the top of the scene's own
             footage. The real footage stays the subject of the scene and
             what Video QA judges; the sticker only adds a reaction.

Which scenes: keyword rules on each scene's line (a space word; an animal
name with a question or a feeling), about one scene in four, never two in a
row, and never the first scene (the preview opener replaces it) unless the
opener is off and it plainly fits. ANIMATION_AI_CHECK=on also asks the script
model to confirm the picks; without AI the rules decide alone.

Nothing here may cost a video: a render that fails or runs too long leaves the
scene with its normal picture or clip. Each pick, render time and failure is
logged in <run>/animation/animation_log.json.

Env: ANIMATION=off (all channels off), ANIMATION_GL (default swangle, the
software GL that works on CPU-only runners), ANIMATION_TIMEOUT (seconds per
clip, 300), ANIMATION_BUDGET (seconds per video, 900), ANIMATION_AI_CHECK.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .config import settings

REMOTION_DIR = settings.root / "remotion"
ENTRY = "src/anim/index.ts"
FOLDER = "animation"
MAX_CLIP_SECONDS = 6.0
KINDS = ("space", "animals")

STYLE = {"font": "Montserrat-ExtraBold.ttf", "color": "#FFFFFF", "accent": "#FF6A00"}
DOODLE = {"font": "ArchivoBlack-Regular.ttf", "color": "#FFFFFF", "accent": "#FFC928"}
TEXTURE_CREDIT = {
    "title": "Planet, Sun and Milky Way textures (3D animation)",
    "creator": "Solar System Scope, based on NASA data",
    "license": "CC BY 4.0",
    "source_page": "https://www.solarsystemscope.com/textures/",
}

# ------------------------------------------------------------ switches


def channel_kinds(channel) -> set[str]:
    """The animation kinds this channel has switched on (empty = off)."""
    if os.getenv("ANIMATION", "on").strip().lower() in ("off", "false", "0", "no"):
        return set()
    raw = getattr(channel, "animation", ()) or ()
    if isinstance(raw, str):
        raw = [raw]
    return {str(k).strip().lower() for k in raw} & set(KINDS)


def available() -> bool:
    """Node, Remotion and the 3D/Lottie packages are installed."""
    modules = REMOTION_DIR / "node_modules"
    return bool(shutil.which("npx")) and all(
        (modules / name).exists() for name in ("remotion", "@remotion/three", "@remotion/lottie", "three"))


# ------------------------------------------------------------ scene picking

_STRONG_SPACE = [
    (r"black holes?", "blackhole", None),
    (r"galax(?:y|ies)|milky way|nebula[es]?", "galaxy", None),
    (r"asteroids?|meteor(?:ite)?s?|comets?", "asteroid", None),
    (r"rockets?|spaceships?|spacecraft|starships?|space ?probes?", "spaceship", None),
    (r"orbit(?:s|ing|ed|al)?", "orbit", None),
    (r"mars|martian", "planet", "mars"),
    (r"jupiter", "planet", "jupiter"),
    (r"saturn", "planet", "saturn"),
    (r"(?:the )?moon|lunar", "planet", "moon"),
]
# Words that also mean other things ("down to earth", "sun-dried"): they count
# only next to a second space word.
_WEAK_SPACE = [
    (r"earth", "planet", "earth"),
    (r"(?:the )?sun|solar", "planet", "sun"),
    (r"stars?|starlight|constellations?", "starfield", None),
    (r"planets?|exoplanets?", "planet", None),
    (r"universe|cosmos|cosmic|outer space|deep space|space", "starfield", None),
    (r"satellites?", "orbit", None),
    (r"astronauts?|nasa|telescope", "spaceship", None),
]

ANIMALS = {
    "cat": r"cats?|kittens?|kitty|felines?",
    "dog": r"dogs?|pupp(?:y|ies)|canines?|wolf|wolves",
    "fish": r"fish(?:es)?|archerfish|mudskippers?|salmon|sharks?|goldfish|tuna|trout",
    "owl": r"owls?",
    "bird": r"birds?|crows?|ravens?|parrots?|woodpeckers?|pigeons?|sparrows?|eagles?|penguins?|chickens?|ducks?",
    "frog": r"frogs?|toads?|tadpoles?",
    "bee": r"bees?|bumblebees?|honeybees?",
    "turtle": r"turtles?|tortoises?",
    "monkey": r"monkeys?|apes?|chimps?|chimpanzees?|gorillas?|orangutans?|baboons?",
    "elephant": r"elephants?",
}

REACTIONS = [
    ("zzz", r"sleep\w*|asleep|naps?|bedtime|tired|exhausted|snooz\w*|dream\w*"),
    ("heart", r"love[sd]?|loving|cuddl\w*|hug\w*|affection\w*|friends?|bond\w*|cute|adorable|happ(?:y|iness)"),
    ("surprise", r"surpris\w*|shocked|shocking|amazing|incredible|astonish\w*|terrif\w*|scar(?:e|ed|y)|angr\w*|"
                 r"wow|whoa|bizarre|weird"),
    ("idea", r"discover\w*|learn\w*|smart|clever|brains?|intelligen\w*|solv\w*|secret|answer|figure[sd]? out|"
             r"remember\w*|think\w*|calculat\w*|genius"),
]


def _find(patterns, text: str) -> list[tuple[str, str, str | None]]:
    """(matched word, kind, body) for every pattern found in `text`."""
    hits = []
    for pattern, kind, body in patterns:
        m = re.search(rf"\b(?:{pattern})\b", text, flags=re.I)
        if m:
            hits.append((m.group(0).lower(), kind, body))
    return hits


def space_match(text: str, title: str = "") -> dict | None:
    """The space shot a line asks for, or None. Strong words alone, weak words in pairs.
    A moon in orbit circles the planet the line names, else the one in the title."""
    strong = _find(_STRONG_SPACE, text)
    weak = _find(_WEAK_SPACE, text)
    if not strong and len(weak) < 2:
        return None
    hits = strong + weak
    kind = hits[0][1]
    body = next((b for _w, _k, b in hits if b), None)
    if kind == "planet" and not body:
        kind = "starfield"
    if kind == "spaceship" and any(k == "orbit" for _w, k, _b in hits):
        kind = "orbit"
    if kind == "orbit":
        planets = [b for _w, _k, b in hits if b not in (None, "moon", "sun")]
        planets += [b for _w, _k, b in _find(_STRONG_SPACE + _WEAK_SPACE, title) if b not in (None, "moon", "sun")]
        body = planets[0] if planets else "earth"
    words = sorted({w for w, _k, _b in hits})
    return {"kind": kind, "body": body or "earth", "words": words, "score": 2 * len(strong) + len(weak)}


def animal_match(text: str, fallback_text: str = "") -> dict | None:
    """An animal named (in the line, else the title) with a question or a feeling."""
    question = "?" in text
    reaction, feeling = None, ""
    for name, pattern in REACTIONS:
        m = re.search(rf"\b(?:{pattern})\b", text, flags=re.I)
        if m:
            reaction, feeling = name, m.group(0).lower()
            break
    if question:
        reaction = "question"
    if not reaction:
        return None
    for source, bonus in ((text, 2), (fallback_text, 0)):
        for animal, pattern in ANIMALS.items():
            m = re.search(rf"\b(?:{pattern})\b", source, flags=re.I)
            if m:
                words = [m.group(0).lower()] + ([feeling] if feeling else [])
                return {"animal": animal, "reaction": reaction, "words": words,
                        "score": bonus + (2 if question else 1)}
    return None


def _ai_confirm(lesson, picks: list[dict]) -> list[dict]:
    """Ask the script model which picks really fit (optional). Any failure keeps them all."""
    if not picks or os.getenv("ANIMATION_AI_CHECK", "off").strip().lower() not in ("on", "true", "1", "yes"):
        return picks
    try:
        from .genre_topics import _script_json

        rows = "\n".join(f'{p["scene"]}: "{lesson.scenes[p["scene"] - 1].line}" -> {p["what"]}' for p in picks)
        answer = _script_json(
            "A YouTube Short shows a short animation on some scenes. For each scene below, say whether the "
            "animation named after the arrow suits what the narrator says (a literal match, not a pun or a "
            "figure of speech).\n" + rows +
            '\nReply as JSON: {"keep": [scene numbers that suit]}')
        keep = {int(n) for n in answer.get("keep", [])}
        return [p for p in picks if p["scene"] in keep]
    except Exception as exc:
        print(f"[animation] AI check skipped ({exc}); keeping the rule picks")
        return picks


def pick_scenes(lesson, channel, use_ai: bool = True) -> list[dict]:
    """Which scenes get an animation, as dicts with scene (1-based), kind and props."""
    kinds = channel_kinds(channel)
    scenes = list(getattr(lesson, "scenes", []) or [])
    if not kinds or not scenes:
        return []
    title = str(getattr(lesson, "title", "") or "")
    candidates = []
    for number, scene in enumerate(scenes, start=1):
        text = f"{scene.line} {scene.label}"
        if "space" in kinds:
            m = space_match(text, title)
            if m:
                what = m["kind"] if m["kind"] != "planet" else m["body"]
                candidates.append({"scene": number, "type": "space", "what": what, **m})
                continue
        if "animals" in kinds:
            m = animal_match(str(scene.line), title)
            if m:
                candidates.append({"scene": number, "type": "animals",
                                   "what": f'{m["animal"]} + {m["reaction"]}', **m})
    cap = max(1, round(len(scenes) / 4))
    chosen: list[dict] = []
    # Best matches first; ties go to the earlier scene.
    for c in sorted(candidates, key=lambda c: (-c["score"], c["scene"])):
        if len(chosen) >= cap:
            break
        if c["scene"] == 1 and (settings.enable_preview or c["score"] < 4):
            continue  # the hook: the preview opener covers it, and it must hook, not decorate
        if any(abs(c["scene"] - o["scene"]) < 2 for o in chosen):
            continue
        if any(o.get("what") == c["what"] for o in chosen):
            continue  # two of the same shot in one Short is one too many
        chosen.append(c)
    chosen.sort(key=lambda c: c["scene"])
    return _ai_confirm(lesson, chosen) if use_ai else chosen


# ------------------------------------------------------------ rendering


def _log(run_dir: Path, entry: dict) -> None:
    folder = Path(run_dir) / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "animation_log.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        rows = []
    rows.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), **entry})
    path.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")


def _budget_left(run_dir: Path) -> float:
    budget = float(os.getenv("ANIMATION_BUDGET", "900"))
    try:
        rows = json.loads((Path(run_dir) / FOLDER / "animation_log.json").read_text(encoding="utf-8"))
        spent = sum(float(r.get("render_seconds") or 0) for r in rows)
    except Exception:
        spent = 0.0
    return budget - spent


def _bundle(run_dir: Path) -> str:
    """Bundle the compositions once per run (saves ~20 s on every clip); the entry file if that fails."""
    out = (Path(run_dir) / FOLDER / "bundle").resolve()
    if (out / "index.html").exists():
        return str(out)
    try:
        subprocess.run([shutil.which("npx"), "remotion", "bundle", ENTRY, f"--out-dir={out}", "--log=error"],
                       cwd=REMOTION_DIR, check=True, timeout=300, capture_output=True, text=True)
        if (out / "index.html").exists():
            return str(out)
    except Exception as exc:
        print(f"[animation] bundle failed ({exc}); rendering from the entry file")
    return ENTRY


def render(composition: str, props: dict, out: Path, run_dir: Path, transparent: bool = False) -> Path:
    """One Remotion render; raises on failure or timeout."""
    out = Path(out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    props_file = out.with_suffix(".props.json")
    props_file.write_text(json.dumps(props), encoding="utf-8")
    args = [shutil.which("npx"), "remotion", "render", _bundle(run_dir), composition, str(out),
            f"--props={props_file}", "--log=error", f"--gl={os.getenv('ANIMATION_GL', 'swangle')}"]
    if transparent:
        args += ["--codec=vp8", "--image-format=png", "--pixel-format=yuva420p"]
    else:
        args += ["--codec=h264", "--crf=18"]
    subprocess.run(args, cwd=REMOTION_DIR, check=True, capture_output=True, text=True,
                   timeout=float(os.getenv("ANIMATION_TIMEOUT", "300")))
    if not out.exists() or out.stat().st_size < 10_000:
        raise RuntimeError(f"{out.name} was not written")
    return out


def _size(content_type: str) -> dict:
    return {"width": 1080, "height": 1920} if content_type != "long" else {"width": 1920, "height": 1080}


def description(pick: dict) -> str:
    """What the animated clip shows, in the words of the line it was picked for
    (Video QA compares this with the narration)."""
    if pick["type"] == "space":
        what = {"planet": f'the planet {pick["body"]}' if pick["body"] not in ("sun", "moon") else f'the {pick["body"]}',
                "orbit": f'a moon orbiting {pick["body"]}', "galaxy": "a spiral galaxy", "starfield": "a star field",
                "asteroid": "an asteroid", "spaceship": "a spaceship", "blackhole": "a black hole"}[pick["kind"]]
        return f'3D animation of {what}: {", ".join(pick["words"])}'
    return f'cartoon {pick["animal"]} sticker ({pick["reaction"]}): {", ".join(pick["words"])}'


def _record(run_dir: Path, stem: str, pick: dict, clip: Path, seconds: float) -> None:
    """Credits and the QA description for a clip that is used."""
    run_dir = Path(run_dir)
    meta = {"scene": pick["scene"], "type": pick["type"], "kind": pick.get("kind") or "lottie",
            "description": description(pick), "clip": str(clip), "render_seconds": round(seconds, 1)}
    (run_dir / FOLDER / f"{stem}.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    if pick["type"] == "space":
        gen = run_dir / "gen"
        gen.mkdir(parents=True, exist_ok=True)
        # The same credit file pipeline._append_image_credits adds to the description.
        (gen / "animation_textures.wikimedia.json").write_text(json.dumps(TEXTURE_CREDIT), encoding="utf-8")


def plan(lesson, channel, run_dir: Path) -> list[dict]:
    """Pick the scenes once per run and save the plan (<run>/animation/plan.json)."""
    path = Path(run_dir) / FOLDER / "plan.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    if not channel_kinds(channel) or not available():
        return []
    try:
        picks = pick_scenes(lesson, channel)
    except Exception as exc:
        print(f"[animation] no scenes picked ({exc})")
        picks = []
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(picks, indent=1), encoding="utf-8")
    for p in picks:
        _log(run_dir, {"scene": p["scene"], "picked": p["what"], "words": p["words"]})
    return picks


def _pick_for(run_dir: Path, stem: str, kind: str) -> dict | None:
    try:
        number = int(stem.rsplit("_", 1)[-1])
        picks = json.loads((Path(run_dir) / FOLDER / "plan.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    return next((p for p in picks if p["scene"] == number and p["type"] == kind), None)


def space_clip(stem: str, duration: float, run_dir: Path, content_type: str = "short") -> Path | None:
    """The scene's 3D clip, `duration` long, or None to keep its normal footage."""
    pick = _pick_for(run_dir, stem, "space")
    if not pick:
        return None
    run_dir = Path(run_dir)
    folder = run_dir / FOLDER
    final = folder / f"{stem}_space.mp4"
    if final.exists() and final.stat().st_size > 50_000:
        return final
    if _budget_left(run_dir) <= 0:
        _log(run_dir, {"scene": pick["scene"], "status": "skipped", "reason": "time budget spent"})
        return None
    seconds = round(min(MAX_CLIP_SECONDS, max(1.5, duration)), 2)
    props = {**_size(content_type), **STYLE, "kind": pick["kind"], "body": pick["body"], "seconds": seconds,
             "caption": "", "seed": sum(map(ord, stem)) + pick["scene"]}
    started = time.time()
    try:
        raw = render("SpaceScene", props, folder / f"{stem}_space_raw.mp4", run_dir)
        # A narration longer than the clip holds its last frame: the camera move
        # eases to a stop, so the hold reads as the shot settling.
        from .visuals import ffmpeg_bin

        pad = max(0.0, duration - seconds) + 0.5
        subprocess.run([ffmpeg_bin(), "-y", "-v", "error", "-i", str(raw), "-vf", f"tpad=stop_mode=clone:stop_duration={pad:.2f}",
                        "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p", str(final)],
                       check=True, timeout=300)
        spent = time.time() - started
        _record(run_dir, stem, pick, final, spent)
        _log(run_dir, {"scene": pick["scene"], "status": "rendered", "composition": "SpaceScene",
                       "props": props, "render_seconds": round(spent, 1), "file": final.name})
        print(f"[animation] {stem}: {pick['what']} ({spent:.0f} s)")
        return final
    except Exception as exc:
        spent = time.time() - started
        detail = str(getattr(exc, "stderr", "") or "")[-400:]
        _log(run_dir, {"scene": pick["scene"], "status": "failed", "composition": "SpaceScene",
                       "render_seconds": round(spent, 1), "error": f"{exc} {detail}".strip()})
        print(f"[animation] {stem}: kept its normal footage ({exc})")
        final.unlink(missing_ok=True)
        return None


def apply_overlays(run_dir: Path, scene_files: list[Path], content_type: str = "short") -> None:
    """Lay the planned animal stickers over their finished scene clips."""
    run_dir = Path(run_dir)
    from .visuals import ffmpeg_bin

    for scene_file in scene_files:
        scene_file = Path(scene_file)
        pick = _pick_for(run_dir, scene_file.stem, "animals")
        if not pick:
            continue
        folder = run_dir / FOLDER
        marker = folder / f"{scene_file.stem}.lottie.done"
        if marker.exists():
            continue
        if (run_dir / "motion" / f"{scene_file.stem}.done").exists():
            _log(run_dir, {"scene": pick["scene"], "status": "skipped", "reason": "motion graphic already there"})
            continue
        if _budget_left(run_dir) <= 0:
            _log(run_dir, {"scene": pick["scene"], "status": "skipped", "reason": "time budget spent"})
            continue
        started = time.time()
        try:
            from .visuals import ffprobe_bin

            length = float(subprocess.run([ffprobe_bin(), "-v", "error", "-show_entries", "format=duration",
                                           "-of", "csv=p=0", str(scene_file)], capture_output=True, text=True,
                                          check=True).stdout.strip())
            seconds = round(min(MAX_CLIP_SECONDS, max(1.5, length - 0.4)), 2)
            portrait = content_type != "long"
            props = {**_size(content_type), **DOODLE, "animal": pick["animal"], "reaction": pick["reaction"],
                     "background": "transparent", "colors": ["#FFFFFF", "#FFFFFF"], "caption": "",
                     # Between the hook title (top ~30 %, also over the preview
                     # montage, which reuses later scenes) and the captions (60 %+).
                     "seconds": seconds, "x": 0.74 if portrait else 0.84, "y": 0.42 if portrait else 0.3,
                     "size": 0.32 if portrait else 0.2}
            overlay = render("LottieScene", props, folder / f"{scene_file.stem}_lottie.webm", run_dir, transparent=True)
            out = scene_file.with_name(scene_file.stem + "_anim.mp4")
            subprocess.run([ffmpeg_bin(), "-y", "-v", "error", "-i", str(scene_file), "-itsoffset", "0.3",
                            "-c:v", "libvpx", "-i", str(overlay),
                            "-filter_complex", "[0:v][1:v]overlay=0:0:eof_action=pass:format=auto[v]",
                            "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                            "-pix_fmt", "yuv420p", "-c:a", "copy", str(out)], check=True, timeout=600)
            out.replace(scene_file)
            spent = time.time() - started
            marker.write_text(pick["what"], encoding="utf-8")
            _record(run_dir, scene_file.stem, pick, overlay, spent)
            _log(run_dir, {"scene": pick["scene"], "status": "rendered", "composition": "LottieScene",
                           "props": props, "render_seconds": round(spent, 1), "file": overlay.name})
            print(f"[animation] {scene_file.stem}: {pick['what']} ({spent:.0f} s)")
        except Exception as exc:
            detail = str(getattr(exc, "stderr", "") or "")[-400:]
            _log(run_dir, {"scene": pick["scene"], "status": "failed", "composition": "LottieScene",
                           "render_seconds": round(time.time() - started, 1), "error": f"{exc} {detail}".strip()})
            print(f"[animation] {scene_file.stem}: sticker left out ({exc})")


def qa_visual(run_dir: Path, index: int) -> dict | None:
    """What Video QA's storyboard should say a scene shows, when it is animated."""
    path = Path(run_dir) / FOLDER / f"scene_{index:02}.json"
    if not path.exists():
        return None
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if meta.get("type") != "space":
        return None  # a sticker: the scene's own footage is still what it shows
    return {"kind": "animation", "source": "remotion SpaceScene", "description": meta.get("description", ""),
            "query": ""}


if __name__ == "__main__":
    # Offline dry run: which scenes would be animated (no rendering, no AI).
    import argparse

    from .channels import get_channel
    from .lessons import _lesson_from_raw

    parser = argparse.ArgumentParser()
    parser.add_argument("channel")
    parser.add_argument("lessons_file")
    parser.add_argument("--kinds", default="", help="override the channel's animation field, e.g. space,animals")
    args = parser.parse_args()
    import dataclasses

    channel = get_channel(args.channel)
    if args.kinds:
        channel = dataclasses.replace(channel, animation=tuple(args.kinds.split(",")))
    data = json.loads(Path(args.lessons_file).read_text(encoding="utf-8"))
    for key, raw in data.items():
        if not raw.get("scenes"):
            continue
        lesson = _lesson_from_raw(key, raw)
        picks = pick_scenes(lesson, channel, use_ai=False)
        print(f"== {lesson.title} ({len(lesson.scenes)} scenes): {len(picks)} animated")
        for p in picks:
            print(f"   scene {p['scene']:>2}: {p['what']:<28} <- {lesson.scenes[p['scene'] - 1].line}")
