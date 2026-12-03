"""Chronovanta's thumbnail: "Future Science Editorial".

Graphite, ivory and one orange; a clean editorial headline with the year or
key word on an orange slanted bar; one photorealistic future-technology visual;
restrained blueprint grid and IBM-Plex-Mono annotations. Long videos get a
1280x720 card (headline left, visual right), Shorts a 1080x1920 card (brand
on top, headline, visual below).

    channels.json: "thumbnail_style": "future"

A logo of your own (a PNG with real transparency) at data/brand/<channel id>_logo.png
replaces the drawn monogram.
"""
from __future__ import annotations

import math
import random
import re
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .config import settings

GRAPHITE = (17, 19, 24)
IVORY = (244, 242, 237)
ORANGE = (255, 106, 0)
STEEL = (142, 149, 156)
ICE = (217, 228, 232)

FONTS = settings.root / "fonts"

# Sizes measured from the hand-made examples in data/brand/chronovanta/examples
# (scaled to these canvases): a heavy, wide italic headline that fills about
# 40% of a long card's width, and a big italic number on an orange bar about
# 200 px tall. Exact values from the designer can simply replace these.
SPEC = {
    "long": {   # 1280 x 720
        "brand_x": 34, "brand_y": 26, "brand_scale": 1.2,
        "left": 46, "top_y": 150, "shear": 0.2,
        "top_font": "archivo", "top_weight": "", "top_size": 150, "top_max_w": 500, "top_gap": 1.0,
        "big_font": "archivo", "big_size": 190, "big_max_w": 470,
        "bar_min_w": 560, "bar_slant": 34, "bar_pad": 26,
        "sub_gap": 34, "sub_size": 31, "sub_weight": "Bold", "sub_upper": True, "sub_max_w": 470,
    },
    "short": {  # 1080 x 1920
        "brand_y": 270, "brand_scale": 1.55,   # inside the 2:3 area YouTube shows
        "top_y": 440, "shear": 0.2,
        "top_font": "archivo", "top_weight": "", "top_size": 240, "top_max_w": 920, "top_gap": 1.0,
        "big_font": "archivo", "big_size": 360, "big_max_w": 760,
        "bar_min_w": 940, "bar_slant": 50, "bar_pad": 70,
    },
}


def _font(name: str, size: int, weight: str = "") -> ImageFont.FreeTypeFont:
    files = {
        "grotesk": "SpaceGrotesk-Variable.ttf", "sora": "Sora-Variable.ttf",
        "mono": "IBMPlexMono-Medium.ttf", "anton": "Anton-Regular.ttf", "archivo": "ArchivoBlack-Regular.ttf",
    }
    font = ImageFont.truetype(str(FONTS / files[name]), size)
    if weight:
        try:
            font.set_variation_by_name(weight)
        except Exception:
            pass
    return font


# ------------------------------------------------------------------ the plan

