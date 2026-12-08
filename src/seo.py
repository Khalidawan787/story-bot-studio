from __future__ import annotations

import re

from .models import Lesson


# YouTube's hard limits. Tags are budgeted by TOTAL characters, not by count,
# so a few long junk tags would silently crowd out the strong ones.
TITLE_LIMIT = 100
DESCRIPTION_LIMIT = 5000
TAGS_TOTAL_LIMIT = 450
# More tags than this add nothing and mostly drift off the video's subject.
MAX_TAGS = 15
MAX_TAG_LENGTH = 45
MIN_STRONG_TAGS = 12

_KEYWORD_STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "from",
    "has", "have", "how", "in", "into", "is", "it", "its", "of", "on", "or",
    "our", "over", "part", "that", "the", "their", "then", "there", "these",
    "this", "to", "up", "was", "were", "what", "when", "which", "who", "why",
    "will", "with", "you", "your", "we", "us", "they", "them", "his", "her",
    "one", "two", "video", "story", "episode", "full", "complete", "watch",
}

# Search terms people actually type for each genre. These lead the tag list so
# every upload carries strong, human-searched keywords, not only auto-generated
# scene labels.
_GENRE_KEYWORDS = {
    "kids": [
        "kids learning", "learning videos for kids", "preschool learning",
        "toddler learning", "kindergarten learning", "educational videos for kids",
        "learn for kids", "nursery rhymes learning", "fun learning for kids",
        "early learning", "kids education", "learning for toddlers",
    ],
    "crime": [
        "true crime", "true crime story", "true crime stories", "crime documentary",
        "unsolved mystery", "detective story", "murder mystery", "crime explained",
        "mystery story", "cold case", "crime investigation", "true crime podcast",
    ],
    "horror": [
        "horror story", "scary story", "scary stories", "creepypasta",
        "horror stories in english", "true horror story", "ghost story",
        "paranormal story", "scary story time", "horror narration",
        "haunted story", "creepy story",
    ],
    "love": [
        "love story", "romantic story", "sad love story", "true love story",
        "emotional story", "heart touching story", "romance story",
        "relationship story", "love story in english", "sad story",
        "breakup story", "romantic short story",
    ],
    "motivation": [
        "motivational video", "motivational speech", "motivation", "self improvement",
        "inspirational video", "success mindset", "discipline motivation",
        "life changing motivation", "best motivational speech", "mindset motivation",
        "never give up", "morning motivation",
    ],
    "trending": [
        "trending news", "world news", "breaking news", "news today",
        "news explained", "current affairs", "global news", "top news",
        "latest news", "news update", "world news today", "explained news",
    ],
}


def _with_urdu(channel, core: list[str]) -> list[str]:
    """Urdu channels lead with what Pakistani viewers search for."""
    from .language import is_urdu

    if not is_urdu(channel):
        return core
    genre = _genre_of(channel)
    return [f"{genre} in urdu", f"urdu {genre}", *core[:8], "urdu", "pakistan"]


def _genre_of(channel) -> str:
    return str(getattr(channel, "genre", "kids") or "kids").lower()


def _keyword_phrases(lesson: Lesson, limit: int = 12) -> list[str]:
    """Searchable phrases taken from the video's own title and scene labels."""
    phrases: list[str] = []
    for label in [scene.label for scene in lesson.scenes]:
        cleaned = " ".join(
            word for word in re.findall(r"[A-Za-z0-9']+", label)
            if word.lower() not in _KEYWORD_STOP_WORDS
        ).strip().lower()
        if len(cleaned) > 2 and cleaned not in phrases:
            phrases.append(cleaned)
    title_words = [
        word.lower() for word in re.findall(r"[A-Za-z0-9']+", _clean_publish_title(lesson.title))
        if word.lower() not in _KEYWORD_STOP_WORDS and len(word) > 2
    ]
    # Two-word phrases from the title search far better than single words.
    for first, second in zip(title_words, title_words[1:]):
        phrase = f"{first} {second}"
        if phrase not in phrases:
            phrases.append(phrase)
    phrases.extend(word for word in title_words if word not in phrases)
    return phrases[:limit]


