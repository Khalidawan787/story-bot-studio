"""Map story videos: history told on a satellite map (for a new map channel).

No existing channel uses this. One topic becomes a vertical Short:

  plan      the script model writes the narration line by line, and for each
            line what the map does: which countries the camera frames, which
            are filled (and in what colour), which get a name label, and which
            icons pop up (crown, swords, a flag ...)
  geo       Natural Earth borders (public domain) are projected (Web Mercator)
            into the pixels of a NASA Blue Marble satellite image (public
            domain, NASA GIBS) of exactly the area the camera needs
  voice     each line is spoken (Edge TTS) with word timings for captions
  render    remotion/src/map (MapStory) flies the camera, fills, labels, pops
            the icons and shows the captions; ffmpeg adds voice and music

Run: python -m src.map_video "Why Portugal never became part of Spain" --out out.mp4
     python -m src.map_video "How the Ottoman Empire Rose and Fell" --long --out long.mp4
     (--long: an 8-10 minute 1920x1080 documentary in chapters, MapStoryWide)
Icons: Twemoji (CC BY 4.0, credited in the description).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

from .config import settings

GEO_FILE = settings.root / "data" / "geo" / "ne_50m_admin_0_map_units.geojson"
GEO_URL = ("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/"
           "ne_50m_admin_0_map_units.geojson")
GIBS = "https://gibs.earthdata.nasa.gov/wms/epsg3857/best/wms.cgi"
TWEMOJI = "https://cdn.jsdelivr.net/gh/twitter/twemoji@14.0.2/assets/svg/{}.svg"
REMOTION_DIR = settings.root / "remotion"
W, H = 1080, 1920
FPS = 30
R = 6378137.0

COLORS = {
    "red": "#D7263D", "blue": "#2E5EE0", "green": "#2FA84F", "orange": "#F28C28",
    "purple": "#7B3FC4", "yellow": "#F2C230", "grey": "#9AA0A6", "brown": "#8B5A2B",
    "pink": "#E26AA4", "teal": "#159A9C",
}
ICONS = {
    "crown": "1f451", "swords": "2694", "castle": "1f3f0", "ship": "26f5", "scroll": "1f4dc",
    "handshake": "1f91d", "ring": "1f48d", "skull": "1f480", "fire": "1f525", "coin": "1fa99",
    "money": "1f4b0", "church": "26ea", "mosque": "1f54c", "shield": "1f6e1", "question": "2753",
    "star": "2b50", "anchor": "2693", "book": "1f4d6", "horse": "1f40e", "people": "1f465",
    "mountain": "26f0", "explosion": "1f4a5", "globe": "1f30d", "cross_mark": "274c",
    "check": "2705", "baby": "1f476", "tombstone": "1faa6", "pen": "1f58a", "map": "1f5fa",
}
VOICE = "en-US-GuyNeural"
DIRECTIONS = ("north", "south", "east", "west", "northeast", "northwest", "southeast", "southwest")


# ------------------------------------------------------------ plan

def _units() -> dict:
    if not GEO_FILE.exists():
        GEO_FILE.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(GEO_URL, GEO_FILE)
    data = json.loads(GEO_FILE.read_text(encoding="utf-8"))
    return {f["properties"]["GEOUNIT"]: f for f in data["features"]}


def _map_rules(names) -> str:
    """What the script model writes for every line besides its words (Short and long alike)."""
    return (
        "For EVERY line also say what the map shows. Use ONLY these exact country/region names: "
        f"{', '.join(names)}.\n"
        "- focus: 1-4 names the camera frames on this line\n"
        "- fill: {name: colour} for names whose colour changes on this line (colours: "
        f"{', '.join(COLORS)}, or none to clear). A fill stays until changed. Give each side of the "
        "story its own colour and keep it.\n"
        "- labels: names to write on the map on this line\n"
        f"- icons: up to 3 of {{\"at\": name, \"icon\": one of {', '.join(ICONS)} or flag:<ISO2 "
        "code, e.g. flag:pt>}} that pop up on that place when this line is said\n"
        "- arrows: up to 2 of {\"from\": name, \"to\": name or one of "
        f"{', '.join(DIRECTIONS)}}} for movement on this line: an army marching, a fleet sailing, "
        "people migrating, trade, an invasion. Use them often: every line with movement gets one. "
        "A fill on the same line spreads from the arrow's start.\n\n")


def _parse_lines(rows, units: dict) -> list[dict]:
    """The model's lines, with every map name checked against Natural Earth."""
    lines = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        text = " ".join(str(row.get("text") or "").split())
        if not text:
            continue
        fix = lambda n: units.get(str(n).strip().lower())  # noqa: E731
        focus = [f for f in map(fix, row.get("focus") or []) if f]
        fill = {fix(k): str(v).lower() for k, v in (row.get("fill") or {}).items()
                if fix(k) and (str(v).lower() in COLORS or str(v).lower() == "none")}
        labels = [f for f in map(fix, row.get("labels") or []) if f]
        icons = []
        for icon in row.get("icons") or []:
            if not isinstance(icon, dict):
                continue
            at, name = fix(icon.get("at", "")), str(icon.get("icon", "")).lower()
            if at and (name in ICONS or (name.startswith("flag:") and len(name) == 7)):
                icons.append({"at": at, "icon": name})
        arrows = []
        for arrow in row.get("arrows") or []:
            if not isinstance(arrow, dict):
                continue
            start, end = fix(arrow.get("from", "")), str(arrow.get("to", "")).strip()
            end = fix(end) or (end.lower() if end.lower() in DIRECTIONS else None)
            if start and end and start != end:
                arrows.append({"from": start, "to": end})
        lines.append({"text": text, "focus": focus, "fill": fill, "labels": labels, "icons": icons[:3],
                      "arrows": arrows[:2]})
    return lines


