from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from pathlib import Path

from .config import settings


CONFIG_FILE = settings.root / "channels.json"
# Settings the SEO Expert's audit changed (seo_apply.py), laid over channels.json.
OVERRIDES_FILE = settings.root / "data" / "seo_overrides.json"


def _same(a, b) -> bool:
    def norm(v):
        return json.dumps(list(v) if isinstance(v, (list, tuple)) else v, sort_keys=True)
    return norm(a) == norm(b)


def apply_overrides(rows: list[dict]) -> list[dict]:
    """The SEO Expert's values win until the owner edits that same setting:
    each override keeps the channels.json value it replaced ("base")."""
    try:
        saved = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return rows
    for row in rows:
        for field, rec in (saved.get(row.get("id")) or {}).items():
            if isinstance(rec, dict) and "value" in rec and _same(row.get(field), rec.get("base")):
                row[field] = rec["value"]
    return rows


@dataclass(frozen=True)
class Channel:
    id: str
    name: str
    genre: str
    builtin: bool
    lessons_file: str
    voice: str
    made_for_kids: bool
    privacy: str
    category_id: str
    seo_suffix: str
    image_style: str
    client_secret: str
    token: str
    topics_per_day: int
    # Which connected YouTube account of this channel a job is aimed at. One
    # channel may feed several YouTube channels, each publishing different
    # topics so the same video never appears twice across them. "main" is the
    # original single account described by the fields above.
    account: str = "main"
    # Set on channels made from a topic on the dashboard (see channel_factory).
    # Empty on the original channels, which keep their built-in genre settings.
    tone: str = ""
    keywords: tuple = ()
    visuals: str = ""
    # Picture style for the lines no camera can film (a joke, "if your dog could
    # talk"): those scenes are drawn in this style instead of stock footage, on
    # a real-footage channel (stock_video.fun_scenes). Empty = never.
    fun_style: str = ""
    ideas: tuple = ()
    topic: str = ""
    created_by: str = ""
    created_at: str = ""
    # Which daily build slot (see slots.py) makes this channel's video.
    slot: int = 0
    # Video language: "en" (default) or "ur" for Roman Urdu (language.py).
    language: str = "en"
    # True stories about real people only: every script is written from a
    # Wikipedia article and checked against it (verified_facts.py).
    verified_facts: bool = False
    # A fact-only channel can stay on one country's people ("USA"), or walk
    # every country in turn ("world", verified_facts.current_country); each
    # video also goes into its "<country> Heroes" playlist (playlists.py).
    focus_country: str = ""
    # The fixed AI presenter (presenter.py) on the thumbnail and in a corner of
    # the video.
    presenter: bool = False
    # The framed news thumbnail, with the anchor on long videos (news_thumbnail.py).
    news_thumbnail: bool = False
    # The name shown as the logo on true-story thumbnails ("LegendraScope");
    # empty uses the channel name (story_thumbnail.py).
    brand: str = ""
    # A news channel's audience: ("US", "EU") reads American, then European
    # sources (trending._REGION_FEEDS). Empty keeps the world mix.
    news_regions: tuple = ()
    # Long videos only on these weekdays ("Mon", "Wed", "Fri"); empty = every
    # day. long_scenes sets their length (55 scenes ~ 14-16 minutes); 0 keeps
    # the daily run's default (~5 minutes).
    long_days: tuple = ()
    long_scenes: int = 0
    # Longest title the SEO step builds (0 = seo.TITLE_LIMIT, 100). Set to 70
    # by the SEO Expert's audit when it finds titles too long (seo_apply.py).
    title_limit: int = 0
    # Title formulas and fixes from the channel's latest SEO audit, given to
    # the script writer (seo_apply.prompt_note via language.script_rules).
    seo_notes: tuple = ()
    # Scripts told as a documentary story: a hook, then the question the video
    # answers, the clues, and the answer near the end (language.script_rules).
    # On for every channel but the preschool one; "story_arc": false turns it off.
    story_arc: bool = True
    # The look of a topic channel's thumbnail: "space" (space_thumbnail.py) or
    # "earth" (earth_thumbnail.py); empty keeps the ordinary one.
    thumbnail_style: str = ""
    # Where scene clips come from, in order: "nasa", "commons", "pexels",
    # "pixabay" (clip_sources.py); empty = Pexels then Pixabay.
    clip_sources: tuple = ()
    # No clip with people in it: on a prehistory channel any passer-by on
    # screen reads as the Neanderthal the narrator is talking about.
    clips_without_people: bool = False
    # What every clip must look like it belongs to ("space and astronomy"): the
    # frame check rejects footage of an unrelated setting even when it shares a
    # word with the line ("spectra" brought an operating room into a quasar
    # Short). Empty = no subject check (clip_sources.clip_guard).
    clip_subject: str = ""
    # Settings never shown, matched against a clip's title and tags before download.
    clip_off_topic: tuple = ()
    # Generic stock (Pexels, Pixabay, Coverr) only after the frame check said
    # yes; when Gemini cannot check, the scene shows its own picture instead.
    clip_check_required: bool = False
    # Last-resort NASA searches when nothing fits a line ("spiral galaxy").
    clip_fallback_queries: tuple = ()
    # Days a clip this channel used stays out of its other videos (used_clips
    # table; the studio bot uses 30). 0 = only within one video, as before.
    clip_memory_days: int = 0
    # The studio bot's stricter clip matching: a NASA clip's title itself must
    # name the thing, more "talk" titles skipped, people words matched in the
    # plural too (surgeons, astronauts ...), the frame check refuses another
    # thing of the same kind (Mars for a galaxy) and asks every Gemini key and
    # model before giving up. Off = the matching this bot always had.
    strict_clip_match: bool = False
    # The studio bot's subject supply: a subject already in one of the
    # channel's recent titles (database and YouTube, topic_similarity.py) is not
    # picked or written again, subjects with no usable article are remembered
    # for 30 days (data/unusable_subjects.json), and the model suggesting new
    # subjects sees the recent titles. Off = the subject choice as before.
    avoid_covered_subjects: bool = False
    # The music's mood (music_moods.MOODS: "ambient", "calm", "epic" ...);
    # empty = chosen from the genre, tone and script as before.
    music_mood: str = ""
    # Boolean thumbnail looks from the kids/stories bot, dispatched before
    # thumbnail_style (they are NOT topic-channel styles): the biography poster
    # (history_poster_thumbnail.py), World Trending, Crime Chronicles, Daily
    # Motivation and the SnuggleMoon bedtime look (thumbnails.kids_bot_style). All off = unchanged.
    story_thumbnail: bool = False
    trend_thumbnail: bool = False
    crime_thumbnail: bool = False
    motivation_thumbnail: bool = False
    sleep_thumbnail: bool = False
    # The kids/stories bot's "Ain The Explainer" news card (anchor + 3 bars,
    # ain_thumbnail.py); with news_thumbnail too, the framed one is its fallback.
    ain_thumbnail: bool = False
    # The lip-synced news anchor on a few scenes of each long video, made on
    # Kaggle (anchor_lipsync.py).
    anchor_lipsync: bool = False
    # A short subscribe line at the end of scene 2 (about 10-15 seconds in), as
    # well as the closing call.
    early_subscribe_call: bool = False
    # This channel's own daily release times ("HH:MM", US Eastern). Set, they
    # win over schedule.RELEASE_BY_CHANNEL and the genre table; empty keeps those.
    release_shorts: tuple = ()
    release_long: tuple = ()
    # The growth jobs (comment replies, repurposing, winners, community
    # drafts ...; growth.py) act on this channel. The GROWTH=off setting turns
    # them off for every channel.
    growth: bool = True
    # Added at the end of every video description ("Educational content only...").
    description_footer: str = ""
    # Music level for this channel (0 = BACKGROUND_MUSIC_VOLUME). A louder one
    # is ducked harder under the voice, so it fills the gaps without covering
    # the narrator.
    music_volume: float = 0.0
    # This channel's own editing style (channel_style.py PRESETS) and any
    # single values changed from it; speaking rate/pitch ("+4%", "-2Hz").
    edit_style: str = ""
    edit_style_overrides: dict | None = None
    voice_rate: str = ""
    voice_pitch: str = ""
    # Competitor YouTube channels (URLs or @handles). Their best-performing
    # recent topics become this channel's next video ideas, written as our
    # own original videos (competitors.py).
    competitors: tuple = ()
    # Free animated scenes (animation.py): "space" (3D space shots as a scene's
    # footage) and/or "animals" (doodle animal stickers over a scene). Empty = off.
    animation: tuple = ()
    # An About text the owner approved: the weekly SEO audit puts exactly this
    # on the channel page and no longer writes its own (channel_profile.py).
    about_text: str = ""
    # Approved channel tags for the channel page, used as they are (same rule).
    channel_keywords: tuple = ()

    @property
    def client_secret_path(self) -> Path:
        """This channel's own OAuth client, falling back to the shared one.

        YouTube's upload quota (10,000 units/day, 1,600 per upload) belongs to
        the Google Cloud PROJECT, not to the channel — so every channel sharing
        one client_secret.json shares ~6 uploads a day between them. Dropping a
        `client_secret_<id>.json` from a separate Cloud project into the project
        root moves that channel onto its own quota automatically; until then it
        keeps using the shared client and nothing breaks.
        """
        own = settings.root / f"client_secret_{self.id}.json"
        return own if own.is_file() else settings.root / self.client_secret

    @property
    def token_path(self) -> Path:
        return settings.root / self.token

    @property
    def lessons_path(self) -> Path | None:
        return (settings.root / self.lessons_file) if self.lessons_file else None

    @property
    def custom_lessons_path(self) -> Path:
        # User-written custom-prompt topics (works for every channel, incl. kids).
        return settings.root / "data" / f"custom_{self.id}_lessons.json"