def plan_for(title: str, guide: str = "", vertical: bool = False) -> dict:
    """Headline words, labels and the visual, written by the AI writer from the title.

    `guide` is the channel's saved style guide (brand.style_text): its concepts
    and rules steer the headline and the picture."""
    from .genre_topics import _script_json

    guide_text = f"The channel's thumbnail style guide (follow it):\n{guide[:3000]}\n\n" if guide else ""
    plan = _script_json(
        guide_text
        + "Write the text for a premium future-science YouTube thumbnail.\n"
        f"Video title: {title}\n"
        'Return ONLY JSON: {"top": str, "big": str, "sub": str, "labels": [str], "visual": str}.\n'
        + ("- This is a tall Short card: big must be AT MOST 6 characters (a year, a number or one short "
           "word, e.g. \"2050?\", \"150\", \"AI?\"); put the longer words in top.\n" if vertical else "")
        + "- top + big together are 2 to 5 words, the headline. big is the ONE thing to shout: the year "
        "or number when the title has one (\"2050\", \"150\"), else the single key word (max 10 letters). "
        "top is the words before it (e.g. top \"LIFE IN\", big \"2050\"; top \"HUMAN\", big \"2.0\"; "
        "top \"ROBOTS\", big \"EVERYWHERE?\"). Keep a question mark when the title is a question.\n"
        "- sub: 4 to 7 words, a calm supporting line; wrap the 1 to 3 key words in *stars* "
        "(e.g. \"A science-based look at *our future*\").\n"
        "- labels: 0 to 4 short scientific labels (1-2 words each) that the video really covers, "
        "e.g. [\"AI\", \"CLEAN ENERGY\"]. Empty list if none fit.\n"
        "- visual: one sentence for a photorealistic image: ONE realistic advanced-technology subject "
        "or future scene for this topic, real materials, cinematic studio lighting, strong perspective. "
        "No text, no logos, no close-up faces.\n"
        "Never claim more than the title does; a future thing is a possibility, not a fact."
    )
    top = re.sub(r"\s+", " ", str(plan.get("top") or "")).strip().upper()[:28]
    big = re.sub(r"\s+", " ", str(plan.get("big") or "")).strip().upper()[:12]
    if not big:
        words = title.upper().split()
        top, big = " ".join(words[:-1])[:28], (words[-1] if words else "FUTURE")[:12]
    # A label too long for the panel is left out, never cut mid-word.
    labels = [re.sub(r"\s+", " ", str(x)).strip().upper() for x in (plan.get("labels") or [])]
    labels = [x for x in labels if len(x) <= 16][:4]
    return {
        "top": top, "big": big,
        "sub": re.sub(r"\s+", " ", str(plan.get("sub") or "")).strip()[:60],
        "labels": [x for x in labels if x],
        "visual": str(plan.get("visual") or title).strip()[:400],
    }


# ------------------------------------------------------------------ the visual

_STYLE = ("premium future-science editorial photograph, photorealistic, authentic industrial materials, "
          "realistic studio and cinematic lighting, subtle shadows, cinematic depth, warm orange and cool "
          "steel tones, high detail. No text, no letters, no logos, no watermark, no neon-blue sci-fi glow, "
          "no cartoon, no fantasy spaceships, no distorted faces.")


def render_visual(visual: str, out: Path, vertical: bool, style: str = _STYLE,
                  placement: str = "", stock_fallback: str = "futuristic technology",
                  stock: bool = True) -> Path | None:
    """The photorealistic visual: Cloudflare FLUX, then Pollinations, else None.

    `style` and `placement` let another designed look (mystery_thumbnail.py)
    reuse the same image services with its own prompt."""
    placement = placement or (" Vertical 9:16 composition, subject in the lower two thirds."
                              if vertical else " 16:9 composition, subject on the right half.")
    prompt = f"{visual}. {style}{placement}"
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        from .thumbnails import cloudflare_thumbnail_ready

        if cloudflare_thumbnail_ready():
            from .image_assets import generate_cloudflare_image

            return generate_cloudflare_image(prompt, out, landscape=not vertical)
    except Exception as exc:
        print(f"[future-thumb] Cloudflare visual failed: {exc}")
    try:
        from .image_assets import pollinations_api_key, pollinations_key_spent, pollinations_model

        w, h = (768, 1344) if vertical else (1280, 720)
        params = urllib.parse.urlencode({"width": w, "height": h, "seed": random.randint(0, 999999),
                                         "model": pollinations_model(), "nologo": "true",
                                         "enhance": "true", "safe": "true"})
        for attempt in range(4):
            key = pollinations_api_key()
            if not key:
                print("[future-thumb] no Pollinations key (or its budget is used up); skipped")
                break
            base = "https://gen.pollinations.ai/image"
            headers = {"User-Agent": "story-bot-studio"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            try:
                request = urllib.request.Request(f"{base}/{urllib.parse.quote(prompt)}?{params}", headers=headers)
                with urllib.request.urlopen(request, timeout=120) as response:
                    data = response.read()
                if len(data) > 30_000:
                    out.write_bytes(data)
                    return out
            except Exception as exc:
                print(f"[future-thumb] Pollinations visual try {attempt + 1} failed: {exc}")
                pollinations_key_spent(exc)
    except Exception as exc:
        print(f"[future-thumb] Pollinations unavailable: {exc}")
    # Last resort: a real stock photo of the subject (free Pexels key), so a card
    # is never drawn without a picture when the AI image services are down.
    try:
        import json as _json

        from .thumbnails import pexels_api_key

        key = pexels_api_key() if stock else ""
        if key:
            words = [w for w in re.findall(r"[A-Za-z]+", visual.lower())
                     if len(w) > 3 and w not in {"photorealistic", "realistic", "cinematic", "lighting", "future",
                                                 "futuristic", "advanced", "technology", "scene", "with", "studio",
                                                 "materials", "perspective", "strong", "detail"}][:3]
            query = " ".join(words) or "future technology"
            for attempt_query in (query, stock_fallback):
                request = urllib.request.Request(
                    "https://api.pexels.com/v1/search?" + urllib.parse.urlencode(
                        {"query": attempt_query, "orientation": "portrait" if vertical else "landscape",
                         "per_page": 5, "size": "large"}),
                    headers={"Authorization": key, "User-Agent": "story-bot-studio"})
                with urllib.request.urlopen(request, timeout=30) as response:
                    photos = _json.loads(response.read()).get("photos") or []
                if photos:
                    src = photos[random.randrange(len(photos))]["src"]
                    url = src.get("portrait" if vertical else "landscape") or src.get("large2x") or src["original"]
                    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "story-bot-studio"}),
                                                timeout=60) as response:
                        out.write_bytes(response.read())
                    print(f"[future-thumb] AI images unavailable; Pexels photo for '{attempt_query}'")
                    return out
    except Exception as exc:
        print(f"[future-thumb] Pexels visual failed: {exc}")
    return None