def _carry_focus(lines: list[dict]) -> None:
    """A line without focus keeps the previous framing."""
    last = lines[0]["focus"] or list(lines[0]["fill"]) or ["Spain"]
    for line in lines:
        line["focus"] = line["focus"] or last
        last = line["focus"]


def _style_notes(limit: int) -> str:
    notes = settings.root / "data" / "map_reference" / "style_notes.md"
    if not notes.exists():
        return ""
    # What the reference videos the owner picked do well (style only).
    return ("\n\nStyle notes from reference videos (follow the format, never their topics or words):\n"
            + notes.read_text(encoding="utf-8")[:limit])


LONG_WORDS = (1200, 1500)   # narrated words in a long map documentary (~8-10 minutes)


def plan_long(topic: str, channel=None, source=None) -> dict:
    """A long (8-10 minute, 16:9) map documentary: an outline of 5-7 chapters
    first, then each chapter's lines in its own call (a whole script in one
    answer is too long for the free models), every one with the same map
    fields as a Short's line. The first line of each chapter carries
    `chapter` (its title), shown on screen as a chapter card."""
    from .genre_topics import _script_json

    names = sorted(_units())
    units = {n.lower(): n for n in names}
    source_rule = (
        f"\n\nSOURCE (Wikipedia: {source.title}). Every date, name, number and event in the narration "
        "MUST be stated in this text; leave out anything it does not say. Use its exact dates.\n"
        f"{source.text[:20000]}\n\n") if source is not None else ""
    tone = f"Channel tone: {getattr(channel, 'tone', '')}\n" if channel is not None else ""
    outline = _script_json(
        "You plan a YouTube documentary (8-10 minutes, about 1,300 narrated words) that tells a TRUE "
        f"history story on an animated satellite map. Topic: {topic}" + source_rule + tone +
        "Plan 5 to 7 chapters with a clear beginning, middle and ending:\n"
        "- chapter 1 opens with a hook (a question or surprising fact the whole video answers) and "
        "sets the scene: where, when, who\n"
        "- the middle chapters tell the story in order, each with its own turn (a war, a deal, a "
        "rise, a crisis), so the viewer always wants the next one\n"
        "- the last chapter is the ending: what finally happened and what it means today, and it "
        "answers the hook. Never end on a teaser or an open question.\n"
        "Only facts the source states; no invented numbers, quotes or people.\n"
        'Return JSON only: {"title": "...", "hook": "the question the video answers", "chapters": '
        '[{"title": "2-5 word chapter title", "covers": "2-4 sentences: the events, dates and places '
        'this chapter tells, from the source", "words": 180-260}]}')
    chapters = [c for c in outline.get("chapters") or [] if isinstance(c, dict) and c.get("title")]
    if len(chapters) < 4:
        raise RuntimeError("the long map outline came back with too few chapters")
    chapters = chapters[:7]
    plan_text = "\n".join(f"{n}. {c['title']}: {c.get('covers', '')}" for n, c in enumerate(chapters, 1))
    hook = str(outline.get("hook") or topic)
    per_chapter = round(sum(LONG_WORDS) / 2 / len(chapters))
    lines: list[dict] = []
    for n, chapter in enumerate(chapters, start=1):
        words = max(170, min(300, int(chapter.get("words") or per_chapter), per_chapter + 60))
        count = max(10, round(words / 16))
        fills: dict[str, str] = {}
        for line in lines:
            fills.update(line["fill"])
        fills = {k: v for k, v in fills.items() if v != "none"}
        recent = " ".join(line["text"] for line in lines[-4:])
        place = ("the FIRST chapter: its first line is the hook" if n == 1 else
                 "the LAST chapter: it ends the documentary. Its last 2-3 lines say what finally happened "
                 "and what it means today, and answer the hook" if n == len(chapters) else
                 f"chapter {n} of {len(chapters)}")
        prompt = (
            "You write one chapter of a YouTube documentary that tells a TRUE history story on an "
            f"animated satellite map. Topic: {topic}" + source_rule + tone +
            f"The documentary's hook: {hook}\nThe chapters:\n{plan_text}\n\n"
            f"Write {place}: \"{chapter['title']}\": {chapter.get('covers', '')}\n"
            + (f"The narration so far ended: \"{recent}\" Continue from there; never repeat it.\n" if recent else "")
            + (f"Colours already on the map: {json.dumps(fills)}. Keep each side's colour.\n" if fills else "")
            + f"\nRules for the narration: EXACTLY {count} lines (count them: a shorter chapter is "
            f"rejected), about {words} words in all: each line 13-22 words (one or two full sentences, never a fragment), spoken English for a documentary narrator: vivid, clear, curious, "
            "one idea per line, the story told in order with its causes and consequences. Only well "
            "established facts from the source, with its exact dates; no invented numbers, quotes or people.\n"
            "The map shows TODAY's borders: for an older empire or kingdom, colour the modern countries "
            "its land covered, and never call a modern country by an old name on the map. Move the "
            "camera (focus) often so the picture keeps changing.\n\n"
            + "Never read the chapter title out in the narration; the screen shows it.\n"
            + _map_rules(names) +
            'Return JSON only: {"lines": [{"text": "...", "focus": ["Spain"], "fill": {"Spain": "red"}, '
            '"labels": ["Spain"], "icons": [{"at": "Spain", "icon": "crown"}], '
            '"arrows": [{"from": "Spain", "to": "Portugal"}]}]}'
            + _style_notes(2000))
        # The free models write short; the longest of up to 3 answers is kept.
        got: list[dict] = []
        for _attempt in range(3):
            try:
                answer = _parse_lines(_script_json(prompt).get("lines"), units)
            except Exception as exc:
                print(f"[map] chapter {n} failed once ({exc})")
                answer = []
            if sum(len(x["text"].split()) for x in answer) > sum(len(x["text"].split()) for x in got):
                got = answer
            if len(got) >= count * 0.8 and sum(len(x["text"].split()) for x in got) >= words * 0.75:
                break
            print(f"[map] chapter {n}: {len(answer)} lines, asking again")
        if len(got) < 6:
            raise RuntimeError(f"the long map chapter '{chapter['title']}' came back too short")
        title = str(chapter["title"]).strip()
        # The chapter card shows the title; the narrator does not read it out.
        head = re.match(r'^\W*' + re.escape(title) + r'\W*[:.\-]\s*', got[0]["text"], re.I)
        if head and len(got[0]["text"]) > head.end() + 20:
            rest = got[0]["text"][head.end():]
            got[0]["text"] = rest[0].upper() + rest[1:]
        got[0]["chapter"] = title
        got[0]["chapter_no"] = n
        lines += got
        print(f"[map] chapter {n}/{len(chapters)} '{chapter['title']}': {len(got)} lines")
    total = sum(len(line["text"].split()) for line in lines)
    if total < 950:
        raise RuntimeError(f"the long map script came back too short ({total} words)")
    _carry_focus(lines)
    return {"title": str(outline.get("title") or topic).strip(), "topic": topic, "lines": lines,
            "wide": True, "words": total}


