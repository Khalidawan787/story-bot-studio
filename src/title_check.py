"""Title checks for the map channel (Atlas Novera growth brief, 2026-12-09).

A map Short's title must name the place or event the video is about and must
not promise something its source does not say. Two live uploads broke this:
"The Frozen Breakaway" never named Transnistria, and "Rome Was Captured Without
a Single Drop of Blood" claimed the opposite of the Sack of Rome (410).

Everything here is plain text work, so it is tested without the network
(tests/test_title_check.py). map_video.build_for_pipeline calls `problems`
and `fix_title`; seo.py uses `entities` for tags.
"""
from __future__ import annotations

import re
from collections import Counter

# Words that start sentences or are too broad to name a place or event.
_NOT_ENTITY = {
    "a", "an", "the", "and", "but", "or", "so", "yet", "in", "on", "at", "by", "for", "from",
    "to", "of", "with", "after", "before", "during", "when", "while", "then", "today", "now",
    "this", "that", "these", "those", "it", "its", "his", "her", "their", "they", "he", "she",
    "we", "you", "our", "your", "who", "what", "why", "how", "where", "which", "did", "does",
    "do", "was", "were", "is", "are", "be", "could", "would", "should", "can", "will", "just",
    "only", "even", "every", "each", "all", "most", "many", "some", "one", "two", "three",
    "first", "last", "later", "finally", "eventually", "soon", "still", "yes", "no", "not",
    "imagine", "meet", "here", "there", "ad", "bc", "ce", "bce",
    "january", "february", "march", "april", "may", "june", "july", "august", "september",
    "october", "november", "december", "shorts", "history", "atlas",
}
_JOINERS = {"of", "the", "de", "da", "del", "von", "van", "al", "el", "la", "le"}

# Title words that make a claim the source text has to back up.
_CLAIMS = {
    "bloodless": ("bloodless", "without bloodshed", "no bloodshed", "without a fight", "without resistance"),
    "without bloodshed": ("bloodless", "without bloodshed", "no bloodshed"),
    "drop of blood": ("bloodless", "without bloodshed", "no bloodshed", "drop of blood"),
    "secret": ("secret", "classified", "covert", "clandestine", "confidential"),
    "never": ("never",),
    "impossible": ("impossible",),
    "forgotten": ("forgotten", "little-known", "obscure"),
    "richest": ("richest", "wealthiest"),
    "largest": ("largest", "biggest"),
    "biggest": ("largest", "biggest"),
    "smallest": ("smallest",),
    "oldest": ("oldest",),
    "only": ("only",),
}

_BREAKS = {".", "!", "?", ";", ":", ",", "\n"}
_STOPS = {".", "!", "?", "\n"}
_WORD = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿĀ-ž'’-]+")


def _words(text: str) -> list[str]:
    return [w.strip("'’-").lower() for w in _WORD.findall(text or "") if w.strip("'’-")]


def _stem(word: str) -> str:
    """Rough stem so "Roman"/"Rome" and "Borders"/"border" meet."""
    word = word.lower()
    for end in ("ians", "ian", "ans", "ese", "ish", "ers", "ies", "es", "an", "s"):
        if word.endswith(end) and len(word) - len(end) >= 4:
            return word[: -len(end)][:6]
    return word[:6] if len(word) > 4 else word.rstrip("e")[:6]