# ------------------------------------------------------------------ drawing helpers

def _cover(image: Image.Image, w: int, h: int, focus_x: float = 0.5) -> Image.Image:
    scale = max(w / image.width, h / image.height)
    image = image.resize((math.ceil(image.width * scale), math.ceil(image.height * scale)), Image.LANCZOS)
    left = int((image.width - w) * focus_x)
    top = (image.height - h) // 2
    return image.crop((left, top, left + w, top + h))


def _grid(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], step: int, alpha: int) -> None:
    x0, y0, x1, y1 = box
    for x in range(x0, x1, step):
        draw.line([(x, y0), (x, y1)], fill=STEEL + (alpha,), width=1)
    for y in range(y0, y1, step):
        draw.line([(x0, y), (x1, y)], fill=STEEL + (alpha,), width=1)


def _text_w(font, text: str) -> int:
    box = font.getbbox(text)
    return box[2] - box[0]


def _fit(name: str, weight: str, text: str, max_w: int, hi: int, lo: int):
    size = hi
    while size > lo and _text_w(_font(name, size, weight), text) > max_w:
        size -= 3
    return _font(name, size, weight)


def _shadowed(canvas: Image.Image, xy, text: str, font, fill, shear: float = 0.0, blur: int = 6) -> None:
    """Text with a soft drop shadow; `shear` slants it like an italic."""
    w = _text_w(font, text) + 60
    h = font.size * 2
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).text((24, 10 + 4), text, font=font, fill=(0, 0, 0, 190))
    shadow = shadow.filter(ImageFilter.GaussianBlur(blur))
    layer.alpha_composite(shadow)
    d.text((20, 10), text, font=font, fill=fill)
    if shear:
        layer = layer.transform(layer.size, Image.AFFINE, (1, shear, -shear * h / 2, 0, 1, 0), Image.BICUBIC)
    canvas.alpha_composite(layer, (int(xy[0]) - 20, int(xy[1]) - 10))