def plan(topic: str, channel=None, source=None, long_form: bool = False) -> dict:
    """`source`: the Wikipedia article (verified_facts.Article) every fact must come from.
    `long_form`: an 8-10 minute 16:9 documentary (plan_long) instead of a Short."""
    from .genre_topics import _script_json

    if long_form:
        return plan_long(topic, channel, source)
    names = sorted(_units())
    source_rule = (
        f"\n\nSOURCE (Wikipedia: {source.title}). Every date, name, number and event in the narration "
        "MUST be stated in this text; leave out anything it does not say. Use its exact dates.\n"
        f"{source.text[:14000]}\n\n") if source is not None else ""
    prompt = (
        "You write a YouTube Short (45-60 seconds) that tells a TRUE history story on an animated "
        f"satellite map. Topic: {topic}" + source_rule + "\n\n"
        "Rules for the narration: 12-16 lines, each 5-14 words, spoken English, punchy and curious, "
        "first line is a hook question or surprising fact that names the main place (the map opens on it). "
        "Tell the events in time order, years written as digits. Only well "
        "established facts with correct dates; no invented numbers, quotes or people.\n"
        "The Short tells the WHOLE story on its own, beginning to end: the viewer must never feel "
        "it stopped halfway. The last 2 lines are the ending: what finally happened (the outcome) "
        "and what it means or why it still matters, answering the hook. Never end on a bare date "
        "or a detail, an open question, a teaser or 'part 2'.\n"
        "The map shows TODAY's borders: for an older empire or kingdom, colour the modern countries "
        "its land covered, and never call a modern country by an old name on the map.\n"
        + (f"Channel tone: {getattr(channel, 'tone', '')}\n" if channel is not None else "") + "\n"
        + _map_rules(names) +
        'Return JSON only: {"title": "...", "lines": [{"text": "...", "focus": ["Spain"], '
        '"fill": {"Spain": "red"}, "labels": ["Spain"], "icons": [{"at": "Spain", "icon": "crown"}], '
        '"arrows": [{"from": "Spain", "to": "Portugal"}]}]}'
    )
    prompt += _style_notes(4000)
    raw = _script_json(prompt)
    lines = _parse_lines(raw.get("lines"), {n.lower(): n for n in names})
    if len(lines) < 6:
        raise RuntimeError("the map plan came back too short")
    _carry_focus(lines)
    return {"title": str(raw.get("title") or topic).strip(), "topic": topic, "lines": lines}


