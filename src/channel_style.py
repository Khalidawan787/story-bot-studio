"""Each channel's own editing style, so no two channels look like one template.

A channel picks a preset with "edit_style" in channels.json, and may override
any single value with "edit_style_overrides": {...}. Without one, the preset
follows the channel's genre. The preset sets:

    captions     font (one of fonts/, OFL), size, colours, upper case or not, words per line, height
    transitions  the crossfades used between scenes
    punch        how hard the punch-in zoom is (0 = none)
    callout      label colours
    grade        a colour look for the whole video (ffmpeg filters)
    voice        speaking rate and pitch (the voice itself is "voice")
"""
from __future__ import annotations

# ASS colours are &HAABBGGRR. Callout colours are ffmpeg colours (0xRRGGBB).
PRESETS: dict[str, dict] = {
    "bold_pop": {
        "font": "Archivo Black", "size": 1.0, "upper": False, "words": 4, "height": 0.25,
        "sung": "&H0000E5FF", "unsung": "&H00FFFFFF", "key_sung": "&H003C8CFF", "key_unsung": "&H0000E5FF",
        "transitions": ["zoomin", "hblur", "slideup", "fade", "smoothleft", "pixelize"],
        "punch": 0.12, "callout_bg": "0xFFC400", "callout_fg": "black",
        "grade": "eq=saturation=1.12:contrast=1.04", "rate": "+4%", "pitch": "+0Hz",
    },
    "documentary": {
        "font": "DM Serif Display", "size": 0.9, "upper": False, "words": 6, "height": 0.16,
        "sung": "&H0080D8FF", "unsung": "&H00F0F0F0", "key_sung": "&H004FB8F2", "key_unsung": "&H0080D8FF",
        "transitions": ["fade", "dissolve", "fadeblack", "smoothright"],
        "punch": 0.05, "callout_bg": "0x111111", "callout_fg": "0xF2D27A",
        "grade": "eq=saturation=0.92:contrast=1.06,colorbalance=rs=0.04:bs=-0.04", "rate": "-3%", "pitch": "-2Hz",
    },
    "mystery": {
        "font": "Anton", "size": 0.95, "upper": True, "words": 3, "height": 0.30,
        "sung": "&H00F5E6B0", "unsung": "&H00D0D0D0", "key_sung": "&H004040FF", "key_unsung": "&H00F5E6B0",
        "transitions": ["fadeblack", "circleclose", "pixelize", "fade", "hblur"],
        "punch": 0.08, "callout_bg": "0x7A0E14", "callout_fg": "white",
        "grade": "eq=saturation=0.8:contrast=1.12:brightness=-0.03,colorbalance=bs=0.06:rs=-0.03", "rate": "-6%",
        "pitch": "-3Hz",
    },
    "science": {
        "font": "Rajdhani", "size": 0.9, "upper": False, "words": 4, "height": 0.22,
        "sung": "&H00FFE08A", "unsung": "&H00FFFFFF", "key_sung": "&H00FFC21A", "key_unsung": "&H00FFE08A",
        "transitions": ["smoothleft", "slideup", "zoomin", "wipeleft", "smoothright"],
        "punch": 0.08, "callout_bg": "0x1AC2FF", "callout_fg": "black",
        "grade": "eq=saturation=1.04:contrast=1.05,colorbalance=bs=0.04", "rate": "+2%", "pitch": "+0Hz",
    },
    "nature": {
        "font": "Montserrat", "size": 0.95, "upper": False, "words": 5, "height": 0.20,
        "sung": "&H0066E08A", "unsung": "&H00FFFFFF", "key_sung": "&H0000C8FF", "key_unsung": "&H0066E08A",
        "transitions": ["dissolve", "wipeleft", "smoothright", "fade", "circleopen"],
        "punch": 0.06, "callout_bg": "0x2E7D32", "callout_fg": "white",
        "grade": "eq=saturation=1.1:contrast=1.03,colorbalance=rs=0.03:gs=0.02", "rate": "-2%", "pitch": "+0Hz",
    },
    "playful": {
        "font": "Patrick Hand", "size": 1.1, "upper": False, "words": 3, "height": 0.26,
        "sung": "&H00FF66FF", "unsung": "&H00FFFFFF", "key_sung": "&H0000D7FF", "key_unsung": "&H00FF66FF",
        "transitions": ["circleopen", "zoomin", "squeezeh", "slideup", "fade"],
        "punch": 0.10, "callout_bg": "0xFF5FA2", "callout_fg": "white",
        "grade": "eq=saturation=1.2:contrast=1.02:brightness=0.02", "rate": "+5%", "pitch": "+2Hz",
    },
    "newsroom": {
        "font": "Oswald", "size": 0.95, "upper": True, "words": 5, "height": 0.18,
        "sung": "&H00FFFFFF", "unsung": "&H00C8C8C8", "key_sung": "&H003030E0", "key_unsung": "&H00FFFFFF",
        "transitions": ["wipeleft", "slideleft", "fade", "smoothup"],
        "punch": 0.06, "callout_bg": "0xD32F2F", "callout_fg": "white",
        "grade": "eq=saturation=1.0:contrast=1.06", "rate": "+8%", "pitch": "+0Hz",
    },
    "money": {
        "font": "Barlow Condensed", "size": 0.95, "upper": True, "words": 4, "height": 0.24,
        "sung": "&H0050E070", "unsung": "&H00FFFFFF", "key_sung": "&H0000D7FF", "key_unsung": "&H0050E070",
        "transitions": ["slideleft", "zoomin", "wipeleft", "fade", "smoothup"],
        "punch": 0.10, "callout_bg": "0x1B5E20", "callout_fg": "0xFFD54F",
        "grade": "eq=saturation=1.06:contrast=1.08", "rate": "+3%", "pitch": "+0Hz",
    },
    "romance": {
        "font": "Poppins", "size": 0.9, "upper": False, "words": 4, "height": 0.24,
        "sung": "&H00C0A0FF", "unsung": "&H00FFFFFF", "key_sung": "&H008050FF", "key_unsung": "&H00C0A0FF",
        "transitions": ["dissolve", "fade", "circleopen", "smoothright"],
        "punch": 0.04, "callout_bg": "0xC2185B", "callout_fg": "white",
        "grade": "eq=saturation=1.05:contrast=0.98:brightness=0.02,colorbalance=rs=0.05", "rate": "-4%",
        "pitch": "+1Hz",
    },
    "horror": {
        "font": "Cinzel", "size": 0.95, "upper": True, "words": 3, "height": 0.30,
        "sung": "&H00E0E0E0", "unsung": "&H00909090", "key_sung": "&H001A1AD0", "key_unsung": "&H00E0E0E0",
        "transitions": ["fadeblack", "pixelize", "circleclose", "hblur"],
        "punch": 0.09, "callout_bg": "0x000000", "callout_fg": "0xD01A1A",
        "grade": "eq=saturation=0.6:contrast=1.18:brightness=-0.05,colorbalance=gs=0.04:bs=0.03", "rate": "-8%",
        "pitch": "-4Hz",
    },
    "bedtime": {
        "font": "Sora", "size": 0.95, "upper": False, "words": 4, "height": 0.24,
        "sung": "&H00FFC8E6", "unsung": "&H00FFFFFF", "key_sung": "&H00A0E8FF", "key_unsung": "&H00FFC8E6",
        "transitions": ["dissolve", "fade", "circleopen"],
        "punch": 0.03, "callout_bg": "0x5E4B8B", "callout_fg": "white",
        "grade": "eq=saturation=0.95:brightness=0.02,colorbalance=rs=0.04:bs=0.05", "rate": "-7%", "pitch": "+0Hz",
    },
}