def entities(text: str, limit: int = 8) -> list[str]:
    """Proper names in a narration, most mentioned first: "Transnistria",
    "Battle of Zama", "Ordnance Survey". A capitalised word that opens a
    sentence counts only when the text also capitalises it mid-sentence, so
    "Fighting intensified" gives nothing and "Rome fought" gives "Rome"."""
    tokens = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿĀ-ž][A-Za-zÀ-ÖØ-öø-ÿĀ-ž'’.-]*|[.!?;:,\n]", text or "")
    # "Chile." ends a sentence: split the full stop off (abbreviations like
    # "U.S." keep their inner dots).
    split: list[str] = []
    for tok in tokens:
        if len(tok) > 1 and tok.endswith("."):
            split += [tok[:-1], "."]
        else:
            split.append(tok)
    tokens = split

    def is_cap(tok: str) -> bool:
        return tok[0].isupper() and (not tok.isupper() or 2 <= len(tok) <= 5)

    mid_caps: set[str] = set()
    start = True
    for tok in tokens:
        if tok in _BREAKS:
            start = tok in _STOPS
            continue
        if not start and is_cap(tok):
            mid_caps.add(tok.rstrip(".").lower())
        start = False

    found: Counter[str] = Counter()
    first_seen: dict[str, int] = {}
    run: list[tuple[str, bool]] = []  # (word, opened a sentence)

    def close() -> None:
        while run and run[-1][0].lower() in _JOINERS:
            run.pop()
        while run and (run[0][0].lower() in _NOT_ENTITY or run[0][0].lower() in _JOINERS
                       or (run[0][1] and run[0][0].lower() not in mid_caps)):
            run.pop(0)
        if run:
            name = " ".join(w for w, _ in run).strip(".'’-")
            if len(name) > 2 and name.lower() not in _NOT_ENTITY:
                found[name] += 1
                first_seen.setdefault(name, len(first_seen))
        run.clear()

    start = True
    for tok in tokens:
        if tok in _BREAKS:
            close()
            start = tok in _STOPS
            continue
        if is_cap(tok):
            run.append((tok.rstrip("."), start))
        elif run and tok.lower() in _JOINERS:
            run.append((tok, False))
        else:
            close()
        start = False
    close()
    # A lone adjective of nationality ("Moldovan", "British") names no place:
    # it goes after the real names.
    def demonym(name: str) -> bool:
        return " " not in name and name.lower().endswith(("an", "ish", "ese", "ic", "i"))

    ranked = sorted(found, key=lambda n: (demonym(n), -found[n], first_seen[n]))
    out: list[str] = []
    for name in ranked:
        if name.lower() not in {o.lower() for o in out}:
            out.append(name)
    return out[:limit]


def main_entities(source_title: str, lines: list[str], limit: int = 5) -> list[str]:
    """What the video is about: the Wikipedia article's name, then the names the
    narration repeats most."""
    names: list[str] = []
    clean = re.sub(r"\s*\(.*?\)\s*", " ", source_title or "").strip()
    if clean:
        names.append(clean)
    for name in entities(" ".join(lines), limit=limit * 2):
        if name.lower() not in {n.lower() for n in names}:
            names.append(name)
    return names[:limit]


def names_entity(title: str, source_title: str, lines: list[str]) -> bool:
    """True when the title shares a real word with the article name or with one
    of the three names the narration uses most."""
    title_stems = {_stem(w) for w in _words(title) if w not in _NOT_ENTITY and len(w) > 2}
    wanted: set[str] = set()
    for name in main_entities(source_title, lines, limit=6):
        wanted |= {_stem(w) for w in _words(name) if w not in _NOT_ENTITY and w not in _JOINERS and len(w) > 2}
    return bool(title_stems & wanted)


def unsupported_claims(title: str, source_text: str) -> list[str]:
    """Claim words in the title that the source text never backs up."""
    low_title = " ".join(_words(title))
    low_source = (source_text or "").lower()
    bad: list[str] = []
    for claim, support in _CLAIMS.items():
        if re.search(rf"\b{re.escape(claim)}\b", low_title) and not any(s in low_source for s in support):
            if not any(claim in b or b in claim for b in bad):
                bad.append(claim)
    return bad


def years_out_of_order(lines: list[str]) -> int:
    """How many times the narration's years go backwards (a jumbled timeline,
    as in the Transnistria Short: 1990, 1989, 1990, 1992, 1991)."""
    years: list[int] = []
    for line in lines:
        match = re.search(r"\b(1[0-9]{3}|20[0-9]{2})\b", line)
        if match and not re.search(r"\bBC\b", line):
            years.append(int(match.group(1)))
    return sum(1 for a, b in zip(years, years[1:]) if b < a)


def problems(title: str, source_title: str, source_text: str, lines: list[str]) -> list[str]:
    """Every reason this title cannot go out with this video ([] = fine)."""
    issues: list[str] = []
    if not names_entity(title, source_title, lines):
        names = ", ".join(main_entities(source_title, lines, limit=3)) or source_title
        issues.append(f"the title does not name what the video is about ({names})")
    for claim in unsupported_claims(title, source_text):
        issues.append(f"the source never supports the title's claim '{claim}'")
    return issues


def fallback_title(title: str, source_title: str, lines: list[str]) -> str:
    """A safe title without AI: the article's name, then the old hook when it
    makes no unsupported claim ("Transnistria: The Frozen Breakaway")."""
    name = re.sub(r"\s*\((\d+)\)", r" \1", source_title or "").strip()
    name = re.sub(r"\s*\(.*?\)", "", name).strip() or (main_entities(source_title, lines, 1) or [title])[0]
    hook = re.sub(r"\s*\|.*$", "", title or "").strip()
    if hook and not unsupported_claims(hook, "") and _stem(name.split()[0]) not in {_stem(w) for w in _words(hook)}:
        candidate = f"{name}: {hook}"
        if len(candidate) <= 70:
            return candidate
    return f"{name}, Explained on a Map"


def fix_title(title: str, source_title: str, source_text: str, lines: list[str], ask=None) -> tuple[str, list[str]]:
    """(title to publish, problems found in the original). `ask(prompt) -> dict`
    is the script model (genre_topics._script_json); its title is used only when
    it passes the same checks, otherwise fallback_title."""
    issues = problems(title, source_title, source_text, lines)
    if not issues:
        return title, []
    if ask is not None:
        try:
            raw = ask(
                "Rewrite this YouTube Shorts title for a history map video so it is accurate.\n"
                f"Current title: {title}\nProblems: {'; '.join(issues)}\n"
                f"Wikipedia source: {source_title}\nNarration:\n" + "\n".join(lines[:16]) + "\n\n"
                "Rules: 40-65 characters; name the main place, country or event in plain words "
                f"(for example '{main_entities(source_title, lines, 1)[0] if main_entities(source_title, lines, 1) else source_title}'); "
                "ask the question the video answers or state its surprising true fact; no claim the "
                "source does not make; no 'secret', 'bloodless', 'never' unless the source says it; "
                "no clickbait words, no emojis, no channel name.\n"
                'Return ONLY JSON: {"title": "..."}')
            new = " ".join(str(raw.get("title") or "").split()).strip(" \"'")
            if 15 <= len(new) <= 90 and not problems(new, source_title, source_text, lines):
                return new, issues
        except Exception as exc:
            print(f"[title check] rewrite unavailable ({exc})")
    return fallback_title(title, source_title, lines), issues