# ------------------------------------------------------------ geography

def _merc(lon: float, lat: float) -> tuple[float, float]:
    lat = max(-85.0, min(85.0, lat))
    return R * math.radians(lon), R * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def _rings(feature) -> list[list[tuple[float, float]]]:
    geom = feature["geometry"]
    polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
    return [[_merc(x, y) for x, y in poly[0]] for poly in polys]  # outer rings only


def _area_centroid(ring):
    a = cx = cy = 0.0
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        c = x0 * y1 - x1 * y0
        a += c
        cx += (x0 + x1) * c
        cy += (y0 + y1) * c
    if abs(a) < 1e-9:
        return abs(a), ring[0]
    return abs(a) / 2, (cx / (3 * a), cy / (3 * a))


def _box(points):
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _main_rings(feature, near=None):
    """The unit's rings, without far-away overseas pieces."""
    rings = _rings(feature)
    biggest = max(rings, key=lambda r: _area_centroid(r)[0])
    bx = _box(biggest)
    # Islands close to the mainland stay (Balearics); far ones go (Canaries).
    span = max(bx[2] - bx[0], bx[3] - bx[1], 200_000) * 0.3
    keep = []
    for ring in rings:
        rb = _box(ring)
        if rb[2] >= bx[0] - span and rb[0] <= bx[2] + span and rb[3] >= bx[1] - span and rb[1] <= bx[3] + span:
            keep.append(ring)
    return keep


WIDE_W, WIDE_H = 1920, 1080    # long videos (MapStoryWide)


def frame_size(wide: bool = False) -> tuple[int, int]:
    return (WIDE_W, WIDE_H) if wide else (W, H)


def _camera_box(names, units, pad=0.35, least=1_700_000, wide=False):
    pts = [p for n in names for ring in _main_rings(units[n]) for p in ring]
    x0, y0, x1, y1 = _box(pts)
    fw, fh = frame_size(wide)
    if wide:
        # 16:9: never closer than ~1,900 x 1,050 km, the subject a little above
        # the middle (captions live in the lower band).
        w, h = max((x1 - x0) * (1 + pad), least * 1.1), max((y1 - y0) * (1 + pad) * 1.12, least * 0.62)
    else:
        # Never closer than ~1,000 km of map: the neighbours stay in view.
        w, h = (x1 - x0) * (1 + pad), max((y1 - y0) * (1 + pad), least)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    # Fit inside a 9:16 frame, with the subject a little above the middle
    # (captions live in the lower third).
    if w / h > fw / fh:
        h = w * fh / fw
    else:
        w = h * fw / fh
    return cx, cy - h * (0.05 if wide else 0.06), w, h


WORLD = 20_037_508.34          # half the width of the Web Mercator world, in metres
WIDE_ZOOM = 1 / 0.82            # the opening/closing view (MapStory: overview.s * 0.82)


def _inside_world(c, grow=1.0):
    """Slide a camera box sideways so its widest view stays inside the world."""
    cx, cy, w, h = c
    half = min(w * grow, 2 * WORLD) / 2
    return max(-WORLD + half, min(WORLD - half, cx)), cy, w, h


def _fill_blank(base: Path, params: str) -> None:
    """Patch the black holes NASA's server leaves in a big image.

    Asked for a large picture near the 180-degree line, GIBS returns a pure
    black band (about 10% of the width) that a small picture of the same area
    does not have. Pure black never occurs in the imagery (deep sea is dark
    blue), so those pixels are filled from a small copy, scaled up.
    """
    from PIL import Image, ImageChops, ImageFilter

    big = Image.open(base).convert("RGB")
    dark = big.convert("L").point(lambda v: 255 if v <= 4 else 0)
    if not dark.getbbox():
        return
    q = dict(urllib.parse.parse_qsl(params))
    k = 512 / max(big.size)
    q["WIDTH"], q["HEIGHT"] = max(1, round(big.width * k)), max(1, round(big.height * k))
    small = base.with_name("basemap_small.jpg")
    urllib.request.urlretrieve(f"{GIBS}?{urllib.parse.urlencode(q)}", small)
    patch = Image.open(small).convert("RGB").resize(big.size, Image.BICUBIC)
    mask = dark.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(3))
    Image.composite(patch, big, mask).save(base, quality=92)
    small.unlink(missing_ok=True)


