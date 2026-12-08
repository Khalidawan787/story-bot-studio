"""Thumbnails for the map channel (thumbnail_style "map").

The background is a clean frame of the video itself (no captions or title,
remotion MapStory with clean=true) at the moment most of the map is coloured.
On top: a big 2-line headline with its key words in yellow, and the year as a
yellow stamp when the title names one. Shorts get a 1080x1920 card, long videos
1280x720.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from .config import settings

FONT = settings.root / "remotion" / "public" / "ArchivoBlack-Regular.ttf"
YELLOW = (255, 210, 63)


def clean_frame(run_dir: Path, seconds: float, out: Path) -> Path:
    """A frame of the map with no captions, title or year (remotion still):
    the 1920x1080 MapStoryWide for a long video (props "wide"), else the Short."""
    from .map_video import REMOTION_DIR, composition

    run_dir = Path(run_dir).resolve()
    props = json.loads((run_dir / "props.json").read_text(encoding="utf-8"))
    props["clean"] = True
    clean_props = run_dir / "props_clean.json"
    clean_props.write_text(json.dumps(props), encoding="utf-8")
    png = run_dir / "thumb_frame.png"
    subprocess.run([shutil.which("npx"), "remotion", "still", "src/map/index.ts",
                    composition(bool(props.get("wide"))), str(png),
                    f"--frame={int(seconds * 30)}", f"--props={clean_props}",
                    f"--public-dir={run_dir / 'public'}", "--log=error"],
                   cwd=REMOTION_DIR, check=True, timeout=600)
    Image.open(png).convert("RGB").save(out, quality=93)
    return out


def _subjects(run_dir: Path) -> list[str]:
    """The video's main names (Wikipedia article, then the narration's most used
    names) from the run's story.json; [] when there is none."""
    try:
        from .title_check import main_entities

        story = json.loads((Path(run_dir) / "story.json").read_text(encoding="utf-8"))
        lines = [str(row.get("text") or "") for row in story.get("lines") or []]
        return main_entities(str(story.get("source_title") or ""), lines, limit=3)
    except Exception:
        return []


def _same_subject(headline: str, subjects: list[str]) -> bool:
    """True when the headline names one of the video's main names (or there are none to check)."""
    from .title_check import _JOINERS, _NOT_ENTITY, _stem, _words

    wanted = {_stem(w) for name in subjects for w in _words(name)
              if w not in _NOT_ENTITY and w not in _JOINERS and len(w) > 2}
    if not wanted:
        return True
    return bool(wanted & {_stem(w) for w in _words(headline.replace("*", ""))})


def _headline(title: str, subjects: list[str] | None = None) -> tuple[str, set[str]]:
    """3-6 words with the punch words marked: ("why portugal *never joined spain*")."""
    text = ""
    try:
        from .genre_topics import _script_json

        raw = _script_json(
            "Write the text for a YouTube Shorts thumbnail of a history map video.\n"
            f"Video title: {title}\n"
            'Return ONLY JSON: {"headline": str}: 3 to 6 words, a curious hook a viewer must click, '
            "with the 1 to 3 strongest words wrapped in *stars* (e.g. \"Why Is *Africa* So *Straight?*\"). "
            "Name the same place, country or event the title names"
            + (f" ({subjects[0]})" if subjects else "") + ". No claim the title does not make.")
        text = str(raw.get("headline") or "").strip()
        # The card must point at the title's own place: a Transnistria Short
        # once went out with a Finland headline (Atlas Novera brief, 2026-12-09).
        if text and not _same_subject(text, subjects or []):
            print(f"[map thumbnail] headline {text!r} names something else; using the title")
            text = ""
    except Exception as exc:
        print(f"[map thumbnail] headline from the title ({exc})")
    if not text or len(text.split()) > 8:
        words = re.sub(r"[|:].*$", "", title).split()[:6]
        text = " ".join(words[:-2] + [f"*{w}*" for w in words[-2:]])
    marked = {w.strip("*.,!?").lower() for w in re.findall(r"\*([^*]+)\*", text) for w in w.split()}
    return text.replace("*", ""), marked


def _wrap(draw, words, font, width):
    lines, line = [], []
    for word in words:
        test = " ".join(line + [word])
        if line and draw.textlength(test, font=font) > width:
            lines.append(line)
            line = [word]
        else:
            line.append(word)
    if line:
        lines.append(line)
    return lines


