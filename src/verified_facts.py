"""Scripts for fact-only channels: every sentence comes from a Wikipedia article.

A channel with "verified_facts": true in channels.json tells true stories about
real people, or (space, prehistory) about real things: a planet, an extinct
animal, a fossil site, each with its own Wikipedia article. The free-writing script prompt cannot be trusted for that: asked
for "a heroic history story" it happily invents heroes, numbers and outcomes.
So for these channels the subject is a real person with a Wikipedia article,
the script writer is given that article and nothing else to draw on, and the
draft is checked before it is saved:

  1. every number in a line must stand in the article;
  2. every name (capitalised word) in a line must stand in the article;
  3. a second model reads the article and marks any line it does not support.

A line that fails is dropped. A script left too short is thrown away rather
than padded, so a bad day makes no video instead of an invented one. The
article link is kept with the script and added to the video description.
"""
from __future__ import annotations

import json
import random
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .channels import Channel
from .config import settings
from .language import is_urdu, script_rules

WIKI_API = "https://en.wikipedia.org/w/api.php"
SUBJECTS_FILE = settings.root / "data" / "verified_subjects.json"
# Wikimedia asks for a client that says who it is, and throttles ones that do not.
USER_AGENT = "StoryBotStudio/1.0 (fact-checked scripts)"

# Sections that are lists of links or trivia, not the person's story.
_CUT_SECTIONS = (
    "see also", "references", "external links", "notes", "further reading",
    "bibliography", "sources", "citations", "footnotes", "in popular culture",
    "filmography", "works", "publications", "gallery",
)
_SHORT_SOURCE_CHARS = (1500, 9000)    # (least needed, most sent to the writer)
_LONG_SOURCE_CHARS = (14000, 20000)
_LONG_MIN_WORDS = 720                 # about 4.5 minutes of narration
# A documentary channel (long_scenes 40 or more) makes 12-20 minute videos,
# three a week: it needs a long article to draw on without repeating itself.
_DOC_SOURCE_CHARS = (20000, 60000)
_DOC_SCENES = 40
_SHORT_MIN_SCENES = 9                  # with 12 asked for: still about a minute


@dataclass(frozen=True)
class Article:
    title: str
    url: str
    text: str


def is_verified_channel(channel) -> bool:
    return bool(getattr(channel, "verified_facts", False))


def _api(params: dict, base: str = WIKI_API) -> dict:
    """One call to a MediaWiki API: Wikipedia by default, or Commons / Wikidata via `base`."""
    query = urllib.parse.urlencode({**params, "format": "json", "formatversion": "2"})
    return json.loads(fetch(f"{base}?{query}").decode("utf-8"))


def fetch(url: str, timeout: int = 60) -> bytes:
    """GET from Wikipedia or Wikimedia, waiting and trying again when told to slow down."""
    import time
    import urllib.error

    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for wait in (4, 12, 30, None):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if wait is None or exc.code not in (429, 500, 502, 503, 504):
                raise
            time.sleep(wait)
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            # A dropped connection; Commons does this now and then.
            if wait is None:
                raise
            time.sleep(wait)
    raise RuntimeError("unreachable")


def _story_text(extract: str, limit: int) -> str:
    """The article without its link lists, cut at a paragraph end."""
    kept: list[str] = []
    skipping = False
    for block in extract.split("\n"):
        heading = re.fullmatch(r"\s*(=+)\s*(.+?)\s*=+\s*", block)
        if heading:
            # A top-level section decides; its sub-sections follow it.
            if len(heading.group(1)) == 2:
                skipping = heading.group(2).strip().lower() in _CUT_SECTIONS
            continue
        if not skipping and block.strip():
            kept.append(block.strip())
    text = ""
    for paragraph in kept:
        if text and len(text) + len(paragraph) > limit:
            break
        text += paragraph + "\n"
    return text.strip()[: limit + 2000]


def _documentary(channel, long_form: bool) -> bool:
    """True for a 12-20 minute video (the channel's long_scenes is 40 or more)."""
    return long_form and int(getattr(channel, "long_scenes", 0) or 0) >= _DOC_SCENES


def fetch_article(title: str, long_form: bool = False, documentary: bool = False) -> Article:
    """The Wikipedia article called `title`, or an error if it cannot carry a script."""
    least, most = (_DOC_SOURCE_CHARS if documentary else
                   _LONG_SOURCE_CHARS if long_form else _SHORT_SOURCE_CHARS)
    data = _api({
        "action": "query", "prop": "extracts|pageprops|info", "explaintext": "1",
        "redirects": "1", "inprop": "url", "titles": title,
    })
    pages = data.get("query", {}).get("pages") or []
    page = pages[0] if pages else {}
    if not page or page.get("missing") or not page.get("extract"):
        raise RuntimeError(f"No Wikipedia article for '{title}'")
    if "disambiguation" in (page.get("pageprops") or {}):
        raise RuntimeError(f"'{title}' is a list of several articles, not one subject")
    text = _story_text(str(page["extract"]), most)
    if len(text) < least:
        raise RuntimeError(f"The article on '{page.get('title', title)}' is too short for this video")
    url = str(page.get("fullurl") or
              "https://en.wikipedia.org/wiki/" + urllib.parse.quote(str(page["title"]).replace(" ", "_")))
    return Article(title=str(page["title"]), url=url, text=text)