def build_geo(story: dict, out_dir: Path) -> dict:
    units = _units()
    wide = bool(story.get("wide"))
    cams = [_camera_box(line["focus"], units, wide=wide) for line in story["lines"]]
    everything = sorted({n for line in story["lines"] for n in
                         line["focus"] + list(line["fill"]) + line["labels"] + [i["at"] for i in line["icons"]]
                         + [x for a in line.get("arrows", []) for x in (a["from"], a["to"]) if x not in DIRECTIONS]})
    overview = _camera_box(everything, units, pad=0.35, wide=wide)
    if wide and overview[2] * WIDE_ZOOM * 1.05 > 2 * WORLD:
        # A 16:9 view of a story that spans the globe would be wider than the
        # world itself (dark bands past 180 degrees): show the whole width only.
        k = 2 * WORLD / (overview[2] * WIDE_ZOOM * 1.05)
        overview = (overview[0], overview[1], overview[2] * k, overview[3] * k)
    cams.insert(0, overview)
    # The video opens and closes on the overview zoomed out to 1/0.82 (MapStory
    # cameraAt), and every shot drifts ~4% (Ken Burns). No view may pass the
    # world's edge at 180 degrees: past it the imagery is black (North America
    # with Alaska went to -205 degrees).
    grow = [WIDE_ZOOM * 1.05] + [1.05] * (len(cams) - 1)
    cams = [_inside_world(c, g) for c, g in zip(cams, grow)]
    views = [(c[0], c[1], c[2] * g, c[3] * g) for c, g in zip(cams, grow)]
    # The basemap covers every view, plus a margin, but not past the world's edge.
    x0 = min(c[0] - c[2] / 2 for c in views)
    x1 = max(c[0] + c[2] / 2 for c in views)
    y0 = min(c[1] - c[3] / 2 for c in views)
    y1 = max(c[1] + c[3] / 2 for c in views)
    mx, my = (x1 - x0) * 0.04, (y1 - y0) * 0.04
    x0, x1 = max(-WORLD, x0 - mx), min(WORLD, x1 + mx)
    y0, y1 = max(-WORLD, y0 - my), min(WORLD, y1 + my)
    # A long video's close-ups are wider on screen (1920 px): a bigger image
    # keeps them sharp.
    scale = (6144 if wide else 4096) / max(x1 - x0, y1 - y0)
    bw, bh = round((x1 - x0) * scale), round((y1 - y0) * scale)
    params = urllib.parse.urlencode({
        "SERVICE": "WMS", "REQUEST": "GetMap", "VERSION": "1.3.0",
        "LAYERS": "BlueMarble_ShadedRelief_Bathymetry", "STYLES": "", "CRS": "EPSG:3857",
        "BBOX": f"{x0},{y0},{x1},{y1}", "WIDTH": bw, "HEIGHT": bh, "FORMAT": "image/jpeg"})
    base = out_dir / "basemap.jpg"
    urllib.request.urlretrieve(f"{GIBS}?{params}", base)
    _fill_blank(base, params)

    def px(p):
        return (p[0] - x0) * scale, (y1 - p[1]) * scale

    shapes = {}
    for name in everything:
        rings = _main_rings(units[name])
        parts, best = [], (0, None)
        for ring in rings:
            pts = [px(p) for p in ring]
            kept = [pts[0]]
            for p in pts[1:]:
                if abs(p[0] - kept[-1][0]) + abs(p[1] - kept[-1][1]) > 2.0:
                    kept.append(p)
            if len(kept) < 3:
                continue
            parts.append("M" + "L".join(f"{x:.1f} {y:.1f}" for x, y in kept) + "Z")
            area, centre = _area_centroid(kept)
            if area > best[0]:
                best = (area, centre)
        bx = _box([px(p) for ring in rings for p in ring])
        shapes[name] = {"d": "".join(parts), "label": [round(best[1][0], 1), round(best[1][1], 1)],
                        "size": round(max(bx[2] - bx[0], bx[3] - bx[1]), 1)}

    def cam(c):
        cx, cy = px((c[0], c[1]))
        return {"x": round(cx, 1), "y": round(cy, 1), "s": round(frame_size(wide)[0] / (c[2] * scale), 4)}

    return {"basemap": {"w": bw, "h": bh}, "shapes": shapes, "overview": cam(cams[0]),
            "cams": [cam(c) for c in cams[1:]]}


# ------------------------------------------------------------ icons + voice

def fetch_icons(story: dict, public: Path) -> None:
    (public / "icons").mkdir(parents=True, exist_ok=True)
    for line in story["lines"]:
        for icon in line["icons"]:
            name = icon["icon"]
            if name.startswith("flag:"):
                code = "-".join(f"{0x1F1E6 + ord(ch) - ord('a'):x}" for ch in name[5:7])
            else:
                code = ICONS[name]
            file = public / "icons" / f"{code}.svg"
            if not file.exists():
                request = urllib.request.Request(TWEMOJI.format(code), headers={"User-Agent": "StoryBotStudio/1.0"})
                with urllib.request.urlopen(request, timeout=30) as response:
                    file.write_bytes(response.read())
            icon["file"] = f"icons/{code}.svg"