def _bar(canvas: Image.Image, x: int, y: int, text: str, font, slant: int = 26, pad: int = 26,
         shear: float = 0.0, min_w: int = 0, max_w: int = 0) -> int:
    """The orange slanted bar with the big word in graphite; returns its height.

    `pad` sets the bar's height around the word; the side padding stays modest
    so a taller bar never pushes past `max_w`."""
    tb = font.getbbox(text)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    hpad = min(pad, 44)
    w, h = max(tw + hpad * 2 + slant + int(th * shear), min_w), th + pad * 1.3
    if max_w:
        w = min(w, max_w)
    layer = Image.new("RGBA", (int(w + 40), int(h + 40)), (0, 0, 0, 0))
    glow = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    poly = [(20 + slant, 20), (20 + w, 20), (20 + w - slant, 20 + h), (20, 20 + h)]
    ImageDraw.Draw(glow).polygon(poly, fill=ORANGE + (150,))
    layer.alpha_composite(glow.filter(ImageFilter.GaussianBlur(14)))
    # Light golden orange at the top to deep orange at the bottom, like the examples.
    shade = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(shade)
    top, bottom = (255, 150, 30), (240, 84, 0)
    for row in range(layer.size[1]):
        k = min(1.0, max(0.0, (row - 20) / max(h, 1)))
        sd.line([(0, row), (layer.size[0], row)],
                fill=tuple(int(top[i] + (bottom[i] - top[i]) * k) for i in range(3)) + (255,))
    mask = Image.new("L", layer.size, 0)
    ImageDraw.Draw(mask).polygon(poly, fill=255)
    layer.paste(shade, (0, 0), mask)
    # A thin bright edge along the top.
    ImageDraw.Draw(layer).line([poly[0], poly[1]], fill=(255, 200, 120, 200), width=max(2, int(h / 60)))
    # The word on its own layer, slanted like the examples' italic numbers.
    word = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    tx = 20 + (w - tw - int(th * shear)) / 2 + int(th * shear) / 2 - tb[0]
    ImageDraw.Draw(word).text((tx, 20 + (h - th) / 2 - tb[1]), text, font=font, fill=GRAPHITE + (255,))
    if shear:
        cy = 20 + h / 2
        word = word.transform(word.size, Image.AFFINE, (1, shear, -shear * cy, 0, 1, 0), Image.BICUBIC)
    layer.alpha_composite(word)
    canvas.alpha_composite(layer, (int(x) - 20, int(y) - 20))
    return int(h)


def _rich(canvas: Image.Image, x: int, y: int, text: str, font, center_w: int | None = None) -> None:
    """A line where *starred* words are orange."""
    parts = re.split(r"(\*[^*]+\*)", text)
    total = sum(_text_w(font, p.strip("*")) for p in parts if p)
    cx = x + (center_w - total) // 2 if center_w else x
    d = ImageDraw.Draw(canvas)
    for part in parts:
        if not part:
            continue
        word = part.strip("*")
        d.text((cx + 2, y + 3), word, font=font, fill=(0, 0, 0, 160))
        d.text((cx, y), word, font=font, fill=(ORANGE if part.startswith("*") else IVORY) + (255,))
        cx += _text_w(font, word)


def _monogram(size: int) -> Image.Image:
    """A white C inside a tilted orange orbit (stand-in for the logo file)."""
    s = size * 3
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = _font("grotesk", int(s * 0.95), "Bold")
    b = c.getbbox("C")
    d.text(((s - (b[2] - b[0])) / 2 - b[0], (s - (b[3] - b[1])) / 2 - b[1]), "C", font=c, fill=IVORY + (255,))
    ring = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(ring).ellipse((s * 0.02, s * 0.36, s * 0.98, s * 0.66), outline=ORANGE + (255,), width=int(s * 0.06))
    ring = ring.rotate(18, resample=Image.BICUBIC)
    # The orbit passes behind the C on its upper half: cut it where the letter is.
    back = ring.copy()
    back.putalpha(Image.eval(back.getchannel("A"), lambda a: a))
    img.alpha_composite(ring)
    return img.resize((size, size), Image.LANCZOS)