def search_article(query: str, long_form: bool = False, documentary: bool = False) -> Article:
    """The best-matching article for words a person typed on the dashboard."""
    hits = _api({"action": "query", "list": "search", "srsearch": query, "srlimit": "3"})
    for hit in hits.get("query", {}).get("search") or []:
        try:
            return fetch_article(str(hit["title"]), long_form, documentary)
        except Exception:
            continue
    raise RuntimeError(
        f"Nothing on Wikipedia matches '{query[:80]}'. This channel only tells stories "
        "that can be checked: type the real name of a person or an event."
    )


# ---------------------------------------------------------------- subjects --

def _bank_rows(channel: Channel) -> dict:
    from .genre_topics import load_custom_lessons, load_genre_lessons

    rows = dict(load_genre_lessons(channel))
    rows.update(load_custom_lessons(channel))
    return rows


# Subjects whose script could not be written in this run; not offered again.
_FAILED: dict[tuple[str, bool], set[str]] = {}

# avoid_covered_subjects: subjects that can never work (no Wikipedia article,
# an article too short, a subject the channel already covered), remembered
# across runs. Kept only in the run, DimeHorizon looked up "Emergency fund" and
# "Rebalancing (portfolio)" again in every run for a week and made no Short.
UNUSABLE_FILE = settings.root / "data" / "unusable_subjects.json"
UNUSABLE_DAYS = 30


def _avoids_covered(channel) -> bool:
    from .topic_similarity import enabled

    return enabled(channel)