def _pack_tags(candidates: list[str]) -> list[str]:
    """Dedupe and fill YouTube's 500-character tag budget, strongest first.

    YouTube rejects the whole upload with `invalidTags` when the budget is
    exceeded, and it wraps any tag that contains a space in quotes before
    counting, so a multi-word tag really costs len + 2. Counting only len + 1
    overshot the real limit and made every upload fail with HTTP 400.
    """
    tags: list[str] = []
    seen: set[str] = set()
    used = 0
    for raw in candidates:
        # `<` and `>` are rejected outright; quotes break YouTube's own quoting.
        cleaned = "".join(ch for ch in str(raw or "") if ch not in '<>"')
        tag = " ".join(cleaned.split()).strip(" ,.-").lower()
        if len(tag) < 3 or len(tag) > MAX_TAG_LENGTH or tag in seen:
            continue
        # Separator, plus the two quote characters YouTube adds around any
        # tag containing a space.
        cost = len(tag) + 1 + (2 if " " in tag else 0)
        if used + cost > TAGS_TOTAL_LIMIT:
            continue
        seen.add(tag)
        tags.append(tag)
        used += cost
    return tags


def _story_body(lesson: Lesson, skip_intro: bool = False) -> str:
    """The full narration, so the description carries the whole story text.

    skip_intro avoids repeating the intro when the caller already used it as the
    opening hook paragraph.
    """
    parts = [] if skip_intro else [" ".join(str(lesson.intro or "").split())]
    for scene in lesson.scenes:
        line = " ".join(str(scene.line or "").split())
        if line:
            parts.append(line)
    outro = " ".join(str(lesson.outro or "").split())
    if outro:
        parts.append(outro)
    return "\n\n".join(part for part in parts if part)


_GENERIC_LABEL = re.compile(r"^\s*(part|scene|chapter|step|beat)\s*\d+\s*$", re.I)


def _real_labels(labels: list[str]) -> list[str]:
    """Scene labels worth listing: "Part 1".."Part 15" say nothing (Atlas Novera
    brief, 2026-12-09), so they are dropped."""
    return [label for label in labels if label and not _GENERIC_LABEL.match(str(label))]


def _label_block(labels: list[str], limit: int) -> str:
    real = _real_labels(labels)
    return ("In this video:\n" + "\n".join(f"- {label}" for label in real[:limit])) if real else ""


def _keyword_line(keywords: list[str]) -> str:
    picked = [keyword for keyword in keywords if keyword][:10]
    return f"Topics covered: {', '.join(picked)}." if picked else ""


def _hashtags(genre: str, keywords: list[str], content_type: str) -> str:
    tags = [f"#{re.sub(r'[^a-z0-9]', '', genre.lower())}"]
    for keyword in keywords[:6]:
        squashed = re.sub(r"[^a-z0-9]", "", keyword.lower())
        if 3 <= len(squashed) <= 24 and f"#{squashed}" not in tags:
            tags.append(f"#{squashed}")
    if content_type != "long":
        tags.append("#shorts")
    return " ".join(tags)


STORY_MARKER = "<<story>>"


def _assemble_description(blocks: list[str]) -> str:
    """Join the description sections and keep it inside YouTube's limit.

    A block passed as (STORY_MARKER, text) is the flexible one: the story text
    shrinks to whatever room is left, so chapters, keywords and hashtags at the
    end are never the parts that get cut.
    """
    fixed = [
        block for block in blocks
        if isinstance(block, str) and block and block.strip()
    ]
    story = next(
        (str(block[1]) for block in blocks
         if isinstance(block, tuple) and block[0] == STORY_MARKER),
        "",
    )
    reserved = sum(len(block.strip()) + 2 for block in fixed)
    room = DESCRIPTION_LIMIT - reserved - 2
    if story.strip() and room > 300:
        story = _trim_paragraphs(story.strip(), room)
    else:
        story = ""

    ordered: list[str] = []
    for block in blocks:
        if isinstance(block, tuple) and block[0] == STORY_MARKER:
            if story:
                ordered.append(story)
        elif isinstance(block, str) and block.strip():
            ordered.append(block.strip())
    return "\n\n".join(ordered)[:DESCRIPTION_LIMIT]


def _trim_paragraphs(text: str, budget: int) -> str:
    """Keep whole paragraphs up to the budget rather than cutting mid-sentence."""
    if len(text) <= budget:
        return text
    kept: list[str] = []
    used = 0
    for paragraph in text.split("\n\n"):
        cost = len(paragraph) + 2
        if used + cost > budget:
            break
        kept.append(paragraph)
        used += cost
    return "\n\n".join(kept)


