"""The Ain News anchor wears a different outfit in each video.

She is the same fictional woman in every outfit: only her clothes change. Each
outfit was made by recolouring her navy suit (a per-frame clothes mask,
segformer_b2_clothes, and a shading-preserving colour change) in
data/presenter/anchor.jpg and in every frame of the original idle clips, so
face, hair, hands, desk, studio, framing and motion are the original's:

    data/presenter/outfits/<n>/anchor.jpg      the thumbnail picture
    data/presenter/outfits/<n>/idle_<k>.mp4    the same idle clips in that outfit

    1 charcoal grey, 2 burgundy, 3 emerald green, 4 camel, 5 ivory cream

Outfit 0 is the original (data/presenter/anchor.jpg + anchor_idles/), and is
also the fallback when no other outfit is complete.

One outfit per video: for_run(run_dir) picks it the first time (the next one
after the last video's, so two videos in a row never match), writes it into
the run folder (anchor_outfit.txt), and returns the same outfit to the
lip-sync job and to every thumbnail of that run, a remake included. The last
outfit is kept in data/anchor_outfit_state.json, which the GitHub runs carry
on the bot-state branch.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .config import settings

PRESENTER = settings.root / "data" / "presenter"
OUTFITS_DIR = PRESENTER / "outfits"
STATE_FILE = settings.root / "data" / "anchor_outfit_state.json"
RUN_FILE = "anchor_outfit.txt"


@dataclass(frozen=True)
class Outfit:
    number: int
    image: Path
    idles: tuple[Path, ...]


def available() -> list[Outfit]:
    """Every complete outfit (a picture and at least two idle clips), outfit 0 first."""
    out = []
    original = sorted((PRESENTER / "anchor_idles").glob("idle_*.mp4"))
    if (PRESENTER / "anchor.jpg").is_file() and original:
        out.append(Outfit(0, PRESENTER / "anchor.jpg", tuple(original)))
    if OUTFITS_DIR.is_dir():
        for folder in sorted(OUTFITS_DIR.iterdir(), key=lambda p: (len(p.name), p.name)):
            if not folder.name.isdigit() or folder.name == "0":
                continue
            idles = tuple(sorted(folder.glob("idle_*.mp4")))
            if (folder / "anchor.jpg").is_file() and len(idles) >= 2:
                out.append(Outfit(int(folder.name), folder / "anchor.jpg", idles))
    return out


def _state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def next_outfit(last: int | None, outfits: list[Outfit]) -> Outfit:
    """The outfit after `last` in turn (never the same one twice in a row)."""
    numbers = [o.number for o in outfits]
    if last not in numbers:
        return outfits[0]
    return outfits[(numbers.index(last) + 1) % len(outfits)]


def for_run(run_dir: Path | str | None) -> Outfit | None:
    """This video's outfit: picked once per run folder, then always the same."""
    outfits = available()
    if not outfits:
        return None
    by_number = {o.number: o for o in outfits}
    marker = Path(run_dir) / RUN_FILE if run_dir else None
    if marker and marker.is_file():
        try:
            chosen = by_number.get(int(marker.read_text(encoding="utf-8").strip()))
            if chosen:
                return chosen
        except ValueError:
            pass
    state = _state()
    chosen = next_outfit(state.get("last"), outfits)
    if marker and marker.parent.is_dir():
        marker.write_text(str(chosen.number), encoding="utf-8")
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps({"last": chosen.number, "run": Path(run_dir).name}, indent=1) + "\n",
                              encoding="utf-8")
        print(f"[anchor] outfit {chosen.number} for this video")
    return chosen


def anchor_image(run_dir: Path | str | None, default: Path) -> Path:
    """The anchor picture for a thumbnail in this run (the default when there is none)."""
    outfit = for_run(run_dir)
    return outfit.image if outfit else default
