"""Measured SEO checks for a channel's uploads (the SEO Expert's scorecard).

The weekly audit used to ask an AI for a 0-100 score from titles and views
only, so it never saw what the descriptions and tags really said: "Part 1..15"
lists, "Topics covered: day rome, captured without", "world war battle maps" on
a Guano Short (Atlas Novera brief, 2026-12-09). Here every upload is checked by
rules that need no AI, so the score says exactly where its points were lost and
the same video always gets the same score.

  check_video(video, ...)        one upload: score and the checks it failed
  audit(channel, videos, ...)    every upload, age-normalised views, channel
                                 issues (repeated blocks, keywords no video
                                 supports) and the channel score

`video` is ai_studio.our_videos' dict: id, title, description, tags,
published, views, short, privacy. Tested in tests/test_seo_scorecard.py.
"""
from __future__ import annotations

import re
import statistics
from collections import Counter
from datetime import datetime, timezone

from .title_check import _NOT_ENTITY, _stem, _words, entities, unsupported_claims

# (check id, points, what it means): the points add up to 100.
CHECKS = {
    "title_length": (5, "title 20-70 characters (longer is cut in search)"),
    "title_subject": (15, "title names the video's subject, the same one the description talks about"),
    "title_claims": (10, "title makes no strong claim (secret, never, bloodless...) its source does not back"),
    "title_style": (5, "no shouting: at most one ALL-CAPS word and two emojis"),
    "desc_opening": (10, "the first 150 characters (shown in search) carry the title's subject"),
    "desc_no_part_list": (8, "no generic 'Part 1, Part 2...' chapter list"),
    "desc_no_template": (7, "no template lines ('Topics covered: ...', 'which part hit hardest')"),
    "desc_hashtags": (5, "1-5 working hashtags (no '#history animation' with a space)"),
    "desc_length": (5, "description 100-2,500 characters before credits"),
    "tags_count": (5, "5-20 tags"),
    "tags_relevant": (10, "at least 80% of tags are about this video"),
    "tags_no_fragments": (5, "no tags made of chopped title words ('captured without')"),
    "unique_text": (10, "no story paragraph copied into most of the channel's descriptions"),
}

_TEMPLATE = (
    "topics covered:", "which part hit hardest", "a history animation story:", "story every day",
)
_CLAIM_WORDS = ("bloodless", "drop of blood", "without bloodshed", "secret", "never", "impossible",
                "forgotten", "richest", "largest", "biggest", "smallest", "oldest")
# Words any tag on these channels may carry without the video saying them.
_GENERIC = {
    "history", "historical", "explained", "explainer", "geography", "map", "maps", "animated", "animation",
    "satellite", "world", "shorts", "short", "story", "stories", "facts", "fact", "how", "why", "what",
    "the", "of", "and", "a", "in", "to", "for", "is", "this", "like", "look", "visualized", "timelapse",
    "video", "videos", "documentary", "science", "psychology", "animals", "animal", "kids", "learning",
    "design", "designed", "things", "future", "technology", "mystery", "mysteries", "unsolved", "true",
    "real", "life", "explain", "educational", "education", "channel", "youtube", "viral", "trending",
    "news", "latest", "update", "today", "breaking",
}
_CREDIT_START = re.compile(r"^\s*(credits?:|source:|music:|- (borders|icons|satellite|music|footage|images?)\b)", re.I)
_FOOTER = re.compile(r"\b(comments?|subscribe|publicly reported|disclaimer|for educational purposes)\b", re.I)
_EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿]")


def _body(description: str) -> str:
    """The description without credits, sources and the hashtag line."""
    keep = []
    for line in (description or "").splitlines():
        if _CREDIT_START.match(line) or line.strip().startswith("http"):
            break
        keep.append(line)
    return "\n".join(keep).strip()


def _paragraphs(description: str) -> list[str]:
    return [" ".join(p.split()) for p in re.split(r"\n\s*\n", _body(description)) if len(p.split()) >= 6]


def _subject_stems(title: str, extra_generic: set[str]) -> set[str]:
    clean = re.sub(r"\s*\|.*$", "", title or "")
    return {_stem(w) for w in _words(clean)
            if len(w) > 3 and w not in _NOT_ENTITY and w not in _GENERIC and w not in extra_generic}


def _tag_supported(tag: str, said: set[str], extra_generic: set[str]) -> bool:
    specific = [w for w in _words(tag) if w not in _GENERIC and w not in extra_generic and w not in _NOT_ENTITY]
    return all(_stem(w) in said for w in specific)


def _fragment(tag: str, title: str, names: set[str], keywords: set[str]) -> bool:
    """A two-word tag cut out of the title that is not a name: "day rome",
    "captured without", "single drop". "inca empire" is a name, so it stays."""
    words = _words(tag)
    if len(words) != 2 or tag.lower() in names or tag.lower() in keywords:
        return False
    title_words = _words(re.sub(r"\s*\|.*$", "", title))
    pairs = {f"{a} {b}" for a, b in zip(title_words, title_words[1:])}
    if " ".join(words) not in pairs:
        return False
    return not any(tag.lower() in n or n in tag.lower() for n in names if len(n) > 3)


