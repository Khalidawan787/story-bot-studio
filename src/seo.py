from __future__ import annotations

import re

from .models import Lesson


# YouTube's hard limits. Tags are budgeted by TOTAL characters, not by count,
# so a few long junk tags would silently crowd out the strong ones.
TITLE_LIMIT = 100
DESCRIPTION_LIMIT = 5000
TAGS_TOTAL_LIMIT = 450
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


def _keyword_line(keywords: list[str]) -> str:
    picked = [keyword for keyword in keywords if keyword][:10]
    return f"Topics covered: {', '.join(picked)}." if picked else ""


def _hashtags(genre: str, keywords: list[str], content_type: str) -> str:
    tags = [f"#{genre}"]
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


def build_metadata(lesson: Lesson, channel=None, content_type: str = "short",
                   timings: list | None = None) -> dict[str, object]:
    """`timings`: the rendered video's scene_timings.json rows; a long video's
    chapters are built from them, and without them it has no chapters."""
    metadata = _build_metadata(lesson, channel, content_type, timings)
    from .language import channel_language

    metadata["language"] = channel_language(channel) if channel is not None else "en"
    if channel is not None:
        # Real YouTube search phrases about the subject (youtube_insights.py),
        # after the strongest tags so they never push those out.
        from .youtube_insights import search_tags

        found = search_tags(channel, lesson.title)
        if found:
            tags = list(metadata["tags"])
            metadata["tags"] = _pack_tags(tags[:6] + found + tags[6:])
    block = watch_next_block(channel, lesson)
    if block:
        # Under the first paragraph, where it shows before "...more" is opened.
        first, _, rest = str(metadata["description"]).partition("\n\n")
        metadata["description"] = "\n\n".join(part for part in (first, block, rest) if part)
    return metadata


def watch_next_block(channel, lesson: Lesson, count: int = 3) -> str:
    """'WATCH NEXT' links to this channel's latest public videos (owner's rule, 2026-11-03).

    Only videos already public (published, or past their publishAt) and never
    this video's own topic, so no link opens a private or scheduled video.
    Empty when the channel has none yet or the database is not there.
    """
    if channel is None:
        return ""
    import sqlite3
    from datetime import datetime, timezone

    from .config import settings

    if not settings.db_path.exists():
        return ""
    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(settings.db_path)
    try:
        rows = conn.execute(
            """SELECT title, video_url, COALESCE(publish_at, upload_date) FROM videos
               WHERE channel = ? AND COALESCE(account, 'main') = ? AND video_url IS NOT NULL
                 AND status IN ('uploaded', 'scheduled') AND hidden_at IS NULL AND topic != ?
               ORDER BY COALESCE(publish_at, upload_date) DESC LIMIT 30""",
            (channel.id, str(getattr(channel, "account", "main") or "main"), lesson.topic_key),
        ).fetchall()
    except sqlite3.Error:
        return ""
    finally:
        conn.close()
    lines: list[str] = []
    seen: set[str] = set()
    for title, url, when in rows:
        try:
            moment = datetime.fromisoformat(str(when))
            moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        name = re.split(r"\s*\|\s*", str(title or ""))[0].strip()
        if moment > now or not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        lines.append(f"▶ {name}\n{url}")
        if len(lines) == count:
            break
    return "WATCH NEXT\n" + "\n".join(lines) if lines else ""


def _build_metadata(lesson: Lesson, channel=None, content_type: str = "short",
                    timings: list | None = None) -> dict[str, object]:
    if content_type == "long":
        return _long_metadata(lesson, channel, timings)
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


def _long_metadata(lesson: Lesson, channel=None, timings: list | None = None) -> dict[str, object]:
    genre = getattr(channel, "genre", "kids")
    if genre == "trending":
        return _news_metadata(lesson, channel, "long")
    suffix = getattr(channel, "seo_suffix", "")
    suffix = suffix.replace("Shorts", "").replace("Short", "").strip(" |")
    clean_title = _clean_publish_title(lesson.title)
    labels = [scene.label for scene in lesson.scenes]
    keywords = _keyword_phrases(lesson)
    core = _with_urdu(channel, list(getattr(channel, "keywords", ()) or ()) or _GENRE_KEYWORDS.get(genre, [genre]))
    title = _seo_title(clean_title, f"| {suffix or genre.title() + ' Video'}", _title_keywords(channel, core))

    # Chapters at the real scene starts (video_qa.chapter_points). They used to
    # be fixed 10 s steps whatever the scene lengths, so a 15-minute video had
    # 65 chapters in its first 11 minutes, none at the right place (2026-12-02).
    # No timings (an old video rebuilt later): no chapters.
    from .video_qa import chapters_text

    chapters = chapters_text(timings or [])
    description = _assemble_description([
        lesson.intro or f"Enjoy this complete {genre} video: {clean_title}.",
        (STORY_MARKER, _story_body(lesson, skip_intro=True)),
        ("Chapters:\n" + chapters) if chapters else "",
        "In this video:\n" + "\n".join(f"- {label}" for label in labels[:20]),
        _keyword_line(core[:5] + keywords[:5]),
        f"Subscribe for a full-length {genre} video every week.",
        _hashtags(genre, core[:3] + keywords[:3], "long"),
    ])
    tags = _pack_tags([
        *core,
        clean_title.lower(),
        *keywords,
        f"{genre} video", f"full {genre} video", "storytime", "long video",
        *[f"{keyword} explained" for keyword in keywords[:3]],
    ])
    return {"title": title, "description": description, "tags": tags}