_GENRE_HINTS = (
    ("newsroom", ("news", "trending", "alert")),
    ("horror", ("horror", "scary", "creepy")),
    ("bedtime", ("bedtime", "sleep", "lullaby")),
    ("mystery", ("mystery", "crime", "dark", "secret")),
    ("money", ("money", "finance", "wealth", "dime", "business")),
    ("playful", ("kids", "children", "cartoon", "bedtime", "story")),
    ("romance", ("love", "romance", "relationship")),
    ("nature", ("animal", "wildlife", "earth", "ocean", "nature", "planet")),
    ("science", ("science", "space", "future", "design", "engineer", "tech")),
    ("documentary", ("history", "war", "geopolit", "map", "valor")),
)


def preset_name(channel) -> str:
    name = str(getattr(channel, "edit_style", "") or "").strip().lower()
    if name in PRESETS:
        return name
    text = " ".join(str(getattr(channel, k, "") or "") for k in ("genre", "id", "name")).lower()
    for preset, words in _GENRE_HINTS:
        if any(w in text for w in words):
            return preset
    return "bold_pop"


def style_for(channel) -> dict:
    """The channel's editing style (a preset plus its own overrides)."""
    style = dict(PRESETS[preset_name(channel)])
    style["name"] = preset_name(channel)
    overrides = getattr(channel, "edit_style_overrides", None)
    if isinstance(overrides, dict):
        style.update({k: v for k, v in overrides.items() if k in style})
    return style