def _clean_publish_title(value: str) -> str:
    text = " ".join(str(value or "").split()).strip()
    match = re.search(r"inspired\s+by\s*:\s*(.+?)(?:\.\s*Date seed\s*:|\.\s*Creator guideline\s*:|$)", text, re.I)
    if match:
        text = match.group(1)
    text = re.split(r"\b(?:Date seed|Creator guideline|intended for)\s*:", text, maxsplit=1, flags=re.I)[0]
    text = re.sub(r"^(?:create|write|make)\s+.*?(?:video|story|episode)\s*(?:about|on)?\s*:?\s*", "", text, flags=re.I)
    return text.strip(" .:-") or "Untitled Story"


# What parents type into YouTube for each kind of kids lesson (the owner's
# request, 2026-11-12). "| Fun Animals Lesson 15" told nobody anything, and
# Alphabet / Basic Science titles were the ones that got views.
_KIDS_SEARCH = (
    ("animal", "Animal Sounds for Kids"),
    ("colo", "Learn Colors for Toddlers"),
    ("number", "Counting for Kids"),
    ("count", "Counting for Kids"),
    ("shape", "Learn Shapes for Kids"),
    ("alphabet", "ABC Letters for Kids"),
    ("letter", "ABC Letters for Kids"),
    ("science", "Science for Kids"),
    ("fruit", "Fruits for Kids"),
    ("vegetable", "Vegetables for Kids"),
    ("vehicle", "Vehicles for Kids"),
    ("opposite", "Opposites for Kids"),
)


def _kids_search_phrase(category: str) -> str:
    category = category.lower()
    return next((phrase for word, phrase in _KIDS_SEARCH if word in category), "Learning Video for Kids")


def _kids_written_title(lesson: Lesson) -> str:
    """A written episode keeps its own title, plus what parents search for.

    Its scene captions are not items to guess: joined into "Can You Name
    Surprised Fox, Confused Fox, Happy Fox?" they made titles nobody searches.
    """
    title = re.split(r"\s*\|\s*", str(lesson.title or "").strip())[0].strip() or "Fun Learning"
    phrase = _kids_search_phrase(lesson.category)
    if phrase == "Learning Video for Kids":
        phrase = "Story for Kids"
    if "kids" in title.lower() or "toddler" in title.lower():
        return title[:100]
    return f"{title} | {phrase}"[:100]


def _kids_short_title(lesson: Lesson, labels: list[str]) -> str:
    from .genre_topics import load_custom_lessons

    try:
        from .channels import get_channel

        if lesson.topic_key in load_custom_lessons(get_channel("kids")):
            return _kids_written_title(lesson)
    except Exception:
        pass
    category = lesson.category.strip().lower()
    names = ", ".join(labels[:3]) or lesson.title
    if "animal" in category:
        challenge = f"Can You Guess {names}?"
    elif "color" in category or "colour" in category:
        challenge = f"Can You Find {names}?"
    elif "number" in category or "count" in category:
        challenge = f"Can You Count {names}?"
    elif "shape" in category:
        challenge = f"Can You Spot {names}?"
    elif "alphabet" in category or "letter" in category:
        challenge = f"Can You Say {names}?"
    else:
        challenge = f"Can You Name {names}?"
    # The bank's own title ("Fun Animals Lesson 15") becomes the search phrase;
    # a title that already says something ("Alphabet Letters S-U") stays.
    tail = lesson.title
    if re.search(r"\b(?:lesson|part)\s*\d+\s*$", tail, re.I) or re.fullmatch(r"[A-Za-z ]+\d+", tail.strip()):
        tail = _kids_search_phrase(category)
    return f"{challenge} | {tail}"[:100]