def _news_metadata(lesson: Lesson, channel, content_type: str) -> dict[str, object]:
    """News SEO: no 'story/storytime' wording, and a factual-reporting notice."""
    clean_title = _clean_publish_title(lesson.title)
    labels = [scene.label for scene in lesson.scenes]
    keywords = _keyword_phrases(lesson)
    core = _GENRE_KEYWORDS["trending"]
    subject = clean_title.lower()
    # No suffix (World Trending, the owner's choice 2026-12-02: "| Trending World
    # News Explained" wasted the title): nothing else is tacked on either; the
    # news keyword belongs at the front, where the writer puts it.
    title = _seo_title(clean_title, channel.seo_suffix, core[:2] if channel.seo_suffix else [])

    description = _assemble_description([
        lesson.intro or f"What is happening with {subject}, and why it matters.",
        (STORY_MARKER, _story_body(lesson, skip_intro=True)),
        "In this video:\n" + "\n".join(f"- {label}" for label in labels[:20]),
        _keyword_line(core[:4] + keywords[:6]),
        "This is an explainer based on publicly reported headlines. Details can "
        "change as a story develops — always check current sources before "
        "drawing conclusions.",
        _hashtags("trending", ["worldnews", "breakingnews", "explained", *keywords[:3]], content_type),
    ])
    tags = _pack_tags([
        *core,
        subject,
        *keywords,
        "what happened", "news analysis", "news story",
        *[f"{keyword} news" for keyword in keywords[:3]],
        *(["news shorts", "shorts"] if content_type != "long" else ["full news explainer"]),
    ])
    return {"title": title, "description": description, "tags": tags}


def _title_keywords(channel, core: list[str]) -> list[str]:
    """Channel keywords a title may borrow; none on a fact-only channel.

    "Abdul Sattar Edhi | Ancient Civilizations" is a false claim made by a
    search keyword, so true-story titles carry only their own words.
    """
    return [] if getattr(channel, "verified_facts", False) else core[:2]


def _seo_title(hook: str, suffix: str, keywords: list[str]) -> str:
    """Hook first, then the genre suffix, then one more searched keyword if it fits."""
    title = f"{hook} {suffix}".strip() if suffix else hook
    if len(title) > TITLE_LIMIT:
        return title[:TITLE_LIMIT].rstrip(" |-,")
    existing = set(re.findall(r"[a-z]{4,}", title.lower()))
    for keyword in keywords:
        extra = f" | {keyword.title()}"
        words = set(re.findall(r"[a-z]{4,}", keyword.lower()))
        # Skip keywords that only echo words the title already ranks for.
        if len(title) + len(extra) <= TITLE_LIMIT and words and not (words & existing):
            return title + extra
    return title


def _genre_metadata(lesson: Lesson, channel) -> dict[str, object]:
    genre = channel.genre
    if genre == "trending":
        return _news_metadata(lesson, channel, "short")
    labels = [scene.label for scene in lesson.scenes]
    keywords = _keyword_phrases(lesson)
    core = _with_urdu(channel, list(getattr(channel, "keywords", ()) or ()) or _GENRE_KEYWORDS.get(genre, [genre]))
    hook = _clean_publish_title(lesson.title)
    title = _seo_title(hook, channel.seo_suffix, _title_keywords(channel, core))

    description = _assemble_description([
        lesson.intro or f"A {genre} story: {hook}.",
        # The full story text: this is what YouTube search actually reads.
        (STORY_MARKER, _story_body(lesson, skip_intro=True)),
        "In this video:\n" + "\n".join(f"- {label}" for label in labels[:15]),
        _keyword_line(core[:5] + keywords[:5]),
        "Subscribe for a new " + genre + " story every day, and tell us in the "
        "comments which part hit hardest.",
        _hashtags(genre, core[:3] + keywords[:3], "short"),
    ])
    tags = _pack_tags([
        *core,
        hook.lower(),
        *keywords,
        f"{genre} shorts", f"{genre} story shorts", "shorts", "short story",
        *[f"{keyword} story" for keyword in keywords[:4]],
    ])
    return {"title": title, "description": description, "tags": tags}