def _unusable(channel_id: str, long_form: bool) -> set[str]:
    from datetime import datetime, timedelta, timezone

    try:
        rows = json.loads(UNUSABLE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return set()
    since = (datetime.now(timezone.utc) - timedelta(days=UNUSABLE_DAYS)).isoformat()
    kind = "long" if long_form else "short"
    return {name for name, when in (rows.get(channel_id, {}).get(kind) or {}).items() if str(when) >= since}


def mark_unusable(channel_id: str, long_form: bool, name: str) -> None:
    """Not offered again in this run, nor in the next UNUSABLE_DAYS days."""
    from datetime import datetime, timezone

    name = str(name or "").strip().lower()
    if not name:
        return
    _FAILED.setdefault((channel_id, long_form), set()).add(name)
    try:
        rows = json.loads(UNUSABLE_FILE.read_text(encoding="utf-8")) if UNUSABLE_FILE.exists() else {}
        kind = "long" if long_form else "short"
        rows.setdefault(channel_id, {}).setdefault(kind, {})[name] = datetime.now(timezone.utc).isoformat()
        UNUSABLE_FILE.parent.mkdir(parents=True, exist_ok=True)
        UNUSABLE_FILE.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        print(f"[verified_facts] {channel_id}: '{name}' not remembered as unusable ({exc})")


def _covered_recently(channel: Channel, name: str, long_form: bool) -> str | None:
    """A recent title of this channel (database or YouTube) that names this subject.

    Only on channels with avoid_covered_subjects. Long videos are built from
    Shorts on the same subject, so only Shorts are checked against."""
    if long_form or not _avoids_covered(channel):
        return None
    try:
        from .topic_similarity import name_covered, recent_titles

        return name_covered(name, recent_titles(channel))
    except Exception as exc:
        print(f"[verified_facts] {channel.id}: recent titles not checked ({exc})")
        return None


def _used_subjects(channel: Channel, long_form: bool) -> set[str]:
    used = {
        str(raw.get("source_title") or "").lower()
        for key, raw in _bank_rows(channel).items()
        if raw.get("source_title") and key.startswith("long_") == long_form
    }
    used |= _FAILED.get((channel.id, long_form), set())
    if _avoids_covered(channel):
        used |= _unusable(channel.id, long_form)
    return used


# A "world" run gives each country this many Shorts before moving on: 100
# American heroes first, then 100 from each next country (owner's rule).
VIDEOS_PER_COUNTRY = 100


def _subjects_data() -> dict:
    try:
        return json.loads(SUBJECTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def current_country(channel) -> str:
    """The country a focused channel is on now ("" when it has no focus).

    focus_country "USA" stays on the USA. "world" walks country_order in
    verified_subjects.json: a country is done once VIDEOS_PER_COUNTRY Shorts
    carry it (write_lesson stamps each script with its country).
    """
    focus = str(getattr(channel, "focus_country", "") or "").strip()
    if focus.lower() != "world":
        return focus
    order = _subjects_data().get("country_order") or []
    done: dict[str, int] = {}
    for key, raw in _bank_rows(channel).items():
        if raw.get("country") and not key.startswith("long_"):
            done[raw["country"]] = done.get(raw["country"], 0) + 1
    for country in order:
        if done.get(country, 0) < VIDEOS_PER_COUNTRY:
            return country
    return order[-1] if order else ""


def country_of(channel, topic_key: str) -> str:
    """The country a saved script was written for ("" if none)."""
    try:
        return str(_bank_rows(channel).get(topic_key, {}).get("country") or "")
    except Exception:
        return ""


def _listed_subjects(channel: Channel | None = None) -> list[str]:
    """The channel's genre list when there is one (crime cases), else the people list."""
    data = _subjects_data()
    if not data:
        return []
    country = current_country(channel)
    if country:
        # A country run (focus_country) takes only that country's people; once
        # they are used up, _suggested_subjects asks for more from it.
        return [str(name) for name in (data.get("subjects_by_country") or {}).get(country, [])]
    genre = str(getattr(channel, "genre", "") or "").lower()
    names = (data.get("subjects_by_genre") or {}).get(genre)
    if names is None:
        # The people list is for the history/heroes channels only. A crime Page
        # once got Rosa Parks and Abdul Sattar Edhi because its own list was
        # missing (an old copy of this file came back from the bot-state
        # branch); with no list of its own a channel now asks for subjects of
        # its own genre instead (_suggested_subjects).
        names = data.get("subjects") or [] if genre in ("", "heroic history", "history") else []
    return [str(name) for name in names]


# What to ask for when a genre's list runs out. The model only proposes names;
# each must still be a Wikipedia article, and the script comes from that article.
_SUGGEST_BRIEF = {
    "crime": (
        "Name 15 real, famous, well-documented criminal cases or criminals from history whose "
        "story fits a true-crime video channel: heists, robberies, frauds and swindles, outlaws, "
        "prison escapes, notable investigations. Only subjects with their own English Wikipedia "
        "article, settled long ago (before 2015). No cases whose victims were children, no "
        "serial or mass killings, nobody who was never charged, no living politicians."
    ),
    "space documentaries": (
        "Name 15 real, specific subjects for a space documentary channel: individual planets, "
        "moons, stars, black holes, galaxies, nebulae, comets, space missions, telescopes and "
        "famous astronomical events. Each must be the exact title of its own English Wikipedia "
        "article (e.g. 'Sagittarius A*', 'Voyager 1', 'Betelgeuse'). No general subjects like "
        "'Astronomy', no fiction, no conspiracy theories."
    ),
    "paleontology & history": (
        "Name 15 real, specific subjects for a documentary channel about Earth's forgotten past: "
        "extinct animals and Ice Age giants, extinct human species and famous hominin fossils, "
        "fossil sites, mass extinction events, and ancient sites and lost civilizations. Each must "
        "be the exact title of its own English Wikipedia article (e.g. 'Smilodon', 'Homo floresiensis', "
        "'Gobekli Tepe', 'Burgess Shale'). No general subjects like 'Evolution', no myths or "
        "pseudo-archaeology."
    ),
    "deep ocean": (
        "Name 15 real, specific subjects for a documentary channel about the deep ocean and the "
        "unknown places of Earth: deep-sea animals (anglerfish, giant squid, vampire squid), ocean "
        "trenches and vents, shipwrecks, and strange real places on land and under ice (Lake Vostok, "
        "Son Doong cave, Kola Superdeep Borehole, Darvaza gas crater). Each must be the exact title of "
        "its own English Wikipedia article. No myths, cryptids or conspiracy theories."
    ),
    "personal finance": (
        "Name 15 real subjects for a personal finance education channel: money concepts and tools "
        "(compound interest, inflation, credit scores, index funds, budgeting methods, debt repayment "
        "methods, retirement accounts, interest rates), and famous money events that teach a lesson "
        "(market crashes, bank runs, bubbles). Each must be the exact title of its own English "
        "Wikipedia article (e.g. 'Compound interest', 'Credit score in the United States', "
        "'Debt snowball method', 'Dot-com bubble'). No individual stocks, coins or companies to buy."
    ),
    # Pastveil ("history mysteries") once got Sir Donald Bradman from the
    # default heroes-and-sports brief; a mystery channel asks for mysteries.
    "mysteries": (
        "Name 15 real, well-documented historical mysteries for a history mystery channel: "
        "famous disappearances (people, ships, aircraft, expeditions), lost treasures and lost "
        "cities, strange ancient artefacts and undeciphered texts, unexplained historical events "
        "and unsolved puzzles of the past. Each must be the exact title of its own English "
        "Wikipedia article (e.g. 'Roanoke Colony', 'Voynich manuscript', 'Antikythera mechanism', "
        "'Dyatlov Pass incident', 'Mary Celeste'). Settled history only, before 1990. No sports "
        "or entertainment figures, no conspiracy theories, cryptids, aliens or pseudo-archaeology, "
        "no cases whose victims were children."
    ),
    "celebrity": (
        "Name 15 real, famous, well-documented celebrities from the United States or Europe only: "
        "film and TV stars, musicians, sports stars, models. Born there or best known as its "
        "citizens. Only people with their own English Wikipedia article. No politicians, nobody "
        "from any other region, and nobody best known for a crime, a court case or a scandal."
    ),
}


# avoid_covered_subjects: names the model proposed in this run, per channel:
# one call serves every subject of the day.
_SUGGESTED: dict[str, list[str]] = {}


def _recent_titles_text(channel: Channel) -> str:
    try:
        from .topic_similarity import recent_titles

        return "; ".join(t.split(" | ")[0] for t in recent_titles(channel)[:80])
    except Exception:
        return ""


def _names_from(raw) -> list[str]:
    """The names in the model's answer, whatever shape it came back in: the
    models do not always keep to {"names": [...]} (a bare list, or the list
    under another key: "'list' object has no attribute 'get'" ended five runs
    of DimeHorizon with no Short)."""
    if isinstance(raw, dict):
        raw = raw.get("names") or next((v for v in raw.values() if isinstance(v, list)), [])
    if not isinstance(raw, list):
        raw = []
    names = [str(item.get("name") if isinstance(item, dict) else item).strip() for item in raw]
    return [name for name in names if name and name != "None"]


def _full_used_list() -> bool:
    """FULL_DO_NOT_REPEAT=on (the kids/stories bot's fix): the model is shown the
    whole list of used names, not its first 3,000 characters, and asked up to
    three times. Cut at 3,000 the list hid most of Crime's 200+ used names, the
    model offered them again and the channel made no video (2 Dec 2026)."""
    import os

    return os.getenv("FULL_DO_NOT_REPEAT", "").strip().lower() in {"1", "on", "true", "yes"}


def _used_text(used: set[str]) -> str:
    return "; ".join(sorted(used))[:12000 if _full_used_list() else 3000] or "none"


def _suggested_subjects(channel: Channel, used: set[str]) -> list[str]:
    """More real people, asked from the script model once the list is used up.

    The model only proposes names. Each still has to be a Wikipedia article,
    and the script is written from that article, so a made-up name ends here.
    With avoid_covered_subjects the model is shown the channel's recent video
    titles too (told only the topic bank, it kept offering subjects already on
    YouTube), asked for 25 less obvious names, and its list serves the run.
    """
    from .genre_topics import _script_json

    avoid = _avoids_covered(channel)
    if avoid and _SUGGESTED.get(channel.id):
        return _SUGGESTED[channel.id]

    genre = str(channel.genre).lower()
    # The dashboard names a genre in its own words ("deep ocean & unknown earth").
    brief = _SUGGEST_BRIEF.get(genre) or next(
        (text for key, text in _SUGGEST_BRIEF.items() if key in genre), None) or (
        f"Name 15 real, well-documented people whose life story fits a "
        f"'{channel.genre}' video channel: heroes of courage, sacrifice or service, and also "
        "famous lives - cricketers, other sports stars, scientists and inventors, past national "
        "leaders, Hollywood, Bollywood and Pakistani film and music stars. Mix the kinds. "
        "Only people with their own English Wikipedia article. No fictional or legendary "
        "figures, no religious prophets, no living politicians."
    )
    country = current_country(channel)
    if country:
        brief += f" All 15 must be from {country} (born there or best known as its citizens)."
    if avoid:
        recent = _recent_titles_text(channel)
        raw = _script_json(
            brief.replace("Name 15 ", "Name 25 ") + "\n"
            "Give 25 names, and prefer specific, less obvious subjects over the most famous ones.\n"
            f"Do not repeat any of these: {_used_text(used)}.\n"
            + (f"The channel already has videos on these, so none of their subjects either: {recent[:3000]}.\n"
               if recent else "")
            + 'Return ONLY JSON: {"names": [str]}'
        )
        _SUGGESTED[channel.id] = _names_from(raw)
        return _SUGGESTED[channel.id]
    raw = _script_json(
        brief + "\n"
        f"Do not repeat any of these: {_used_text(used)}.\n"
        'Return ONLY JSON: {"names": [str]}'
    )
    return _names_from(raw)


_WORK_OF_FICTION = re.compile(
    r"\b(?:is|was) an? (?:(?!\bwho\b|\bknown\b|\bbest\b)[^.,;]){0,70}?"
    r"\b(film|movie|novel|book|album|song|single|television series|tv series|miniseries|"
    r"video game|musical|play|opera|documentary)\b")


def _is_work_of_fiction(article: Article) -> bool:
    """True when the article's first sentence says it is a film, book, song..."""
    return bool(_WORK_OF_FICTION.search(article.text[:300].lower()))


# Wikipedia categories that hold each fact channel's kind of subject. A list
# (crime) or a country's list (heroic history); {d} is the country's demonym.
_CATEGORIES = {
    "crime": ["American outlaws", "Gunslingers of the American Old West", "American gangsters",
              "American bank robbers", "American confidence tricksters", "American drug traffickers",
              "American fraudsters"],
    "heroic history": ["{d} inventors", "{d} abolitionists", "{d} civil rights activists", "{d} aviators",
                       "{d} explorers", "{d} women's rights activists", "{d} scientists", "{d} nurses",
                       "United States Army Medal of Honor recipients"],
}
_PAST_LIFE = re.compile(r"(1[0-9]|20)[0-9]{2}\s*[–—-]\s*(c\.\s*)?(1[0-9]|20)[0-9]{2}")
_DEMONYMS = {"usa": "American", "united states": "American", "uk": "British", "united kingdom": "British",
             "pakistan": "Pakistani", "india": "Indian", "canada": "Canadian", "australia": "Australian",
             "france": "French", "germany": "German", "japan": "Japanese", "turkey": "Turkish"}


def _category_subjects(channel: Channel, used: set[str]) -> list[str]:
    """Unused people from the channel's Wikipedia categories, best-known first
    (has a picture, then the longest article). Only real articles, so the
    script is still written from the article alone."""
    genre = str(getattr(channel, "genre", "") or "").lower()
    cats = next((v for k, v in _CATEGORIES.items() if k in genre), [])
    country = str(current_country(channel) or "").strip()
    demonym = _DEMONYMS.get(country.lower(), "American" if not country else "")
    if country and country.lower() not in ("usa", "united states"):
        cats = [c for c in cats if "{d}" in c]  # the US-only medals are for the USA
    found: dict[str, tuple[bool, int]] = {}
    # A category gives 500 names in surname order; each day starts at another
    # letter, so the whole alphabet is reached over the weeks.
    import datetime as _dt

    letter = "ABCDEFGHJKLMNOPRSTW"[_dt.date.today().toordinal() % 19]
    for cat in cats:
        if "{d}" in cat:
            if not demonym:
                continue
            cat = cat.replace("{d}", demonym)
        pages: list = []
        for start in ("", letter):  # from A, and from today's letter
            try:
                data = _api({"action": "query", "generator": "categorymembers", "gcmtitle": f"Category:{cat}",
                             "gcmtype": "page", "gcmnamespace": "0", "gcmlimit": "500",
                             "gcmstartsortkeyprefix": start,
                             "prop": "info|pageimages|pageprops", "piprop": "name", "pilimit": "max",
                             "ppprop": "wikibase-shortdesc"})
            except Exception as exc:
                print(f"[verified_facts] {channel.id}: category {cat} unreadable ({exc})")
                continue
            pages += (data.get("query") or {}).get("pages") or []
        for page in pages:
            title = str(page.get("title") or "")
            if not title or title.lower().startswith("list of") or title.lower() in used:
                continue
            # People of the past only: the short description carries their years
            # ("American outlaw (1859-1881)"); "born" = living, a topic page has none.
            desc = str((page.get("pageprops") or {}).get("wikibase-shortdesc") or "").lower()
            if not _PAST_LIFE.search(desc) or "born" in desc:
                continue
            found[title] = (bool(page.get("pageimage")), int(page.get("length") or 0))
    ranked = sorted(found, key=lambda name: found[name], reverse=True)
    return [name for name in ranked if found[name][1] >= 8000][:60]


def next_article(channel: Channel, long_form: bool = False) -> Article:
    """A real person this channel has not covered yet in this format."""
    used = _used_subjects(channel, long_form)
    # The owner's line of next videos (dashboard → GitHub) comes first; its
    # topic still has to be a real Wikipedia article.
    from . import topic_queue

    kind = "long" if long_form else "short"
    queued = topic_queue.take(channel, kind)
    if queued:
        try:
            try:
                article = fetch_article(queued["title"], long_form, _documentary(channel, long_form))
            except Exception:
                # SEO picks and news are catchy titles, not article names: search for the subject.
                article = search_article(queued.get("wiki") or queued["title"], long_form,
                                         _documentary(channel, long_form))
            # Story Bot Studio (2026-12-04): a line item this channel already made
            # (Crime's "Bumpy Johnson" stopped the whole day on 3 Dec) or one that
            # is a film, book or song, not a real person or event (World Valor's
            # "Buffalo Bill and the Indians" film was told as history), is marked
            # used with the reason and the channel's own list is used instead.
            reason = ""
            if article.title.lower() in used or queued["title"].lower() in used:
                reason = "already made on this channel"
            elif _is_work_of_fiction(article):
                reason = "a film, book or song, not a real story"
            if reason:
                topic_queue.record_used(queued["id"], channel.id, kind, f"(skipped: {reason})")
                print(f"[topic-queue] {channel.id}: '{article.title}' skipped ({reason}); using the channel's own list")
            else:
                topic_queue.record_used(queued["id"], channel.id, kind, article.title)
                print(f"[topic-queue] {channel.id}: next {kind} from the line: {article.title}")
                return article
        except Exception as exc:
            # Marked so it is not tried on every run; the dashboard shows why.
            topic_queue.record_used(queued["id"], channel.id, kind, "(skipped: no Wikipedia article found)")
            print(f"[topic-queue] {channel.id}: '{queued['title'][:60]}' has no usable Wikipedia article ({exc}); "
                  "using the channel's own list")
    names = [name for name in _listed_subjects(channel) if name.lower() not in used]
    # Each channel walks the list in its own order, and its long videos in
    # another, so a channel's Short and long video are not the same person.
    random.Random(f"{channel.id}:{long_form}").shuffle(names)
    avoid = _avoids_covered(channel)

    def fresh(pool: list[str]) -> list[str]:
        # avoid_covered_subjects: a name already in one of the channel's titles
        # is not looked up at all.
        return [name for name in pool if name.lower() not in used
                and not (avoid and _covered_recently(channel, name, long_form))]

    names = fresh(names)
    for pool in (names, None, "wikipedia"):
        if pool == "wikipedia":
            # Story Bot Studio (2026-12-04): the model's names were all used (Crime
            # and World Valor made nothing on 3 Dec), so real people are taken
            # from Wikipedia's own categories, best-known first.
            pool = fresh(_category_subjects(channel, used))
            print(f"[verified_facts] {channel.id}: {len(pool)} unused subject(s) from Wikipedia categories")
        elif pool is None:
            try:
                offered = _suggested_subjects(channel, used)
            except Exception as exc:
                # Wikipedia's categories are tried next (2026-12-04).
                print(f"[verified_facts] {channel.id}: no names could be suggested ({exc})")
                offered = []
            pool = fresh(offered)
            if not pool and offered and not avoid and _full_used_list():
                # FULL_DO_NOT_REPEAT: asked twice more, the names it offered excluded too.
                offered_before = {name.lower() for name in offered}
                for _attempt in range(2):
                    print(f"[verified_facts] {channel.id}: all {len(offered)} suggested subjects were used "
                          "already; asking again")
                    try:
                        offered = _suggested_subjects(channel, used | offered_before)
                    except Exception as exc:
                        print(f"[verified_facts] {channel.id}: no names could be suggested ({exc})")
                        break
                    pool = [name for name in fresh(offered) if name.lower() not in offered_before]
                    if pool:
                        break
                    offered_before |= {name.lower() for name in offered}
            if avoid and not pool:
                _SUGGESTED.pop(channel.id, None)  # all used up: a new list next time
        for name in pool[:25 if avoid else 12]:
            try:
                article = fetch_article(name, long_form, _documentary(channel, long_form))
            except Exception as exc:
                print(f"[verified_facts] {channel.id}: skipping {name} ({exc})")
                reason = str(exc).lower()
                if avoid and ("no wikipedia article" in reason or "too short" in reason):
                    mark_unusable(channel.id, long_form, name)
                continue
            if article.title.lower() not in used:
                return article
    raise RuntimeError("No real subject with a usable Wikipedia article was found")


# ------------------------------------------------------------------ checks --

_EASTERN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
# Capitalised mid-sentence but not names of anything.
_PLAIN_CAPITALS = {"i", "god", "he", "she", "his", "her", "they", "the", "a", "an", "in", "on", "at", "it"}


def numbers_in(text: str) -> set[str]:
    """Every number in the text, as plain digits ("1,800" and "۱۸۰۰" -> "1800")."""
    text = str(text).translate(_EASTERN_DIGITS)
    return {token.replace(",", "").lstrip("0") or "0" for token in re.findall(r"\d[\d,]*", text)}


def _names_in(line: str) -> set[str]:
    """Capitalised words that do not merely open a sentence."""
    names: set[str] = set()
    for sentence in re.split(r"(?<=[.!?:;])\s+", line):
        for word in sentence.split()[1:]:
            word = re.sub(r"['’]s$", "", word.strip("\"'“”‘’()[],.;:!?—–-"))
            if len(word) > 2 and word[0].isupper() and word.lower() not in _PLAIN_CAPITALS:
                names.add(word)
    return names


def unsupported_reason(line: str, article: Article, check_names: bool = True) -> str | None:
    """Why this line cannot be shown to stand in the article, or None."""
    source_numbers = numbers_in(article.text)
    missing = numbers_in(line) - source_numbers
    if missing:
        return f"number(s) not in the article: {', '.join(sorted(missing))}"
    if check_names:
        source = (article.text + " " + article.title).lower()
        unknown = sorted(name for name in _names_in(line) if name.lower() not in source)
        if unknown:
            return f"name(s) not in the article: {', '.join(unknown)}"
    return None


def _audit(lines: list[str], article: Article) -> dict[int, str]:
    """Lines a second read of the article does not support: {index from 0: missing claim}."""
    from .genre_topics import _script_json

    numbered = "\n".join(f"{index}. {line}" for index, line in enumerate(lines, start=1))
    raw = _script_json(
        "You are a strict fact checker. Below is a SOURCE and numbered LINES of a video script.\n"
        "Mark a line as unsupported when it states a fact that the SOURCE does not state: a name, "
        "date, number, place, event, cause, outcome, quote, feeling or motive. Rewording, shortening "
        "or joining facts that the SOURCE does state is fine, and praise is fine when the SOURCE says "
        "the same thing. Mark a line only when you can quote the claim the SOURCE is missing.\n"
        'Return O\nY JSON: {"unsupported": [{"line": number, "claim": "the words not in the SOURCE"}]}\n\n'
        f"SOURCE:\n{article.text}\n\nLINES:\n{numbered}"
    )
    marked: dict[int, str] = {}
    for item in raw.get("unsupported") or []:
        number = item.get("line") if isinstance(item, dict) else item
        claim = str(item.get("claim") or "") if isinstance(item, dict) else ""
        try:
            marked[int(number) - 1] = claim or "not stated in the article"
        except (TypeError, ValueError):
            continue
    return marked


# ----------------------------------------------------------------- writing --

def _prompt(channel: Channel, article: Article, scenes: int, long_form: bool, feedback: str) -> str:
    tone = getattr(channel, "tone", "") or "clear, respectful and engaging"
    if long_form:
        # A long script is asked for as single facts, one sentence each, and
        # joined into scenes afterwards. Asked for 40-word scenes the writer
        # pads every one with commentary ("a turning point in her journey"),
        # and one padded clause then costs the whole scene.
        entries = scenes * 2 + 10
        shape = (f"Write a long-form script of about {max(5, round(entries * 20 / 150))} minutes as "
                 f"{entries} entries in 'scenes'. "
                 "Each 'line' is ONE plain sentence of 16-24 words reporting one thing the SOURCE says "
                 "happened. No commentary on what it meant, proved or showed, and nothing about feelings "
                 "or character unless the SOURCE states it. Follow the story in order and do "
                 "not repeat a fact.")
    else:
        # Viewers left at 0:02 when scene 1 was "X was born in rural Tennessee".
        shape = (f"Write a short video script: exactly {scenes} scenes, each 'line' one sentence of 12-20 words "
                 "(the Short must run 60 to 85 seconds). "
                 "Scene 1 is the HOOK, heard in the first two seconds: the single most astonishing "
                 "fact in the SOURCE, under 16 words, stated plainly (the deed, the odds, the number). "
                 "Scene 2 asks the one question this video answers (a question states no fact, so it "
                 "may only use names and numbers from the SOURCE). Then tell the story in order and "
                 "give the answer in the last scenes.")
    speech = '"speech": str, ' if is_urdu(channel) else ""
    try:
        # The SEO Expert's audit: wording, title and opening only; facts stay the SOURCE's.
        from .ai_studio import audit_brief

        shape += audit_brief(channel, facts_only=True)
    except Exception:
        pass
    return (
        f"You write true stories for the video channel '{channel.name}'. Tone: {tone}.\n"
        f"{shape}\n"
        "THE ONE RULE: use ONLY facts written in the SOURCE below. Do not add any name, date, "
        "number, place, event, quote, thought, feeling or outcome that the SOURCE does not state. "
        "Do not invent scenes or dialogue. If the SOURCE does not say it, leave it out.\n"
        "- Write every number as digits exactly as in the SOURCE (1957, 20,000).\n"
        "- Say the subject's full name (the person, the case, the animal, the place or the object) "
        "in the first or second scene.\n"
        "- 'title' is a gripping documentary title (a striking fact or the video's question) that "
        "contains that name and no claim that is not in the SOURCE; never the bare name alone.\n"
        "- No graphic violence or gore; describe crimes plainly, as a documentary would.\n"
        "- 'label' = a 2-4 word caption without numbers.\n"
        "- 'image_prompt' = a plain real-world scene that fits the line (a place, an object, people "
        "at work). Never the person's face, never text. No art-style words.\n"
        f'Return ONLY JSON: {{"title": str, "scenes": [{{"label": str, "line": str, {speech}"image_prompt": str}}]}}'
        + script_rules(channel)
        + (f"\nA previous draft was rejected: {feedback}\n" if feedback else "")
        + f"\n\nSOURCE (Wikipedia, '{article.title}'):\n{article.text}"
    )


def _checked_rows(channel: Channel, article: Article, raw: dict) -> tuple[list[dict], list[str]]:
    """The draft's scenes that pass every check, and why the others were dropped."""
    rows = [dict(row) for row in raw.get("scenes") or [] if str(row.get("line") or "").strip()]
    check_names = not is_urdu(channel)  # Roman Urdu capitalises freely
    kept: list[dict] = []
    dropped: list[str] = []
    for row in rows:
        row["line"] = " ".join(str(row["line"]).split())
        reason = unsupported_reason(row["line"], article, check_names)
        # The Urdu voice reads its own text, so that must hold the same numbers.
        if not reason and row.get("speech") and numbers_in(row["speech"]) - numbers_in(article.text):
            reason = "the Urdu voice text has a number that is not in the article"
        if reason:
            dropped.append(f"\"{row['line'][:90]}\" — {reason}")
        else:
            kept.append(row)
    # A question claims nothing ("Why did Smilodon vanish?"); its names and
    # numbers were checked above, so the second reader does not judge it.
    questions = [row for row in kept if row["line"].endswith("?")]
    kept = [row for row in kept if not row["line"].endswith("?")]
    if kept:
        marked = _audit([row["line"] for row in kept], article)
        # The checker sometimes quotes words that do stand in the article.
        source = _plain(article.text)
        marked = {index: claim for index, claim in marked.items()
                  if not (len(claim.split()) >= 3 and _plain(claim) in source)}
        dropped.extend(f"\"{row['line'][:90]}\" — not in the article: {marked[index][:120]}"
                       for index, row in enumerate(kept) if index in marked)
        kept = [row for index, row in enumerate(kept) if index not in marked]
    keep = {id(row) for row in kept + questions[:2]}  # at most two questions in a script
    return [row for row in rows if id(row) in keep], dropped


def _plain(text: str) -> str:
    """Lower-case words only, for comparing a quote with the article."""
    return " ".join(re.findall(r"[a-z0-9]+", str(text).lower()))


def _joined(rows: list[dict], scenes: int) -> list[dict]:
    """Checked single sentences, joined in order into about `scenes` scenes."""
    size = max(1, round(len(rows) / max(1, scenes)))
    joined: list[dict] = []
    for start in range(0, len(rows), size):
        group = rows[start:start + size]
        row = dict(group[0])
        row["line"] = " ".join(item["line"] for item in group)
        if any(item.get("speech") for item in group):
            row["speech"] = " ".join(str(item.get("speech") or item["line"]) for item in group)
        joined.append(row)
    return joined


def _enough(rows: list[dict], long_form: bool, min_words: int | None = None) -> bool:
    if long_form:
        return sum(len(row["line"].split()) for row in rows) >= (min_words or _LONG_MIN_WORDS)
    return len(rows) >= _SHORT_MIN_SCENES


_PARTS = 3


def _documentary_rows(channel: Channel, article: Article, scenes: int,
                      feedback: str) -> tuple[dict, list[dict], list[str]]:
    """A 12-20 minute script, written in three parts, each from its own third of the article.

    Asked for 150 sentences at once the writer stops near 80 (about eight
    minutes). Each part is checked against the whole article."""
    from .genre_topics import _script_json

    paragraphs = [block for block in article.text.split("\n") if block.strip()]
    share = max(1, sum(len(block) for block in paragraphs) // _PARTS)
    chunks: list[list[str]] = [[]]
    for block in paragraphs:
        if len(chunks) < _PARTS and chunks[-1] and sum(len(b) for b in chunks[-1]) >= share:
            chunks.append([])
        chunks[-1].append(block)
    part_scenes = max(10, (scenes - 5) // len(chunks))
    raw: dict = {}
    rows: list[dict] = []
    dropped: list[str] = []
    for index, chunk in enumerate(chunks):
        if index == 0:
            role = ("This is PART 1 of a longer documentary: open with the hook and the question, "
                    "then begin the story. Do not answer the question yet.")
        elif index < len(chunks) - 1:
            role = (f"This is PART {index + 1}: carry the story on from where the last part stopped. "
                    "No hook, no new question, no ending, no 'in this video'.")
        else:
            role = ("This is the LAST PART: finish the story and give the full answer to the question. "
                    "End with two or three lines that sum up what the video showed about the subject, "
                    "using facts already told; not a side note. No hook, no new question.")
        part = Article(title=article.title, url=article.url, text="\n".join(chunk))
        prompt = (_prompt(channel, part, part_scenes, True, feedback)
                  + f"\n\n{role} Earlier lines so far: "
                  + (" ".join(row["line"] for row in rows[-4:]) or "none (this is the start)."))
        drafted = _script_json(prompt)
        kept, lost = _checked_rows(channel, article, drafted)
        rows += kept
        dropped += lost
        raw = raw or drafted  # the first part's title names the subject
    return raw, rows, dropped


def write_lesson(channel: Channel, article: Article, scenes: int = 8, long_form: bool = False,
                 min_words: int | None = None) -> tuple[str, dict]:
    """A checked script about `article`'s subject, as (key, lesson) for the topic bank.

    `min_words` lowers the long-form length a checked script must reach (a
    Facebook post needs far less than a 5-minute video).
    """
    from .genre_topics import _script_json, _slug, _speech_of

    documentary = long_form and scenes >= _DOC_SCENES
    if documentary and not min_words:
        min_words = scenes * 26  # 70 scenes: 1,820 words, about 12 minutes at the least
    feedback = ""
    for _attempt in range(2):
        if documentary:
            raw, rows, dropped = _documentary_rows(channel, article, scenes, feedback)
        else:
            raw = _script_json(_prompt(channel, article, scenes, long_form, feedback))
            rows, dropped = _checked_rows(channel, article, raw)
        for note in dropped:
            print(f"[verified_facts] {channel.id}: dropped {note}")
        if _enough(rows, long_form, min_words):
            break
        feedback = (
            f"only {len(rows)} of its lines were supported by the SOURCE. Unsupported: "
            + " | ".join(dropped[:8]) + ". Stay closer to the SOURCE and keep the full length."
        )
    else:
        raise RuntimeError(
            f"Could not write a script about {article.title} using only facts from its article; "
            "no video is better than an invented one."
        )
    if long_form:
        rows = _joined(rows, scenes)

    name = article.title.split("(")[0].split()
    title = " ".join(str(raw.get("title") or "").split())
    # A person's title names their surname; a topic ("Credit score in the
    # United States") its first word, since its last ("States") says little.
    topic = bool(getattr(channel, "thumbnail_style", ""))
    must = (name[0] if topic else name[-1]).lower()
    if must not in title.lower() or unsupported_reason(title, article, check_names=False):
        title = f"{article.title} Explained" if topic else f"{article.title}: The True Story"
    key = _slug(title)
    lesson_scenes = []
    for index, row in enumerate(rows, start=1):
        label = " ".join(str(row.get("label") or "").split())
        if not label or numbers_in(label) - numbers_in(article.text):
            label = f"Part {index}"
        lesson_scenes.append({
            "label": label,
            "line": row["line"],
            "speech": _speech_of(channel, row),
            "image": f"assets/generated/{key}_{index:02}.jpg",
            "image_prompt": f"{row.get('image_prompt') or article.title}, {channel.image_style}",
        })
    return key, {
        "title": title,
        "category": channel.genre.title(),
        # Left empty on purpose: an opening or closing line would be one more
        # sentence nobody checked.
        "intro": "",
        "outro": "",
        "scenes": lesson_scenes,
        "verified": True,
        "source_title": article.title,
        "source_url": article.url,
        **({"country": current_country(channel)} if getattr(channel, "focus_country", "") else {}),
    }


def article_for_prompt(channel: Channel, user_prompt: str, long_form: bool) -> Article:
    """The subject for a custom-prompt video.

    The daily run's own instruction ("Create a complete, original ... video
    about ...") names no real subject, so it gets the next unused person. Words
    a person typed are looked up on Wikipedia.
    """
    from .genre_topics import _looks_like_instruction_title

    text = " ".join(str(user_prompt or "").split())
    if not text or _looks_like_instruction_title(text):
        return next_article(channel, long_form)
    return search_article(text, long_form, _documentary(channel, long_form))


def write_next_lesson(channel: Channel, scenes: int, long_form: bool,
                      user_prompt: str = "") -> tuple[str, dict]:
    """Pick a subject and write its script; try another person if one fails."""
    from .genre_topics import _looks_like_instruction_title

    text = " ".join(str(user_prompt or "").split())
    # Words a person typed name the subject they want; that one is not swapped.
    asked_for = bool(text) and not _looks_like_instruction_title(text)
    error = "No verified script could be written"
    avoid = _avoids_covered(channel) and not asked_for
    failures, picks = 0, 0
    while failures < (1 if asked_for else 3) and picks < (10 if avoid else 3):
        picks += 1
        article = article_for_prompt(channel, text, long_form)
        covered = _covered_recently(channel, article.title, long_form) if avoid else None
        if covered:
            # avoid_covered_subjects: not counted as a failure, the next person is taken.
            print(f"[verified_facts] {channel.id}: {article.title} is already on the channel "
                  f"('{covered[:60]}'); taking the next subject")
            mark_unusable(channel.id, long_form, article.title)
            continue
        failures += 1
        try:
            return write_lesson(channel, article, scenes, long_form)
        except Exception as exc:
            error = str(exc)
            print(f"[verified_facts] {channel.id}: {exc}")
            _FAILED.setdefault((channel.id, long_form), set()).add(article.title.lower())
    raise RuntimeError(error)


def source_url(channel, topic_key: str) -> str:
    """The article a saved script was written from ("" for ordinary scripts)."""
    try:
        return str(_bank_rows(channel).get(topic_key, {}).get("source_url") or "")
    except Exception:
        return ""


def source_url_for(channel_id: str, topic_key: str) -> str:
    """`source_url` by channel id, for callers that hold only a database row."""
    try:
        from .channels import get_channel

        return source_url(get_channel(channel_id), topic_key)
    except Exception:
        return ""


def only_verified(channel, lessons: dict) -> dict:
    """On a fact-only channel, hide scripts that were not written from a source."""
    if not is_verified_channel(channel):
        return lessons
    return {key: raw for key, raw in lessons.items() if raw.get("verified")}