def _default_kids() -> Channel:
    """Fallback kids channel that reproduces the original single-channel behavior."""
    return Channel(
        id="kids", name="Kids Learning", genre="kids", builtin=True, lessons_file="",
        voice=settings.edge_voice, made_for_kids=True,
        privacy=settings.youtube_privacy_status, category_id="27",
        seo_suffix="for Kids | Fun Learning Shorts",
        image_style="cute colorful cartoon for kids, bright, friendly",
        client_secret="client_secret.json", token="token.json", topics_per_day=2,
    )


def load_channels() -> list[Channel]:
    if not CONFIG_FILE.exists():
        return [_default_kids()]
    data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    # Unknown keys are ignored so an older or newer channels.json still loads.
    fields = {field.name for field in dataclasses.fields(Channel)}
    # JSON lists become tuples so a Channel stays immutable and hashable.
    return [
        Channel(**{k: tuple(v) if isinstance(v, list) else v for k, v in c.items() if k in fields})
        for c in apply_overrides(data["channels"])
    ]


def get_channel(channel_id: str) -> Channel:
    for ch in load_channels():
        if ch.id == channel_id:
            return ch
    raise KeyError(f"No channel with id '{channel_id}'")


# The default channel used everywhere a channel isn't specified — keeps the
# original kids behavior byte-for-byte when callers pass nothing.
def default_channel() -> Channel:
    try:
        return get_channel("kids")
    except Exception:
        return _default_kids()
