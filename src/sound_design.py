"""Sound design: hits, transitions and an ambient bed under the narration.

Every sound is synthesised with ffmpeg (noise, sine sweeps, envelopes), so there
is no library to download and nothing to license. Each channel gets its own
palette, placed from the real scene times (scene_timings.json):

    hook        a hit on the first frame (boom, or a sparkle for cartoons)
    transition  a whoosh / pop where each scene starts
    bed         a quiet ambience for the whole video (wind, machine hum)

The sounds sit well under the voice; the background music (music.py) is
added after this and ducks under the voice as before. Off with
ENABLE_SOUND_DESIGN=false; anything that fails leaves the video as it was.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .visuals import ffmpeg_bin

SR = 44100

# name -> lavfi source graph (mono, 44.1 kHz). Expressions use t (seconds).
SOUNDS = {
    "whoosh": ("anoisesrc=color=pink:r=44100:d=0.7,highpass=f=300,lowpass=f=5000,"
               "afade=t=in:st=0:d=0.45:curve=exp,afade=t=out:st=0.45:d=0.25,volume=0.9"),
    "deep_whoosh": ("anoisesrc=color=brown:r=44100:d=0.9,lowpass=f=1500,"
                    "afade=t=in:st=0:d=0.55:curve=exp,afade=t=out:st=0.55:d=0.35,volume=1.4"),
    "boom": ("aevalsrc='0.9*sin(2*PI*(70-30*t)*t)*exp(-3.2*t)+0.25*(random(0)-0.5)*exp(-30*t)':"
             "s=44100:d=1.4"),
    "pop": "aevalsrc='0.8*sin(2*PI*(700-2600*t)*t)*exp(-22*t)':s=44100:d=0.18",
    "sparkle": ("aevalsrc='0.35*(sin(2*PI*1760*t)+sin(2*PI*2349*t)*exp(-6*t)+sin(2*PI*2637*t)*exp(-9*t))"
                "*exp(-4*t)':s=44100:d=1.0"),
    "wind_bed": ("anoisesrc=color=brown:r=44100:d={d},lowpass=f=500,"
                 "tremolo=f=0.15:d=0.6,volume=0.5"),
    "hum_bed": ("aevalsrc='0.3*sin(2*PI*55*t)+0.15*sin(2*PI*110*t)+0.05*sin(2*PI*220*t)*sin(2*PI*0.2*t)':"
                "s=44100:d={d},lowpass=f=900"),
}

# Per channel style: (hook, transition, bed, transition level dB, bed level dB)
PALETTES = {
    "future": ("boom", "whoosh", "hum_bed", -15, -33),
    "mystery": ("boom", "deep_whoosh", "wind_bed", -19, -31),
    "doodle": ("sparkle", "pop", None, -17, 0),
}
DEFAULT = ("boom", "whoosh", None, -20, 0)


def enabled() -> bool:
    return os.getenv("ENABLE_SOUND_DESIGN", "true").strip().lower() not in ("false", "0", "off", "no")


def palette(channel) -> tuple | None:
    """Story Bot Studio's channels (2026-12-02): None = no sound design at all."""
    genre = str(getattr(channel, "genre", "") or "")
    cid = str(getattr(channel, "id", "") or "")
    if "snuggle" in cid or "sleep" in genre:
        return None  # a sleep story stays calm: no boom, no whoosh
    if getattr(channel, "made_for_kids", False) or genre == "kids":
        return PALETTES["doodle"]
    if genre == "crime":
        return PALETTES["mystery"]
    if genre == "motivation":
        return PALETTES["future"]
    style = str(getattr(channel, "thumbnail_style", "") or "")
    if getattr(channel, "visuals", "") == "cartoon":
        return PALETTES["doodle"]
    return PALETTES.get(style, DEFAULT)


def _make(name: str, out: Path, duration: float = 0.0) -> Path:
    graph = SOUNDS[name].replace("{d}", f"{max(1.0, duration):.2f}")
    subprocess.run([ffmpeg_bin(), "-y", "-v", "error", "-f", "lavfi", "-i", graph,
                    "-ac", "1", "-ar", str(SR), str(out)], check=True, timeout=120)
    return out


def _duration(path: Path) -> float:
    from .visuals import ffprobe_bin

    out = subprocess.run([ffprobe_bin(), "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True, timeout=60)
    return float(out.stdout.strip() or 0)


def add_sound_design(video_path: Path, run_dir: Path, channel) -> Path:
    """Mix hits, transitions and a bed into the video's audio; returns the video."""
    if not enabled():
        return video_path
    run_dir = Path(run_dir)
    try:
        timings = json.loads((run_dir / "scene_timings.json").read_text(encoding="utf-8"))
        # This bot keeps one row per scene (video._write_scene_timings).
        starts = [row["start"] for row in timings] if isinstance(timings, list) else timings["starts"]
    except Exception:
        print("[sound] no scene timings; sound design skipped")
        return video_path
    if palette(channel) is None:
        return video_path
    try:
        hook, transition, bed, t_db, bed_db = palette(channel)
        total = _duration(video_path)
        folder = run_dir / "sfx"
        folder.mkdir(exist_ok=True)
        hit = _make(hook, folder / f"{hook}.wav")
        move = _make(transition, folder / f"{transition}.wav")
        inputs = ["-i", str(video_path), "-i", str(hit), "-i", str(move)]
        chains = ["[1:a]volume=-12dB[h]"]
        labels = ["[h]"]
        # A whoosh just before each scene starts (it leads into the cut); the one
        # transition sound is split into as many copies as there are cuts.
        cuts = [float(s) for s in starts[1:] if float(s) < total]
        if cuts:
            chains.append(f"[2:a]asplit={len(cuts)}" + "".join(f"[m{i}]" for i in range(len(cuts))))
            for i, start in enumerate(cuts):
                at = max(0, int((start - 0.35) * 1000))
                chains.append(f"[m{i}]volume={t_db}dB,adelay={at}|{at}[t{i}]")
                labels.append(f"[t{i}]")
        if bed:
            bed_path = _make(bed, folder / f"{bed}.wav", total)
            inputs += ["-i", str(bed_path)]
            chains.append(f"[3:a]volume={bed_db}dB,afade=t=in:st=0:d=2,"
                          f"afade=t=out:st={max(0.0, total - 2):.2f}:d=2[bed]")
            labels.append("[bed]")
        mix = "".join(labels) + f"amix=inputs={len(labels)}:normalize=0:duration=longest[fx]"
        final = f"[0:a][fx]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.95[a]"
        out = run_dir / "video_with_sfx.mp4"
        subprocess.run([ffmpeg_bin(), "-y", "-v", "error", *inputs, "-filter_complex",
                        ";".join([*chains, mix, final]), "-map", "0:v", "-map", "[a]",
                        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)],
                       check=True, timeout=900)
        out.replace(video_path)
        print(f"[sound] {hook} hit, {len(starts) - 1} {transition}s{', ' + bed if bed else ''}")
    except Exception as exc:
        print(f"[sound] sound design skipped: {exc}")
    return video_path