def _brand(canvas: Image.Image, channel, x: int, y: int, scale: float, center_w: int | None = None) -> None:
    name = str(getattr(channel, "brand", "") or getattr(channel, "name", "") or "CHRONOVANTA").upper()
    from .brand import logo as brand_logo

    logo_file = brand_logo(str(getattr(channel, "id", "") or "_"))
    if logo_file is not None:
        logo = Image.open(logo_file).convert("RGBA")
        h = int(64 * scale)
        logo = logo.resize((int(logo.width * h / logo.height), h), Image.LANCZOS)
        lx = x + (center_w - logo.width) // 2 if center_w else x
        canvas.alpha_composite(logo, (lx, y))
        return
    mark = _monogram(int(62 * scale))
    title = _font("grotesk", int(34 * scale), "Bold")
    tag = _font("mono", int(12.5 * scale))
    tagline = "EXPLORING TOMORROW, THROUGH SCIENCE."
    text_w = max(_text_w(title, name + "™"), _text_w(tag, tagline))
    total = mark.width + int(18 * scale) + text_w
    bx = x + (center_w - total) // 2 if center_w else x
    canvas.alpha_composite(mark, (bx, y))
    d = ImageDraw.Draw(canvas)
    lx = bx + mark.width + int(9 * scale)
    d.line([(lx, y + int(6 * scale)), (lx, y + mark.height - int(6 * scale))], fill=ORANGE + (255,), width=max(2, int(2 * scale)))
    tx = lx + int(10 * scale)
    d.text((tx, y + int(4 * scale)), name, font=title, fill=IVORY + (255,))
    d.text((tx + _text_w(title, name) + 3, y + int(2 * scale)), "™", font=_font("grotesk", int(13 * scale), "Bold"),
           fill=IVORY + (255,))
    d.text((tx + 2, y + int(44 * scale)), tagline, font=tag, fill=ICE + (230,))
    d.line([(tx + 2, y + int(64 * scale)), (tx + _text_w(tag, tagline), y + int(64 * scale))],
           fill=ORANGE + (255,), width=max(2, int(2 * scale)))