def real_chapters(lesson: Lesson, run_dir) -> list[str]:
    """Chapters at the real scene times written by the render (scene_timings.json)."""
    if not run_dir:
        return []
    import json as _json
    from pathlib import Path as _Path

    try:
        data = _json.loads((_Path(run_dir) / "scene_timings.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    from .video_qa import chapters_from_timings

    starts = data.get("starts") or []
    if len(starts) < len(lesson.scenes):
        return []
    return chapters_from_timings(lesson, starts[: len(lesson.scenes)], sum(data.get("lengths") or []) or None)


_CHAPTERS: list[str] = []


def build_metadata(lesson: Lesson, channel=None, content_type: str = "short", run_dir=None) -> dict[str, object]:
    global _CHAPTERS
    _CHAPTERS = real_chapters(lesson, run_dir) if content_type == "long" else []
    metadata = _build_metadata(lesson, channel, content_type)
    from .language import channel_language

    metadata["language"] = channel_language(channel) if channel is not None else "en"
    return metadata


def _build_metadata(lesson: Lesson, channel=None, content_type: str = "short") -> dict[str, object]:
    if content_type == "long":
        return _long_metadata(lesson, channel)
    # Non-kids genre channels get their own SEO; kids keeps the original output.
    if channel is not None and not getattr(channel, "builtin", False):
        return _genre_metadata(lesson, channel)

    labels = [scene.label for scene in lesson.scenes]
    title = _kids_short_title(lesson, labels)
    category = lesson.category.lower()
    keywords = _keyword_phrases(lesson)
    core = _GENRE_KEYWORDS["kids"]
    hashtags = [
        "#KidsLearning", "#LearnWithFun", "#PreschoolLearning",
        "#EducationalVideos", "#YouTubeShorts", "#Shorts",
    ]
    label_tags = [f"#{label.replace(' ', '')}" for label in labels[:6]]
    description = _assemble_description([
        f"Play a quick {category} guessing game with your child. "
        "Pause, guess, say the answer aloud, and learn with fresh pictures and a clear voice.",
        (STORY_MARKER, _story_body(lesson)),
        "In this lesson:\n" + "\n".join(f"- {label}" for label in labels),
        _keyword_line([f"{category} for kids", *core[:4], *keywords[:5]]),
        "Great for toddlers, preschool, kindergarten, and early learners. "
        "Can you get every answer? Subscribe for a new learning video every day.",
        " ".join([*hashtags, *label_tags]),
    ])
    tags = _pack_tags([
        *core,
        f"{category} for kids",
        f"learn {category}",
        f"{category} for toddlers",
        *[label.lower() for label in labels],
        "educational shorts", "fun learning shorts", "youtube shorts kids",
        "learning game for kids", "kids guessing game",
        *keywords,
    ])
    return {"title": title[:TITLE_LIMIT], "description": description, "tags": tags}


def _long_metadata(lesson: Lesson, channel=None) -> dict[str, object]:
    genre = getattr(channel, "genre", "kids")
    if genre == "trending":
        return _news_metadata(lesson, channel, "long")
    suffix = getattr(channel, "seo_suffix", "")
    suffix = suffix.replace("Shorts", "").replace("Short", "").strip(" |")
    clean_title = _clean_publish_title(lesson.title)
    labels = [scene.label for scene in lesson.scenes]
    core = _with_urdu(channel, list(getattr(channel, "keywords", ()) or ()) or _GENRE_KEYWORDS.get(genre, [genre]))
    tags = _video_tags(lesson, channel, core, clean_title, [f"{genre} explained", f"{genre} documentary"])
    title = _seo_title(clean_title, f"| {suffix}" if suffix else ("" if getattr(channel, "title_limit", 0) else f"| {genre.title()} Video"),
                       _title_keywords(channel, core), _title_limit(channel))

    # Real scene times only (build_metadata's run_dir). The old fixed 300/n
    # second steps pointed chapters at the wrong scenes, so without timings
    # there are no chapters at all.
    chapters = list(_CHAPTERS)
    description = _assemble_description([
        _opening(clean_title, lesson.intro),
        (STORY_MARKER, _story_body(lesson, skip_intro=True)),
        ("Chapters:\n" + "\n".join(chapters)) if chapters else "",
        _label_block(labels, 20),
        _comment_line(genre),
        _hashtags(genre, [t for t in tags[1:3]], "long"),
    ])
    return {"title": title, "description": description, "tags": tags}

def _news_metadata(lesson: Lesson, channel, content_type: str) -> dict[str, object]:
    """News SEO: no 'story/storytime' wording, and a factual-reporting notice."""
    clean_title = _clean_publish_title(lesson.title)
    labels = [scene.label for scene in lesson.scenes]
    core = _GENRE_KEYWORDS["trending"]
    subject = clean_title.lower()
    tags = _video_tags(lesson, channel, list(getattr(channel, "keywords", ()) or ()) or core, clean_title,
                       ["news explained", "world news"] + (["news shorts"] if content_type != "long" else []))
    # A news channel with no seo_suffix (the kids/stories bot's World Trending,
    # its owner's choice 2026-12-02) gets nothing tacked on either.
    title = _seo_title(clean_title, channel.seo_suffix, core[:2] if channel.seo_suffix else [],
                       _title_limit(channel))

    description = _assemble_description([
        _opening(clean_title, lesson.intro or f"What is happening with {subject}, and why it matters."),
        (STORY_MARKER, _story_body(lesson, skip_intro=True)),
        _label_block(labels, 20),
        "This is an explainer based on publicly reported headlines. Details can "
        "change as a story develops — always check current sources before "
        "drawing conclusions.",
        _hashtags("trending", ["worldnews", *tags[1:2]], content_type),
    ])
    return {"title": title, "description": description, "tags": tags}


def _title_keywords(channel, core: list[str]) -> list[str]:
    """Channel keywords a title may borrow; none on a fact-only channel.

    "Abdul Sattar Edhi | Ancient Civilizations" is a false claim made by a
    search keyword, so true-story titles carry only their own words.
    """
    return [] if getattr(channel, "verified_facts", False) else core[:2]


def _seo_title(hook: str, suffix: str, keywords: list[str], limit: int = 0) -> str:
    """Hook first, then the genre suffix, then one more searched keyword if it fits."""
    limit = limit or TITLE_LIMIT
    title = f"{hook} {suffix}".strip() if suffix else hook
    if suffix and len(title) > limit and len(hook) <= limit:
        title = hook  # a channel name never pushes the hook past the limit
    if len(title) > limit:
        return title[:limit].rsplit(" ", 1)[0].rstrip(" |-,:")
    existing = set(re.findall(r"[a-z]{4,}", title.lower()))
    for keyword in keywords:
        extra = f" | {keyword.title()}"
        words = set(re.findall(r"[a-z]{4,}", keyword.lower()))
        # Skip keywords that only echo words the title already ranks for.
        if len(title) + len(extra) <= limit and words and not (words & existing):
            return title + extra
    return title


# Titles longer than this are cut in YouTube search; a channel's own
# title_limit still wins (SEO Expert scorecard, 2026-12-09).
SEARCH_TITLE_LIMIT = 70


def _title_limit(channel) -> int:
    return int(getattr(channel, "title_limit", 0) or 0) or SEARCH_TITLE_LIMIT


def _opening(hook: str, intro: str) -> str:
    """The first lines (shown in search) must carry the title's subject; an
    intro that never names it gets the title in front."""
    from .title_check import _NOT_ENTITY, _stem, _words

    intro = " ".join(str(intro or "").split())
    wanted = {_stem(w) for w in _words(hook) if len(w) > 3 and w not in _NOT_ENTITY}
    if intro and wanted & {_stem(w) for w in _words(intro[:150])}:
        return intro
    return f"{hook.rstrip('?.!')}{'?' if hook.strip().endswith('?') else '.'} {intro}".strip()


def _video_tags(lesson: Lesson, channel, core: list[str], hook: str, extra: list[str]) -> list[str]:
    """At most 15 tags, all about this video: its title, the names it says,
    the channel keywords it supports and its real chapter names. No chopped
    title pairs ("captured without")."""
    from .title_check import entities

    story = _story_body(lesson)
    genre_words = _genre_of(channel).split()
    relevant = _relevant_keywords(core, f"{hook} {story}", genre_words) or core[:1]
    names = [n.lower() for n in entities(story, limit=8)]
    labels = [label.lower() for label in _real_labels([scene.label for scene in lesson.scenes])[:4]]
    return _pack_tags([hook.lower(), *names[:6], *relevant, *labels, *extra])[:MAX_TAGS]


def _comment_line(genre: str) -> str:
    return f"New {genre} videos every week. What should we explain next? Tell us in the comments."


def _genre_metadata(lesson: Lesson, channel) -> dict[str, object]:
    genre = channel.genre
    if genre == "trending":
        return _news_metadata(lesson, channel, "short")
    if str(getattr(channel, "visuals", "") or "") == "map":
        return _map_metadata(lesson, channel)
    labels = [scene.label for scene in lesson.scenes]
    core = _with_urdu(channel, list(getattr(channel, "keywords", ()) or ()) or _GENRE_KEYWORDS.get(genre, [genre]))
    hook = _clean_publish_title(lesson.title)
    title = _seo_title(hook, channel.seo_suffix, _title_keywords(channel, core), _title_limit(channel))
    tags = _video_tags(lesson, channel, core, hook, [f"{genre} shorts"])

    # No "Topics covered" fragments, "Part N" lists or one copied sign-off
    # line on every video (SEO Expert scorecard, 2026-12-09).
    description = _assemble_description([
        _opening(hook, lesson.intro),
        # The full story text: this is what YouTube search actually reads.
        (STORY_MARKER, _story_body(lesson, skip_intro=True)),
        _label_block(labels, 15),
        _comment_line(genre),
        _hashtags(genre, [t for t in tags[1:3]], "short"),
    ])
    return {"title": title, "description": description, "tags": tags}


# Words a channel keyword may use without the video mentioning them: a map
# channel is always history, geography and maps. Every other word of a keyword
# must be in the video, so "world war battle maps" stays off a Guano Short.
_MAP_GENERIC_WORDS = {
    "history", "historical", "explained", "geography", "geographic", "map", "maps", "animated",
    "animation", "satellite", "world", "shorts", "short", "story", "stories", "facts", "fact",
    "how", "why", "the", "of", "and", "a", "like", "this", "look", "visualized", "timelapse",
}


def _relevant_keywords(core: list[str], text: str, generic: list[str] | tuple = ()) -> list[str]:
    """Channel keywords this video actually supports."""
    from .title_check import _stem, _words

    said = {_stem(w) for w in _words(text)}
    skip = _MAP_GENERIC_WORDS | {w.lower() for w in generic}
    kept = []
    for keyword in core:
        specific = [w for w in _words(keyword) if w not in skip]
        if all(_stem(w) in said for w in specific):
            kept.append(keyword)
    return kept


def _source_name(channel, topic_key: str) -> str:
    """The Wikipedia article's name the script was written from ("" if none)."""
    try:
        from urllib.parse import unquote

        from .verified_facts import source_url

        url = source_url(channel, topic_key)
        name = unquote(url.rsplit("/", 1)[-1]).replace("_", " ") if url else ""
        return re.sub(r"\s*\((\d+)\)", r" \1", name).split(" (")[0].strip()
    except Exception:
        return ""


def _map_metadata(lesson: Lesson, channel) -> dict[str, object]:
    """Atlas Novera-style map Shorts (Atlas Novera growth brief, 2026-12-09):
    entity-led title, a short description that says what the video answers,
    names-based tags and no repeated template blocks. Sources and asset credits
    are added by pipeline.py after this."""
    from .title_check import entities

    hook = _clean_publish_title(lesson.title)
    lines = [" ".join(str(scene.line or "").split()) for scene in lesson.scenes if str(scene.line or "").strip()]
    text = " ".join([hook, *lines])
    names = entities(" ".join(lines), limit=8)
    article = _source_name(channel, lesson.topic_key)
    if article and article.lower() not in {n.lower() for n in names}:
        names.insert(0, article)  # "Transnistria War": the narration may never say it
    core = list(getattr(channel, "keywords", ()) or ()) or _GENRE_KEYWORDS.get(_genre_of(channel), [])
    relevant = _relevant_keywords(core, text)
    title = _seo_title(hook, str(getattr(channel, "seo_suffix", "") or ""), [],
                       int(getattr(channel, "title_limit", 0) or 0))

    # Opening question + the next lines up to ~280 characters: what the video
    # answers, without pasting the whole narration.
    summary: list[str] = []
    for line in lines:
        if summary and sum(len(x) + 1 for x in summary) + len(line) > 280:
            break
        summary.append(line)
    ending = lines[-1] if len(lines) > len(summary) else ""
    name_tags = []
    for name in names[:2]:
        squashed = re.sub(r"[^a-z0-9]", "", name.lower())
        if 3 <= len(squashed) <= 24:
            name_tags.append(f"#{squashed}")
    hashtags = " ".join(dict.fromkeys([*name_tags, "#history", "#maps", "#shorts"]))
    description = _assemble_description([
        " ".join(summary),
        ending,
        ("Places and people in this story: " + ", ".join(names[:6]) + ".") if names else "",
        "New map stories about borders, territories and empires every week. "
        "Which place should we map next? Tell us in the comments.",
        hashtags,
    ])
    tags = _pack_tags([
        hook.lower(),
        *[name.lower() for name in names],
        *[f"{name.lower()} history" for name in names[:3]],
        *relevant,
        "history shorts", "geography shorts", "map animation", "historical geography",
        "history explained",
    ])
    return {"title": title, "description": description, "tags": tags}