CHAPTER_PAUSE = 1.2  # seconds of map and music before a long video's new chapter


def voice(story: dict, out_dir: Path, speaker: str = VOICE) -> Path:
    from .tts import generate_voice_with_marks
    from .visuals import ffmpeg_bin, ffprobe_bin

    gap = 0.18
    at = 0.6  # a breath of map before the first word
    parts = []
    for n, line in enumerate(story["lines"]):
        if line.get("chapter") and n:
            at += CHAPTER_PAUSE  # a beat for the chapter card and the camera move
        path, marks = generate_voice_with_marks(line["text"], out_dir / f"line_{n:02}.mp3", speaker, "+6%")
        length = float(subprocess.run([ffprobe_bin(), "-v", "error", "-show_entries", "format=duration",
                                       "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout)
        line["start"], line["end"] = round(at, 3), round(at + length, 3)
        line["words"] = [{"w": w, "t": round(at + t, 3)} for w, t, _d in marks] or [
            {"w": w, "t": round(at + i * length / max(1, len(line["text"].split())), 3)}
            for i, w in enumerate(line["text"].split())]
        parts.append((path, at))
        at += length + gap
    story["seconds"] = round(at + 1.6, 2)
    out = out_dir / "voice.wav"
    inputs, chains = [], []
    for i, (path, start) in enumerate(parts):
        inputs += ["-i", str(path)]
        chains.append(f"[{i}]adelay={int(start * 1000)}|{int(start * 1000)}[a{i}]")
    mix = "".join(f"[a{i}]" for i in range(len(parts)))
    subprocess.run([ffmpeg_bin(), "-y", "-v", "error", *inputs, "-filter_complex",
                    ";".join(chains) + f";{mix}amix=inputs={len(parts)}:normalize=0,apad=whole_dur={story['seconds']}[v]",
                    "-map", "[v]", "-ar", "44100", "-ac", "2", str(out)], check=True)
    return out


# ------------------------------------------------------------ render

def composition(wide: bool = False) -> str:
    """remotion/src/map: MapStory is the 1080x1920 Short, MapStoryWide the 1920x1080 long video."""
    return "MapStoryWide" if wide else "MapStory"


def render(story: dict, geo: dict, out_dir: Path, out: Path) -> Path:
    from .visuals import ffmpeg_bin

    out_dir = out_dir.resolve()  # remotion runs in its own folder
    wide = bool(story.get("wide"))
    props = {"title": story["title"], "seconds": story["seconds"], "lines": story["lines"],
             "colors": COLORS, **geo}
    if wide:
        props["wide"] = True
    props_file = out_dir / "props.json"
    props_file.write_text(json.dumps(props), encoding="utf-8")
    silent = out_dir / "map_silent.mp4"
    extra, timeout = [], 3600
    if wide:
        # ~16,000 frames: one browser tab per CPU (Remotion's default is half),
        # a faster x264 preset (the encode runs beside the tabs) and a sane
        # bitrate for a 9-minute file. Same composition code as the Short.
        extra = [f"--concurrency={max(1, os.cpu_count() or 2)}", "--x264-preset=veryfast", "--crf=20"]
        timeout = 2 * 3600
    started = time.time()
    subprocess.run([shutil.which("npx"), "remotion", "render", "src/map/index.ts", composition(wide), str(silent),
                    f"--props={props_file}", f"--public-dir={out_dir / 'public'}", "--log=error", *extra],
                   cwd=REMOTION_DIR, check=True, timeout=timeout)
    if wide:
        print(f"[map] rendered {story['seconds'] / 60:.1f} min in {(time.time() - started) / 60:.1f} min")
    return mix_audio(silent, out_dir / "voice.wav", story["seconds"], out, out_dir)


MUSIC_DIR = settings.root / "data" / "music" / "history"   # Kevin MacLeod, CC BY 4.0


def mix_audio(silent: Path, voice_file: Path, seconds: float, out: Path, out_dir: Path) -> Path:
    """Voice over a strong historical score. The music is loud between and
    under the lines, and ducks (sidechain) whenever the narrator speaks, so the
    words stay clear."""
    from .visuals import ffmpeg_bin

    tracks = sorted(MUSIC_DIR.glob("*.mp3")) or sorted((MUSIC_DIR.parent / "epic").glob("*.mp3"))
    cmd = [ffmpeg_bin(), "-y", "-v", "error", "-i", str(silent), "-i", str(voice_file)]
    if tracks:
        track = random.choice(tracks)
        # These scores open softly; start where the drums and brass are in.
        cmd += ["-ss", "12", "-stream_loop", "-1", "-i", str(track), "-filter_complex",
                f"[1]apad,atrim=0:{seconds},asplit=2[v][key];"
                f"[2]atrim=0:{seconds},volume=0.38,afade=t=in:d=0.3,"
                f"afade=t=out:st={seconds - 1.6}:d=1.6[m];"
                "[m][key]sidechaincompress=threshold=0.04:ratio=6:attack=15:release=350[duck];"
                "[v][duck]amix=inputs=2:normalize=0,alimiter=limit=0.95[a]",
                "-map", "0:v", "-map", "[a]"]
        from .music import _credit_track

        _credit_track(track, out_dir)  # "Music: ..." in the description's credits
    else:
        cmd += ["-map", "0:v", "-map", "1:a"]
    cmd += ["-t", str(seconds), "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", str(out)]
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(cmd, check=True)
    return out


def make(topic: str, out: Path, work: Path | None = None, long_form: bool = False) -> Path:
    work = work or settings.root / "runs" / ("map_long_test" if long_form else "map_test")
    public = work / "public"
    public.mkdir(parents=True, exist_ok=True)
    story_file = work / "story.json"
    if story_file.exists():
        story = json.loads(story_file.read_text(encoding="utf-8"))
    else:
        story = plan(topic, source=find_source(topic, True), long_form=True) if long_form else plan(topic)
        story_file.write_text(json.dumps(story, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"[map] plan: {len(story['lines'])} lines, saved {story_file}")
    geo = build_geo(story, work)
    shutil.copy2(work / "basemap.jpg", public / "basemap.jpg")
    font = REMOTION_DIR / "public" / "ArchivoBlack-Regular.ttf"
    shutil.copy2(font, public / font.name)
    fetch_icons(story, public)
    voice(story, work)
    print(f"[map] voice {story['seconds']} s; rendering")
    return render(story, geo, work, out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("topic")
    parser.add_argument("--out", required=True)
    parser.add_argument("--work", default="")
    parser.add_argument("--long", action="store_true", help="an 8-10 minute 16:9 documentary")
    args = parser.parse_args()
    print(make(args.topic, Path(args.out), Path(args.work) if args.work else None, args.long))


# ------------------------------------------------------------ daily pipeline

def is_map_channel(channel) -> bool:
    return getattr(channel, "visuals", "") == "map"


def _credit(run_dir: Path, name: str, title: str, creator: str, licence: str, url: str) -> None:
    gen = run_dir / "gen"
    gen.mkdir(parents=True, exist_ok=True)
    (gen / f"{name}.wikimedia.json").write_text(json.dumps(
        {"title": title, "creator": creator, "license": licence, "source_page": url}), encoding="utf-8")


def find_source(topic: str, long_form: bool = False):
    """The Wikipedia article this topic is about. The script model names the
    exact article first ("War Plan Red" for "America's secret plan to invade
    Canada"); a plain search on the title's words found unrelated pages.
    `long_form`: a long video needs (and is sent) a longer article."""
    from .genre_topics import _script_json
    from .verified_facts import fetch_article, search_article

    try:
        raw = _script_json(
            "Name the English Wikipedia articles that best cover this history video topic, best first.\n"
            f"Topic: {topic}\n"
            'Return ONLY JSON: {"articles": ["exact article title", "..."]} (1-3 titles).')
        for title in raw.get("articles") or []:
            try:
                return fetch_article(str(title), long_form)
            except Exception:
                continue
    except Exception as exc:
        print(f"[map] article names unavailable ({exc}); searching")
    return search_article(topic, long_form)


def _record_source(channel, key: str, url: str, title: str) -> None:
    """Save the article on the script's bank row, where verified_facts.source_url
    (the description's Source line and Video QA) looks for it."""
    for path in (channel.custom_lessons_path, channel.lessons_path):
        if not path or not Path(path).exists():
            continue
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
        if key in rows:
            rows[key]["source_url"], rows[key]["source_title"] = url, title
            Path(path).write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
            return


def build_for_pipeline(lesson, channel, run_dir: Path, content_type: str = "short"):
    """The map channel's video for pipeline.run_pipeline. The chosen lesson's
    topic is told again as a map story, and the lesson is rebuilt from that
    story, so the title, description, subtitles and QA match what is said.
    content_type "long": an 8-10 minute 1920x1080 documentary in chapters
    (plan_long, MapStoryWide); "short": the vertical Short.
    Returns (lesson, video_path, voice_path, line_audio_paths)."""
    long_form = content_type == "long"
    from .models import Lesson, Scene
    from .visuals import ffmpeg_bin

    run_dir = Path(run_dir).resolve()
    public = run_dir / "public"
    public.mkdir(parents=True, exist_ok=True)
    story_file = run_dir / "story.json"
    if story_file.exists():
        story = json.loads(story_file.read_text(encoding="utf-8"))
    else:
        # History needs a source: the script is written from a Wikipedia article
        # and Video QA checks every date and name against it (as on Pastveil).
        article = find_source(lesson.title, long_form)
        topic = lesson.title
        notes = run_dir / "qa_notes.txt"
        if notes.is_file():
            # The last map script for this video failed its checks (pipeline._remake_plan).
            topic += (chr(10) + "The last script on this topic failed these checks; fix every one: "
                      + notes.read_text(encoding="utf-8")[:1500])
        story = plan(topic, channel, article, long_form=long_form)
        try:
            # Fact check against Wikipedia and repeated/filler lines (script_review.py).
            from .script_review import review_map_story

            story = review_map_story(story, channel, long_form=long_form, source=article,
                                     topic_key=lesson.topic_key)
        except Exception as exc:
            print(f"[script_review] map review skipped: {exc}")
        story["source_url"], story["source_title"] = article.url, article.title
        # The queued topic's title is the one that was checked and chosen; the
        # planner's own retitle once turned "Invade Canada" into "Invest Canada".
        # It still has to name the video's place or event and make no claim the
        # article does not support ("The Frozen Breakaway", "Rome ... Without a
        # Single Drop of Blood"); title_check.py rewrites it when it does not.
        story["title"] = lesson.title
        try:
            from .genre_topics import _script_json
            from .title_check import fix_title, years_out_of_order

            said = [str(row.get("text") or "") for row in story.get("lines") or []]
            fixed, issues = fix_title(lesson.title, article.title, article.text, said, ask=_script_json)
            if issues:
                print(f"[title check] {lesson.title!r} -> {fixed!r}: {'; '.join(issues)}")
                story["title"] = fixed
                story["title_check"] = {"original": lesson.title, "issues": issues}
            if years_out_of_order(said) > 1:
                story.setdefault("title_check", {})["timeline"] = "the narration's years jump backwards"
            from .title_check import unsupported_claims

            claims = {line: found for line in said if (found := unsupported_claims(line, article.text))}
            if claims:  # reported only; script_review's Wikipedia check is the narration gate
                story.setdefault("title_check", {})["narration_claims"] = claims
                print(f"[title check] narration claims the source does not back: {claims}")
        except Exception as exc:
            print(f"[title check] skipped: {exc}")
        story_file.write_text(json.dumps(story, indent=1, ensure_ascii=False), encoding="utf-8")
    if story.get("source_url"):
        _record_source(channel, lesson.topic_key, story["source_url"], story.get("source_title", ""))
    video = run_dir / "video.mp4"
    if not (video.exists() and video.stat().st_size > 100_000 and "seconds" in story):
        geo = build_geo(story, run_dir)
        shutil.copy2(run_dir / "basemap.jpg", public / "basemap.jpg")
        font = REMOTION_DIR / "public" / "ArchivoBlack-Regular.ttf"
        shutil.copy2(font, public / font.name)
        fetch_icons(story, public)
        voice(story, run_dir, str(getattr(channel, "voice", "") or VOICE))
        story_file.write_text(json.dumps(story, indent=1, ensure_ascii=False), encoding="utf-8")
        render(story, geo, run_dir, video)
        try:  # LIKE / SHARE / SUBSCRIBE / COMMENT on every video (owner, 2026-12-03)
            from .video import add_end_card

            add_end_card(video, run_dir, "long" if content_type == "long" else "short")
        except Exception as exc:
            print(f"[map] end buttons left out: {exc}")
    key = lesson.topic_key
    scenes = [Scene(label=f"Part {n}", line=line["text"], image=f"assets/generated/{key}_{n:02}.jpg",
                    image_prompt=f"{line['text']}, {getattr(channel, 'image_style', '')}")
              for n, line in enumerate(story["lines"], start=1)]
    new = Lesson(topic_key=key, title=str(story.get("title") or lesson.title), category=lesson.category,
                 intro="", outro="", scenes=scenes)
    # The thumbnail starts from the video's own frame two thirds in, where
    # most of the map is coloured.
    gen = run_dir / "gen"
    gen.mkdir(parents=True, exist_ok=True)
    frame = gen / f"{Path(scenes[0].image).stem}_fresh_1.jpg"
    subprocess.run([ffmpeg_bin(), "-y", "-v", "error", "-ss", f"{story['seconds'] * 0.66:.2f}", "-i", str(video),
                    "-frames:v", "1", "-q:v", "2", str(frame)], check=False)
    _credit(run_dir, "map_imagery", "Satellite imagery: NASA Blue Marble", "NASA Earth Observatory / GIBS",
            "public domain", "https://earthdata.nasa.gov/gibs")
    _credit(run_dir, "map_borders", "Borders: Natural Earth", "naturalearthdata.com", "public domain",
            "https://www.naturalearthdata.com")
    _credit(run_dir, "map_icons", "Icons: Twemoji", "Twitter, Inc. and contributors", "CC BY 4.0",
            "https://github.com/twitter/twemoji")
    return new, video, run_dir / "voice.wav", sorted(run_dir.glob("line_*.mp3"))