def _labels_panel(canvas: Image.Image, labels: list[str], right: int, top: int, scale: float) -> None:
    if not labels:
        return
    font = _font("sora", int(17 * scale), "ExtraBold")
    row = int(52 * scale)
    w = max(_text_w(font, x) for x in labels) + int(64 * scale)
    h = row * len(labels) + int(22 * scale)
    x0 = right - w
    panel = Image.new("RGBA", (w, h), (17, 19, 24, 150))
    pd = ImageDraw.Draw(panel)
    pd.rounded_rectangle((0, 0, w - 1, h - 1), radius=int(12 * scale), outline=ICE + (120,), width=2)
    for i, label in enumerate(labels):
        cy = int(11 * scale) + i * row + row // 2
        pd.rectangle((int(16 * scale), cy - int(9 * scale), int(22 * scale), cy + int(9 * scale)), fill=ORANGE + (255,))
        pd.text((int(36 * scale), cy - font.size // 2 - 2), label, font=font, fill=IVORY + (255,))
        if i < len(labels) - 1:
            pd.line([(int(14 * scale), cy + row // 2), (w - int(14 * scale), cy + row // 2)], fill=ICE + (50,), width=1)
    canvas.alpha_composite(panel, (x0, top))


def _annotation(canvas: Image.Image, x: int, y: int, text: str, scale: float) -> None:
    ImageDraw.Draw(canvas).text((x, y), text, font=_font("mono", int(13 * scale)), fill=STEEL + (210,))


# ------------------------------------------------------------------ the cards

def compose_long(plan: dict, visual: Path | None, out: Path, channel, spec: dict | None = None) -> Path:
    W, H = 1280, 720
    canvas = Image.new("RGBA", (W, H), GRAPHITE + (255,))
    if visual and Path(visual).is_file():
        art = _cover(Image.open(visual).convert("RGB"), 860, H, 0.5).convert("RGBA")
        mask = Image.new("L", (860, H), 255)
        md = ImageDraw.Draw(mask)
        for x in range(320):
            md.line([(x, 0), (x, H)], fill=int(255 * (x / 320) ** 1.6))
        art.putalpha(mask)
        canvas.alpha_composite(art, (W - 860, 0))
    over = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(over)
    _grid(od, (0, 0, 620, H), 40, 22)
    for y in range(H - 140, H):  # a darker floor so the subline reads
        od.line([(0, y), (W, y)], fill=GRAPHITE + (int(150 * (y - (H - 140)) / 140),))
    canvas.alpha_composite(over)

    s = spec or SPEC["long"]
    _brand(canvas, channel, s["brand_x"], s["brand_y"], s["brand_scale"])
    left = s["left"]
    y = s["top_y"]
    if plan["top"]:
        top = _fit(s["top_font"], s["top_weight"], plan["top"], s["top_max_w"], s["top_size"], 70)
        _shadowed(canvas, (left, y), plan["top"], top, IVORY + (255,), shear=s["shear"])
        y += int(top.size * s["top_gap"])
    big = _fit(s["big_font"], "", plan["big"], s["big_max_w"], s["big_size"], 90)
    y += _bar(canvas, left - 10, y, plan["big"], big, slant=s["bar_slant"], pad=s["bar_pad"],
              shear=s["shear"], min_w=s["bar_min_w"]) + s["sub_gap"]
    if plan["sub"]:
        sub = _font("sora", s["sub_size"], s["sub_weight"])
        text = plan["sub"].upper() if s["sub_upper"] else plan["sub"]
        words, lines, line = text.split(), [], ""
        for word in words:
            trial = (line + " " + word).strip()
            if _text_w(sub, trial.replace("*", "")) > s["sub_max_w"] and line:
                lines.append(line)
                line = word
            else:
                line = trial
        lines.append(line)
        lines = _carry_stars(lines)[:2]
        d = ImageDraw.Draw(canvas)
        d.line([(left + 14, y), (left, y + int(sub.size * 1.2 * len(lines)))], fill=ORANGE + (255,), width=5)
        for i, line_text in enumerate(lines):
            _rich(canvas, left + 30, y + i * int(sub.size * 1.2), line_text, sub)
    _labels_panel(canvas, plan["labels"], W - 30, 200, 1.0)
    _annotation(canvas, left, H - 36, "FIG. 01 — CONCEPTUAL RECONSTRUCTION", 1.0)
    ImageDraw.Draw(canvas).line([(0, H - 4), (W, H - 4)], fill=ORANGE + (255,), width=4)
    return _save(canvas, out)


def compose_short(plan: dict, visual: Path | None, out: Path, channel, spec: dict | None = None) -> Path:
    W, H = 1080, 1920
    canvas = Image.new("RGBA", (W, H), GRAPHITE + (255,))
    art_top = 940
    if visual and Path(visual).is_file():
        art = _cover(Image.open(visual).convert("RGB"), W, H - art_top + 260, 0.5).convert("RGBA")
        mask = Image.new("L", art.size, 255)
        md = ImageDraw.Draw(mask)
        for y in range(380):
            md.line([(0, y), (W, y)], fill=int(255 * (y / 380) ** 1.5))
        art.putalpha(mask)
        canvas.alpha_composite(art, (0, art_top - 260))
    over = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    _grid(ImageDraw.Draw(over), (0, 0, W, art_top), 54, 20)
    canvas.alpha_composite(over)

    s = spec or SPEC["short"]
    _brand(canvas, channel, 0, s["brand_y"], s["brand_scale"], center_w=W)
    y = s["top_y"]
    if plan["top"]:
        lines = [plan["top"]]
        top = _fit(s["top_font"], s["top_weight"], plan["top"], s["top_max_w"], s["top_size"], 90)
        words = plan["top"].split()
        if len(words) >= 2 and top.size < s["top_size"] * 0.8:
            # A long line shrinks the letters; two lines keep them big like the examples.
            cut = min(range(1, len(words)), key=lambda i: abs(len(" ".join(words[:i])) - len(" ".join(words[i:]))))
            lines = [" ".join(words[:cut]), " ".join(words[cut:])]
            longest = max(lines, key=lambda line: _text_w(_font(s["top_font"], 100, s["top_weight"]), line))
            top = _fit(s["top_font"], s["top_weight"], longest, s["top_max_w"], int(s["top_size"] * 0.9), 90)
        for line in lines:
            tx = (W - _text_w(top, line)) // 2
            _shadowed(canvas, (tx, y), line, top, IVORY + (255,), shear=s["shear"], blur=8)
            y += int(top.size * (s["top_gap"] if len(lines) == 1 else 0.98))
    # The bar always stays inside the card, 40 px from each side.
    room = W - 80
    hpad = min(s["bar_pad"], 44)
    big = _fit(s["big_font"], "", plan["big"], min(s["big_max_w"], room - hpad * 2 - s["bar_slant"] - 60),
               s["big_size"], 120)
    tb = big.getbbox(plan["big"])
    bar_w = min(max((tb[2] - tb[0]) + hpad * 2 + s["bar_slant"] + int((tb[3] - tb[1]) * s["shear"]),
                    s["bar_min_w"]), room)
    _bar(canvas, (W - bar_w) // 2, y, plan["big"], big, slant=s["bar_slant"], pad=s["bar_pad"],
         shear=s["shear"], min_w=bar_w, max_w=room)
    floor = Image.new("RGBA", (W, 220), (0, 0, 0, 0))
    fd = ImageDraw.Draw(floor)
    for y in range(220):
        fd.line([(0, y), (W, y)], fill=GRAPHITE + (int(220 * (y / 220) ** 1.4),))
    canvas.alpha_composite(floor, (0, H - 220))
    # (No annotation at the bottom: that strip is cut off in YouTube's Shorts lists.)
    ImageDraw.Draw(canvas).line([(0, H - 6), (W, H - 6)], fill=ORANGE + (255,), width=6)
    return _save(canvas, out)


def _carry_stars(lines: list[str]) -> list[str]:
    """Keep *highlight* pairs closed per line after wrapping."""
    fixed, open_ = [], False
    for line in lines:
        text = ("*" if open_ else "") + line
        if text.count("*") % 2:
            text += "*"
            open_ = True
        else:
            open_ = False
        fixed.append(text)
    return fixed


def _save(canvas: Image.Image, out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, "JPEG", quality=92, optimize=True)
    return out


_FILLER = {"could", "would", "will", "can", "what", "how", "why", "when", "is", "are", "does", "do", "the",
           "a", "an", "of", "in", "by", "to", "for", "and", "our", "we", "really", "ever", "be",
           "look", "like", "get", "make", "become", "need"}


def fallback_plan(title: str, vertical: bool = False) -> dict:
    """A headline taken straight from the title, for when no AI writer answers."""
    clean = re.sub(r"\s*[|:–—-]\s.*$", "", title).strip()
    question = clean.endswith("?")
    words = re.findall(r"[A-Za-z0-9.']+", clean)
    year = next((w for w in words if re.fullmatch(r"(19|20|21)\d\d", w)), "")
    keep = [w for w in words if w.lower() not in _FILLER and w != year]
    if year:
        big = year + ("?" if question else "")
        top = " ".join(keep[:2 if vertical else 3])
    else:
        limit = 6 if vertical else 10
        pick = next((w for w in reversed(keep) if len(w) <= limit), keep[-1][:limit] if keep else "FUTURE")
        big = pick + ("?" if question else "")
        top = " ".join(w for w in keep if w != pick)[:24].rsplit(" ", 1)[0] if len(keep) > 1 else ""
    return {"top": top.upper()[:28], "big": big.upper()[:12],
            "sub": "A science-based look at *what comes next*", "labels": [],
            "visual": f"{clean}, photorealistic future technology scene"}


def compose_for_lesson(lesson, out: Path, channel, content_type: str = "long",
                       plan: dict | None = None, visual: Path | None = None) -> Path:
    """The whole card for one video: plan, visual, layout."""
    vertical = content_type == "short"
    if plan is None:
        from .brand import style_text

        try:
            plan = plan_for(lesson.title, style_text(str(getattr(channel, "id", "") or "_")), vertical)
        except Exception as exc:
            # The AI writers can all be down at once (it happened: Gemini 503,
            # Groq 403). The card keeps the channel's look anyway.
            print(f"[future-thumb] headline writer unavailable ({str(exc)[:120]}); headline from the title")
            plan = fallback_plan(lesson.title, vertical)
    if visual is None:
        visual = render_visual(plan["visual"], out.with_name("thumbnail_visual.jpg"), vertical)
    if visual is None:
        from .thumbnail_check import ThumbnailNotReady

        raise ThumbnailNotReady("no picture could be made (the image services are out of quota or down); the video waits and its thumbnail is made again on a later run")
    compose = compose_short if vertical else compose_long
    kind = "short" if vertical else "long"
    _compose_checked(compose, plan, visual, out, channel, kind)
    # An AI headline can stay off-style after every size correction (a video
    # waited 5 days on that); the headline taken from the title usually fits, so
    # try it on the same picture and keep whichever card scores better.
    import json
    import shutil

    style_file = out.with_suffix(".style.json")
    try:
        first = json.loads(style_file.read_text(encoding="utf-8"))
    except Exception:
        first = {}
    simple = fallback_plan(lesson.title, vertical)
    if first.get("ok") is False and {plan.get("top"), plan.get("big")} != {simple["top"], simple["big"]}:
        print("[future-thumb] AI headline is off-style; trying the headline from the title")
        alt = out.with_name(out.stem + "_title" + out.suffix)
        _compose_checked(compose, simple, visual, alt, channel, kind)
        alt_style = alt.with_suffix(".style.json")
        try:
            second = json.loads(alt_style.read_text(encoding="utf-8"))
        except Exception:
            second = {}
        if second.get("ok") or (second.get("score") or 0) > (first.get("score") or 0):
            shutil.copyfile(alt, out)
            shutil.copyfile(alt_style, style_file)
        alt.unlink(missing_ok=True)
        alt_style.unlink(missing_ok=True)
    return out


def _compose_checked(compose, plan, visual, out: Path, channel, kind: str) -> Path:
    """Draw, measure against the channel's examples (style_match), correct the sizes, redraw.

    Up to two corrections; the best-scoring card is kept and its check is saved
    next to it (<card>.style.json) for the dashboard."""
    import copy
    import json
    import shutil

    from .style_match import compare

    spec = copy.deepcopy(SPEC[kind])
    channel_id = str(getattr(channel, "id", "") or "_")
    best_score, best_check = -1, None
    trial = out.with_name(out.stem + "_try" + out.suffix)
    for attempt in range(3):
        compose(plan, visual, trial, channel, spec)
        check = compare(trial, channel_id)
        score = 100 if check["score"] is None else check["score"]
        print(f"[future-thumb] style check {kind} try {attempt + 1}: score {check['score']} "
              f"{'; '.join(check['issues']) or 'matches the examples'}")
        if score > best_score:
            best_score, best_check = score, check
            shutil.copyfile(trial, out)
        if check["ok"]:
            break
        r = check["ratios"]
        # Text area grows with the square of the font size; bars grow linearly.
        if check["issues"] and any("edge" in issue for issue in check["issues"]):
            # Pull everything back inside the margins first.
            spec["bar_min_w"] = int(spec["bar_min_w"] * 0.9)
            spec["top_max_w"] = int(spec["top_max_w"] * 0.92)
            spec["big_max_w"] = int(spec["big_max_w"] * 0.92)
            continue
        if r.get("headline"):
            grow = max(0.75, min(1.35, (1 / r["headline"]) ** 0.5))
            spec["top_size"] = int(spec["top_size"] * grow)
            spec["top_max_w"] = int(min(spec["top_max_w"] * grow, 940 if kind == "short" else 560))
        if r.get("bar_h"):
            grow = max(0.7, min(1.5, 1 / r["bar_h"]))
            spec["big_size"] = int(spec["big_size"] * grow ** 0.6)
            spec["bar_pad"] = int(spec["bar_pad"] * grow)
            spec["big_max_w"] = min(spec["big_max_w"], 860 if kind == "short" else 480)
        if r.get("bar_w"):
            grow = max(0.7, min(1.4, 1 / r["bar_w"]))
            spec["bar_min_w"] = int(min(spec["bar_min_w"] * grow, 960 if kind == "short" else 600))
    trial.unlink(missing_ok=True)
    out.with_suffix(".style.json").write_text(json.dumps(best_check or {}, indent=2), encoding="utf-8")
    return out