def compose(title: str, frame: Path, out: Path, vertical: bool = True, channel_id: str = "") -> Path:
    W, H = (1080, 1920) if vertical else (1280, 720)
    base = Image.open(frame).convert("RGB")
    # Fill the card, keeping the top-middle (where the map story is) in view.
    scale = max(W / base.width, H / base.height)
    base = base.resize((round(base.width * scale), round(base.height * scale)), Image.LANCZOS)
    left = (base.width - W) // 2
    top = max(0, min(base.height - H, int((base.height - H) * 0.35)))
    card = base.crop((left, top, left + W, top + H))
    card = ImageEnhance.Color(card).enhance(1.25)
    card = ImageEnhance.Contrast(card).enhance(1.08)

    # Dark band behind the headline, fading into the map.
    shade = Image.new("L", (W, H), 0)
    band = int(H * (0.36 if vertical else 0.5))
    sd = ImageDraw.Draw(shade)
    for y in range(band):
        sd.line([(0, y), (W, y)], fill=int(200 * (1 - y / band) ** 1.4))
    card = Image.composite(Image.new("RGB", (W, H), (5, 10, 25)), card, shade)

    text, marked = _headline(title, _subjects(Path(out).parent))
    draw = ImageDraw.Draw(card)
    size = 150 if vertical else 92
    while True:
        font = ImageFont.truetype(str(FONT), size)
        lines = _wrap(draw, text.upper().split(), font, W - (120 if vertical else 90))
        if len(lines) <= 3 or size <= 70:
            break
        size -= 10
    y = int(H * (0.07 if vertical else 0.06))
    stroke = max(8, size // 9)
    for line in lines:
        widths = [draw.textlength(w + " ", font=font) for w in line]
        x = (W - (sum(widths) - draw.textlength(" ", font=font))) / 2
        for word, wd in zip(line, widths):
            color = YELLOW if word.strip(".,!?:").lower() in marked else (255, 255, 255)
            # A hard drop shadow, then the outlined word.
            draw.text((x + 6, y + 9), word, font=font, fill=(0, 0, 0), stroke_width=stroke, stroke_fill=(0, 0, 0))
            draw.text((x, y), word, font=font, fill=color, stroke_width=stroke, stroke_fill=(10, 10, 10))
            x += wd
        y += int(size * 1.08)

    year = re.search(r"\b(1[0-9]{3}|20[0-2][0-9])\b", title)
    if year:
        stamp_font = ImageFont.truetype(str(FONT), 110 if vertical else 70)
        label = year.group(1)
        tw = draw.textlength(label, font=stamp_font)
        stamp = Image.new("RGBA", (int(tw + 90), 190 if vertical else 120), (0, 0, 0, 0))
        st = ImageDraw.Draw(stamp)
        st.rounded_rectangle([6, 6, stamp.width - 6, stamp.height - 6], 22, fill=YELLOW + (255,),
                             outline=(17, 17, 17, 255), width=9)
        st.text((45, (stamp.height - (110 if vertical else 70)) / 2 - 12), label, font=stamp_font, fill=(17, 17, 17))
        stamp = stamp.rotate(-5, expand=True, resample=Image.BICUBIC)
        card.paste(stamp, ((W - stamp.width) // 2, y + 20), stamp)

    # The channel's logo (dashboard: Brand & thumbnail style), bottom centre.
    if channel_id:
        from .brand import logo

        mark = logo(channel_id)
        if mark:
            badge = Image.open(mark).convert("RGBA")
            bw = int(W * (0.42 if vertical else 0.22))
            badge = badge.resize((bw, max(1, int(badge.height * bw / badge.width))), Image.LANCZOS)
            card.paste(badge, ((W - bw) // 2 if vertical else W - bw - 30,
                               H - badge.height - (150 if vertical else 28)), badge)

    # A thin yellow frame makes the card read as one object on the shelf.
    edge = ImageDraw.Draw(card)
    edge.rectangle([0, 0, W - 1, H - 1], outline=YELLOW, width=10 if vertical else 7)
    card = card.filter(ImageFilter.UnsharpMask(radius=1.2, percent=60))
    out.parent.mkdir(parents=True, exist_ok=True)
    card.save(out, quality=92)
    return out


def for_lesson(lesson, run_dir: Path, content_type: str = "short", channel=None) -> Path | None:
    """The map channel's card for a finished map video (pipeline._topic_thumbnail).
    A long video (content_type "long") gets a 1280x720 card from a clean frame of
    its own 16:9 render."""
    run_dir = Path(run_dir)
    try:
        story = json.loads((run_dir / "story.json").read_text(encoding="utf-8"))
        vertical = content_type == "short" and not story.get("wide")
        frame = clean_frame(run_dir, story["seconds"] * 0.66, run_dir / "thumb_frame.jpg")
        return compose(lesson.title, frame, run_dir / "thumbnail.jpg", vertical=vertical,
                       channel_id=str(getattr(channel, "id", "") or ""))
    except Exception as exc:
        print(f"[map thumbnail] not made: {exc}")
        return None