def _broken_hashtags(description: str) -> tuple[int, bool]:
    """(how many hashtags, whether a hashtag line has a stray word: '#history animation #maps')."""
    tags = re.findall(r"(?<!\w)#\w+", description or "")
    broken = False
    for line in (description or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and sum(p.startswith("#") for p in parts) >= 2:
            if any(not p.startswith("#") for p in parts):
                broken = True
    return len(tags), broken


def _named_subjects(channel) -> bool:
    """Channels whose videos are about named places, people or events."""
    genre = str(getattr(channel, "genre", "") or "").lower()
    return str(getattr(channel, "visuals", "") or "") == "map" or any(
        w in genre for w in ("history", "mystery", "mysteries", "war", "biograph", "news", "crime", "geograph"))


def check_video(video: dict, channel=None, source_text: str | None = None,
                repeated: set[str] | None = None) -> dict:
    """One upload against CHECKS. `source_text`: the Wikipedia article it was
    written from, when known (claims are then checked against it; without it a
    strong claim word counts as unproven). `repeated`: paragraphs found in most
    of the channel's descriptions (see audit)."""
    title = str(video.get("title") or "")
    description = str(video.get("description") or "")
    tags = [str(t) for t in video.get("tags") or []]
    body = _body(description)
    genre_words = set(_words(str(getattr(channel, "genre", "") or "")))
    keywords = {str(k).lower() for k in (getattr(channel, "keywords", ()) or ())}
    # Names from the description only: a Title Case title makes every word look like one.
    names = {n.lower() for n in entities(body.replace(re.sub(r"\s*\|.*$", "", title).strip(), " "), limit=20)}
    said = {_stem(w) for w in _words(title + " " + body)}
    subject = _subject_stems(title, genre_words)
    fails: list[dict] = []

    def fail(check: str, detail: str) -> None:
        fails.append({"check": check, "points": CHECKS[check][0], "detail": detail})

    clean_title = re.sub(r"\s*\|.*$", "", title).strip()
    if not 20 <= len(title) <= 70:
        fail("title_length", f"{len(title)} characters")
    body_after_title = body.replace(clean_title, " ")
    body_stems = {_stem(w) for w in _words(body_after_title)}
    if _named_subjects(channel):
        # History and map channels: the title must carry one of the names the
        # description talks about most ("Transnistria", not "The Frozen Breakaway").
        top = entities(body.replace(clean_title, " "), limit=12)
        wanted = {_stem(w) for n in top for w in _words(n) if w not in _NOT_ENTITY and len(w) > 2}
        title_stems = {_stem(w) for w in _words(clean_title)}
        if top and not (wanted & title_stems):
            fail("title_subject", "the title names none of the places or people the video is about ("
                 + ", ".join(top[:3]) + ")")
    elif not subject or not (subject & body_stems):
        fail("title_subject", "the title's words never come up in the description: vague title or wrong subject")
    claim_words = [c for c in _CLAIM_WORDS if re.search(rf"\b{re.escape(c)}\b", title.lower())]
    if claim_words:
        if source_text:
            bad = unsupported_claims(title, source_text)
            if bad:
                fail("title_claims", f"the source does not back: {', '.join(bad)}")
        else:
            fail("title_claims", f"strong claim with no checked source: {', '.join(claim_words)}")
    caps = [w for w in re.findall(r"\b[A-Z]{5,}\b", title)]
    if len(caps) > 1 or len(_EMOJI.findall(title)) > 2:
        fail("title_style", "too many ALL-CAPS words or emojis")

    opening = {_stem(w) for w in _words(body[:150].replace(clean_title, " "))}
    if subject and not (subject & opening):
        fail("desc_opening", "the first 150 characters do not name the subject")
    if len(re.findall(r"(?im)^\s*-\s*(part|scene|chapter)\s*\d+\s*$", description)) >= 2:
        fail("desc_no_part_list", "a 'Part 1, Part 2...' list")
    low = description.lower()
    found = [t.strip(":\n -") for t in _TEMPLATE if t in low]
    if found:
        fail("desc_no_template", "; ".join(found))
    count, broken = _broken_hashtags(description)
    if broken or not 1 <= count <= 5:
        fail("desc_hashtags", f"{count} hashtags" + (", one has a space in it" if broken else ""))
    if not 100 <= len(body) <= 2500:
        fail("desc_length", f"{len(body)} characters")

    if not 5 <= len(tags) <= 20:
        fail("tags_count", f"{len(tags)} tags")
    if tags:
        off = [t for t in tags if not _tag_supported(t, said, genre_words)]
        if len(off) > 0.2 * len(tags):
            fail("tags_relevant", "not about this video: " + ", ".join(off[:8]))
        frags = [t for t in tags if _fragment(t, title, names, keywords)]
        if frags:
            fail("tags_no_fragments", ", ".join(frags[:8]))
    if repeated:
        copies = [p for p in _paragraphs(description) if p in repeated]
        if copies:
            fail("unique_text", f"copied block: {copies[0][:80]}")

    score = 100 - sum(f["points"] for f in fails)
    return {"id": video.get("id"), "title": title, "score": max(0, score), "fails": fails,
            "subject_names": sorted(names)[:8]}


def _age_days(published: str) -> float:
    try:
        when = datetime.fromisoformat(str(published).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return max((datetime.now(timezone.utc) - when).total_seconds() / 86400, 0.5)


def cohort(age_days: float) -> str:
    return ("0-7d" if age_days <= 7 else "8-30d" if age_days <= 30 else "31-90d" if age_days <= 90
            else "91-365d" if age_days <= 365 else ">365d")


def repeated_paragraphs(videos: list[dict], share: float = 0.5) -> set[str]:
    """Paragraphs that appear in more than `share` of the descriptions (at least 3 videos)."""
    if len(videos) < 3:
        return set()
    # A short sign-off (comment question, subscribe line) or a news notice
    # under every video is a normal footer, not copied content.
    seen = Counter(p for v in videos for p in set(_paragraphs(v.get("description") or ""))
                   if not _FOOTER.search(p))
    return {p for p, n in seen.items() if n >= 3 and n > share * len(videos)}


def unsupported_keywords(channel, videos: list[dict]) -> list[str]:
    """Channel keywords none of the recent uploads is about ("world war battle
    maps" on a channel that has no war video)."""
    if len(videos) < 5:
        return []
    text = " ".join(f"{v.get('title', '')} {_body(v.get('description') or '')}" for v in videos)
    said = {_stem(w) for w in _words(text)}
    genre_words = set(_words(str(getattr(channel, "genre", "") or "")))
    return [k for k in (getattr(channel, "keywords", ()) or ())
            if not _tag_supported(str(k), said, genre_words)]


def audit(channel, videos: list[dict], sources: dict[str, str] | None = None) -> dict:
    """The channel's scorecard. `sources`: video id -> source article text."""
    sources = sources or {}
    public = [v for v in videos if v.get("privacy", "public") == "public"]
    repeated = repeated_paragraphs(public)
    rows = []
    for v in public:
        row = check_video(v, channel, sources.get(v.get("id")), repeated)
        age = _age_days(v.get("published", ""))
        row.update({"views": int(v.get("views") or 0), "age_days": round(age, 1), "cohort": cohort(age),
                    "views_per_day": round(int(v.get("views") or 0) / age, 1), "short": bool(v.get("short"))})
        rows.append(row)
    for row in rows:
        same = [r["views"] for r in rows if r["cohort"] == row["cohort"] and r["short"] == row["short"]]
        median = statistics.median(same) if same else 0
        row["outlier"] = round(row["views"] / median, 2) if median else None
    counts = Counter(f["check"] for r in rows for f in r["fails"])
    score = round(statistics.mean(r["score"] for r in rows)) if rows else None
    lost = sorted(((CHECKS[c][0] * n / max(len(rows), 1), c, n) for c, n in counts.items()), reverse=True)
    return {
        "score": score,
        "videos_checked": len(rows),
        "points_lost": [{"check": c, "meaning": CHECKS[c][1], "videos": n, "avg_points": round(p, 1)}
                        for p, c, n in lost],
        "videos": sorted(rows, key=lambda r: r["score"]),
        "repeated_blocks": sorted(repeated)[:5],
        "unsupported_keywords": unsupported_keywords(channel, public),
    }


def prompt_block(card: dict, limit: int = 8) -> str:
    """The scorecard as text for the audit prompt."""
    if not card.get("videos_checked"):
        return "Measured checks: no public uploads to check yet."
    lines = [f"Measured SEO score (rules, not opinion): {card['score']}/100 over {card['videos_checked']} uploads."]
    lines += [f"- {p['meaning']}: failed on {p['videos']} uploads (-{p['avg_points']} points on average)"
              for p in card["points_lost"][:limit]]
    if card["unsupported_keywords"]:
        lines.append("Channel keywords no recent upload is about: " + ", ".join(card["unsupported_keywords"]))
    worst = card["videos"][:5]
    if worst:
        lines.append("Lowest-scoring uploads:\n" + "\n".join(
            f"- {r['score']}/100 \"{r['title'][:70]}\": " + "; ".join(f"{f['check']} ({f['detail'][:70]})"
                                                                     for f in r["fails"][:4]) for r in worst))
    ranked = sorted([r for r in card["videos"] if r.get("outlier")], key=lambda r: -r["outlier"])[:3]
    if ranked:
        lines.append("Best uploads against others of the same age (views / median of the same age group): " +
                     "; ".join(f"\"{r['title'][:50]}\" {r['outlier']}x" for r in ranked))
    return "\n".join(lines)
