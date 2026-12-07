"""Generate genre story topics (crime/love/horror/motivation) with free Gemini.

Produces lessons in the SAME shape the render pipeline already understands
(title, category, intro, outro, scenes[label,line,image,image_prompt]) and
stores them per channel in data/<genre>_lessons.json. Kids topics still come
from the built-in topic bank — this only feeds the new genre channels.
"""
from __future__ import annotations

import re
import json
import sqlite3
import time
import urllib.request
import urllib.error

from .language import is_urdu, script_rules
from .config import settings
from .channels import Channel


GENRE_TONE = {
    "kids": "simple, cheerful, gentle and 100% safe for young children",
    "crime": "gripping true-crime style, suspenseful and dramatic, tasteful, NO gore or real victim names",
    "love": "warm, emotional, heartfelt romance, clean and tasteful",
    "horror": "eerie, suspenseful, atmospheric dread — NOT graphic gore, advertiser-friendly",
    "motivation": "powerful, inspiring, uplifting, action-driving",
    "mystery": "intriguing, clue-driven, keeps viewers guessing",
    "trending": (
        "clear, factual world-news explainer — neutral and balanced, no political "
        "side, no invented quotes or numbers, no graphic violence"
    ),
}


def _slug(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
    return s or "topic"


def _extract_json(text: str):
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    a, b = text.find("{"), text.rfind("}")
    if a != -1 and b != -1:
        text = text[a:b + 1]
    return json.loads(text)


def gemini_keys() -> list[str]:
    """Every Gemini key: GEMINI_API_KEY, then GEMINI_API_KEY_2 / _3 (other projects, own quota)."""
    keys = [settings.gemini_api_key] + [k.strip() for k in settings.gemini_extra_keys.split(",")]
    return [k for i, k in enumerate(keys) if k and k not in keys[:i]]


def model_for_key(model: str, key: str) -> str:
    """The model to ask with this key: GEMINI_MODEL_2 for GEMINI_API_KEY_2 when set."""
    if (settings.gemini_model_2 and key and key == settings.gemini_api_key_2
            and key != settings.gemini_api_key):
        return settings.gemini_model_2
    return model


def gemini_request(model: str, key: str, body: bytes) -> urllib.request.Request:
    """A generateContent request; the key goes in the x-goog-api-key header,
    which works for both key formats (AIza... and the newer AQ....) and keeps
    the key out of URLs and error messages."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_for_key(model, key)}:generateContent"
    return urllib.request.Request(url, data=body, headers={"Content-Type": "application/json",
                                                           "x-goog-api-key": key})


def _gemini(prompt: str, model: str | None = None, key: str | None = None) -> dict:
    key = key or settings.gemini_api_key
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set in .env")
    model = model or settings.gemini_model
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 1.0},
    }).encode("utf-8")
    req = gemini_request(model, key, body)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                payload = json.loads(resp.read())
            return _extract_json(payload["candidates"][0]["content"]["parts"][0]["text"])
        except urllib.error.HTTPError as e:
            # 429 = daily free quota exhausted: don't burn time retrying the same
            # model, let the caller fall through to the next free provider.
            if e.code == 429:
                raise
            if e.code == 503 and attempt < 3:
                time.sleep(4 * (attempt + 1))
                continue
            raise
    raise RuntimeError("Gemini failed after retries")


def _groq_json(prompt: str) -> dict:
    """Free, fast Groq fallback (OpenAI-compatible). Needs a free GROQ_API_KEY."""
    if not settings.groq_api_key:
        raise RuntimeError("GROQ_API_KEY not set")
    body = json.dumps({
        "model": settings.groq_model,
        "temperature": 1.0,
        # Without a cap Groq books the model's whole output length against the
        # free 8,000 tokens/minute and answers 429 at once.
        "max_tokens": 3500,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "Return valid JSON only. Follow exact scene and word-count requirements."},
            {"role": "user", "content": prompt},
        ],
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.groq_api_key}",
            # Groq's edge refuses Python's default "Python-urllib" agent with a
            # bare 403, which made the fallback fail whenever Gemini was down.
            "User-Agent": "story-bot-studio/1.0",
        },
    )
    for attempt in range(1):
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                payload = json.loads(resp.read())
            return _extract_json(payload["choices"][0]["message"]["content"])
        except urllib.error.HTTPError as e:
            if e.code == 503 and attempt < 2:
                time.sleep(4 * (attempt + 1))
                continue
            raise
    raise RuntimeError("Groq failed after retries")


def _pollinations_text_json(prompt: str) -> dict:
    """Free, no-key text fallback (OpenAI-compatible endpoint)."""
    body = json.dumps({
        "model": "openai",
        "temperature": 1.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "Return valid JSON only. Follow exact scene and word-count requirements."},
            {"role": "user", "content": prompt},
        ],
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://text.pollinations.ai/openai",
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "StoryBotStudio/1.0"},
    )
    for attempt in range(1):
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                raw = resp.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict) and "choices" in payload:
                # A chat reply. A reasoning model can run out of room and send
                # only its reasoning with no content; the wrapper itself must
                # never be taken for a script.
                text = ((payload.get("choices") or [{}])[0].get("message") or {}).get("content")
                if not str(text or "").strip():
                    raise RuntimeError("Pollinations sent an empty reply")
            else:
                text = raw  # some responses come back as the raw JSON body
            return _extract_json(text)
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < 2:
                time.sleep(4 * (attempt + 1))
                continue
            raise
    raise RuntimeError("Pollinations text failed after retries")


def _openai_json(prompt: str) -> dict:
    if not settings.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY not set")
    from openai import OpenAI

    client = OpenAI(api_key=settings.openai_api_key)
    response = client.chat.completions.create(
        model=settings.openai_model,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": "Return valid JSON only. Follow exact scene and word-count requirements."},
            {"role": "user", "content": prompt},
        ],
    )
    return _extract_json(response.choices[0].message.content or "{}")


def _script_json(prompt: str, prefer_models: list[str] | None = None) -> dict:
    """Try free providers first, then paid OpenAI as a last resort.

    Order: Gemini primary model -> Gemini fallback model (separate free quota)
    -> Groq (free key) -> Pollinations text (free, no key) -> OpenAI (paid).
    When one provider's daily limit is full, the next free one keeps scripts
    flowing instead of failing the whole video.
    """
    errors: list[str] = []
    keys = gemini_keys()
    if keys:
        # Each free Gemini model has its own daily quota, and each key (from its
        # own Google project) has its own too: every model is tried with every
        # key before the next provider.
        models = [settings.gemini_model] + [m.strip() for m in settings.gemini_fallback_model.split(",")
                                            if m.strip() and m.strip() != settings.gemini_model]
        # A caller that needs more judgement than speed (the SEO expert) puts a
        # stronger model first; the usual order follows if it is unavailable.
        if prefer_models:
            models = list(dict.fromkeys([*prefer_models, *models]))
        tried: set[tuple[str, str]] = set()
        for model in models:
            for number, key in enumerate(keys, start=1):
                # GEMINI_MODEL_2 turns every model into one for key 2: ask it once.
                if (model_for_key(model, key), key) in tried:
                    continue
                tried.add((model_for_key(model, key), key))
                try:
                    return _gemini(prompt, model=model, key=key)
                except Exception as exc:
                    errors.append(f"Gemini({model}, key {number}): {exc}")
    if settings.groq_api_key:
        try:
            return _groq_json(prompt)
        except Exception as exc:
            errors.append(f"Groq: {exc}")
    if settings.enable_pollinations_text:
        try:
            return _pollinations_text_json(prompt)
        except Exception as exc:
            errors.append(f"Pollinations: {exc}")
    if settings.openai_api_key:
        try:
            return _openai_json(prompt)
        except Exception as exc:
            errors.append(f"OpenAI: {exc}")
    raise RuntimeError("Script providers failed: " + " | ".join(errors))


# Most viewers left Shorts at 0:02 (YouTube Studio, 21 Oct 2026): the first
# line set the scene ("At precisely 2:14 AM, a lone figure slipped into a
# cafe") instead of giving a reason to stay.
HOOK_RULE = (
    "The FIRST scene is the hook, heard in the first two seconds: under 12 words, the most "
    "gripping, surprising or emotional moment of this story, or a question it answers, said "
    "straight away. No scene-setting, no greeting, no 'in this video'. Then tell the story."
)


# A Short runs 60 to 85 seconds: 12 scenes of one 12-20 word sentence each
# (about 190 words). Facebook takes Reels only up to 90 seconds.
SHORT_SCENES = 12
SHORT_LINE_WORDS = "12-20"


# A script whose title retells one the channel already has is written again this
# many times before the run gives up and makes no video. Before this check the
# long-video path never looked at earlier titles: one crime story came back eleven
# times under four names, and the kids channel kept writing the "date seed" story.
_FRESH_TRIES = 3
# Two titles are the same story when this share of the shorter one's words is
# shared. Series titles ("Barnaby Bear's Bright Blue Sky" / "Barnaby Bear's Bright
# Brown Boots") share 3 of 5 words and stay allowed; renamings of one story share
# nearly all of them.
_TITLE_REPEAT_SHARE = 0.75
_TITLE_FILLER = frozenset({
    "the", "and", "for", "with", "from", "how", "why", "what", "who", "this", "that",
    "its", "your", "you", "his", "her", "their", "our", "are", "was", "were",
    # words that most titles of a genre share without being the same story
    "true", "crime", "story", "stories", "mystery", "mysteries", "tale", "tales",
    "case", "video", "explained", "trending", "world", "news", "kids", "learning",
    "fun", "learn", "adventure",
})


def _title_head(title: str) -> str:
    """The title without the " | True Crime Story" style suffix added at upload."""
    return re.split(r"\s+[|–—-]\s+", str(title or ""), maxsplit=1)[0]


def _title_words(title: str) -> frozenset[str]:
    words: set[str] = set()
    for word in re.findall(r"[a-z0-9]+", _title_head(title).lower()):
        if len(word) <= 2 or word in _TITLE_FILLER:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        words.add(word)
    return frozenset(words)


def _recent_titles(channel: Channel) -> list[str]:
    """Every title this channel has written or published, newest videos first."""
    titles: list[str] = []
    try:
        rows = {} if channel.builtin else dict(load_genre_lessons(channel))
        rows.update(load_custom_lessons(channel))
        titles += [str(raw.get("title") or "") for raw in rows.values()]
    except (OSError, ValueError) as exc:
        print(f"[genre_topics] {channel.id}: could not read the saved scripts for the repeat check ({exc})")
    try:
        if settings.db_path.exists():
            conn = sqlite3.connect(settings.db_path, timeout=30)
            try:
                titles += [str(title or "") for (title,) in conn.execute(
                    "SELECT title FROM videos WHERE channel = ? AND title IS NOT NULL "
                    "ORDER BY id DESC LIMIT 400", (channel.id,),
                )]
            finally:
                conn.close()
    except sqlite3.Error as exc:
        print(f"[genre_topics] {channel.id}: could not read the video history for the repeat check ({exc})")
    return [title for title in titles if title.strip()]


def title_clash(channel: Channel, title: str, extra_titles=()) -> str | None:
    """The existing title that `title` retells, or None when it is a new story.

    `extra_titles` are titles not saved yet (the other scripts of the same run).
    Titles with fewer than three telling words are only compared as a whole: a
    one-word title would otherwise match every story that uses the word.
    """
    plain = " ".join(re.findall(r"[a-z0-9]+", _title_head(title).lower()))
    if not plain:
        return None
    words = _title_words(title)
    for other in [*extra_titles, *_recent_titles(channel)]:
        if plain == " ".join(re.findall(r"[a-z0-9]+", _title_head(other).lower())):
            return str(other)
        other_words = _title_words(other)
        if len(words) < 3 or len(other_words) < 3:
            continue
        if len(words & other_words) / min(len(words), len(other_words)) >= _TITLE_REPEAT_SHARE:
            return str(other)
    return None


def _audit_note(channel) -> str:
    """The SEO Expert's newest audit for the script writer (not news: see trending.py)."""
    if str(getattr(channel, "genre", "")).lower() == "trending":
        return ""
    try:
        from .ai_studio import audit_brief

        return audit_brief(channel)
    except Exception as exc:
        print(f"[seo] audit note skipped ({exc})")
        return ""


def already_exist_note(titles: list[str]) -> str:
    """Prompt text that names the stories a rewrite must stay away from."""
    if not titles:
        return ""
    named = "; ".join(f'"{str(title)[:80]}"' for title in titles[-5:])
    return (
        "\nIMPORTANT: these stories already exist, so write a completely different story "
        f"with a new title, new characters and a new plot: {named}."
    )


# Fresh kids episodes go round the subjects parents search for (the owner's
# request, 2026-11-12): Alphabet and Basic Science Shorts got 20-50 views,
# invented little stories 0-2. (category, search words, what to teach)
KIDS_SEARCH_SUBJECTS = (
    ("Alphabet", "ABC Letters for Kids", "three letters of the alphabet in order, each with a word that starts with it"),
    ("Numbers", "Counting for Kids", "counting real objects, up to 10"),
    ("Shapes", "Learn Shapes for Kids", "three basic shapes and where we see them every day"),
    ("Basic Science", "Science for Kids", "one simple science idea: the sun, the moon, rain, plants growing, floating and sinking, magnets or the seasons"),
    ("Opposites", "Opposites for Kids", "three pairs of opposites such as big and small"),
    ("Body Parts", "Body Parts for Kids", "three body parts and what they help us do"),
    ("Weather", "Weather for Kids", "one kind of weather and what we wear for it"),
    ("Fruits", "Fruits for Kids", "three fruits, their colours and tastes"),
    ("Vehicles", "Vehicles for Kids", "three vehicles, where they go and the sounds they make"),
    ("Planets", "Planets for Kids", "the sun and a few planets of our solar system"),
    ("Days of the Week", "Days of the Week for Kids", "the seven days of the week in order"),
    ("Good Habits", "Good Habits for Kids", "one healthy daily habit such as brushing teeth or washing hands"),
)


def _kids_subject(count_so_far: int) -> tuple[str, str, str]:
    return KIDS_SEARCH_SUBJECTS[count_so_far % len(KIDS_SEARCH_SUBJECTS)]


def _generate_one(channel: Channel, avoid_titles: list[str], scenes: int = SHORT_SCENES) -> dict:
    from .verified_facts import is_verified_channel, write_next_lesson

    if is_verified_channel(channel):
        # A fact-only channel never gets a free-written story.
        key, lesson = write_next_lesson(channel, scenes, long_form=False)
        return {"_key": key, **lesson}
    tone = getattr(channel, "tone", "") or GENRE_TONE.get(channel.genre, "engaging and well-paced")
    avoid = "; ".join(avoid_titles[-40:]) if avoid_titles else "none yet"
    subject = ""
    schema = (
        f"Return ONLY JSON: {{\"title\": str, \"intro\": str, \"outro\": str, "
        f"\"scenes\": [{{\"label\": str, \"line\": str, {_speech_field(channel)}\"image_prompt\": str}}]}}.\n"
        f"Use exactly {scenes} scenes. 'line' = one narrated sentence of {SHORT_LINE_WORDS} words "
        f"(the Short must run {'60 to 85' if scenes >= SHORT_SCENES else f'{scenes * 5} to {scenes * 7}'} seconds). {HOOK_RULE} "
        f"'label' = a 2-4 word on-screen caption. 'image_prompt' = a visual "
        f"description of that scene (scene only, no art-style words)."
        + script_rules(channel)
    )
    if channel.builtin:
        # Preschool needs a different brief from the story channels: a real
        # challenge with a pause before the answer, a little story, and no
        # brands or existing cartoon characters — using those on a kids channel
        # is a copyright strike waiting to happen.
        # Fresh episodes go round the subjects parents search for (the
        # kids/stories bot: Alphabet and Basic Science got the views).
        subject, search, teach = _kids_subject(len(avoid_titles))
        prompt = (
            "You write short videos for a preschool learning YouTube channel "
            "(ages 2-6). Tone: cheerful, warm, completely safe.\n"
            f"Write ONE fresh episode teaching {teach}.\n"
            f"The title is what a parent types into YouTube search: it starts with the "
            f"subject in plain words and names what is taught, e.g. '{search}: ...' or "
            "'Learn the Letters A, B, C'. No character names or made-up words in the title.\n"
            "Rules that matter:\n"
            "- Open with a CHALLENGE the child can act on within two seconds.\n"
            "- Do NOT answer your own question in the same sentence. Build a "
            "short moment of searching or counting FIRST, reveal the answer LATER.\n"
            "- Give it a tiny story or a funny moment, not a list of facts.\n"
            "- Never name a brand, a company, or any existing cartoon character. "
            "Invent your own friendly animal helper if you want one.\n"
            "- Short sentences, simple words, nothing frightening.\n"
            f"Do NOT reuse any of these titles: {avoid}.\n" + schema
        )
    else:
        prompt = (
            f"You are a scriptwriter for a {channel.genre} YouTube channel. Tone: {tone}.\n"
            f"Write ONE fresh {channel.genre} short video script about an original, "
            f"click-worthy topic. Do NOT reuse any of these titles: {avoid}.\n" + schema
        )
    # A competitor's topic that is working right now (competitors.py): the
    # subject only; the script, title and pictures stay our own.
    inspiration = None
    if not channel.builtin:
        from . import competitors

        try:
            inspiration = competitors.next_idea(channel, "short")
        except Exception as exc:
            print(f"[competitors] {channel.id}: no idea ({exc})")
        if inspiration:
            prompt += competitors.inspiration_brief(inspiration)
            print(f"[competitors] {channel.id}: subject from '{inspiration['title'][:60]}' "
                  f"({inspiration['ratio']:.1f}x)")
    raw: dict = {}
    clash: str | None = None
    clashes: list[str] = []
    own_title_note = ""
    for _try in range(_FRESH_TRIES):
        raw = _script_json(prompt + _audit_note(channel) + already_exist_note(clashes) + own_title_note)
        clash = title_clash(channel, str(raw.get("title") or ""), avoid_titles)
        if not clash and inspiration and not inspiration.get("own"):
            from .competitors import too_similar

            if too_similar(str(raw.get("title") or ""), inspiration["title"]):
                # Their title, reworded: same subject, but a title in our own words.
                print(f"[competitors] {channel.id}: '{str(raw.get('title'))[:60]}' is too close to "
                      f"the other channel's title; writing it again")
                own_title_note = (
                    f"\nIMPORTANT: your last title \"{str(raw.get('title'))[:80]}\" was too close to the "
                    "other channel's title. Keep the subject, but write a completely different title "
                    "in your own words."
                )
                clash = "competitor title"
                continue
        if not clash:
            break
        print(f"[genre_topics] {channel.id}: '{str(raw.get('title'))[:60]}' repeats "
              f"'{str(clash)[:60]}'; writing it again")
        clashes.append(clash)
    else:
        raise RuntimeError(
            f"Every draft repeated an existing story (last: '{str(clash)[:60]}'); no script saved"
        )

    title = raw.get("title", "Untitled").strip()
    key = _slug(title)
    if inspiration:
        from .competitors import mark_written

        mark_written(channel.id, inspiration["video_id"], title, "short")
    lesson_scenes = []
    for i, sc in enumerate(raw.get("scenes", []), start=1):
        lesson_scenes.append({
            "label": sc.get("label", f"Part {i}"),
            "line": sc.get("line", ""),
            "speech": _speech_of(channel, sc),
            "image": f"assets/generated/{key}_{i:02}.jpg",
            "image_prompt": f"{sc.get('image_prompt', title)}, {channel.image_style}",
        })

    return {
        "_key": key,
        "title": title,
        # A kids episode is filed under its search subject ("Shapes"), so its
        # title gets the right search words (seo._kids_written_title).
        "category": subject if channel.builtin else channel.genre.title(),
        "intro": raw.get("intro", ""),
        "outro": raw.get("outro", ""),
        "scenes": lesson_scenes,
    }


def _speech_field(channel: Channel) -> str:
    """The extra JSON field Urdu scripts carry (see language.py)."""
    return '\"speech\": str, ' if is_urdu(channel) else ""


def _speech_of(channel: Channel, scene: dict) -> str:
    """Urdu-script text for the voice; empty for English channels."""
    if not is_urdu(channel):
        return ""
    speech = " ".join(str(scene.get("speech") or "").split())
    # Without Urdu script the Urdu voice would spell out the Roman letters;
    # reading the Roman line is still the better fallback than silence.
    return speech or " ".join(str(scene.get("line") or "").split())


def _build_lesson(channel: Channel, raw: dict, fallback_title: str) -> tuple[str, dict]:
    title = (raw.get("title") or fallback_title).strip()
    key = _slug(title)
    lesson_scenes = []
    for i, sc in enumerate(raw.get("scenes", []), start=1):
        lesson_scenes.append({
            "label": sc.get("label", f"Part {i}"),
            "line": sc.get("line", ""),
            "speech": _speech_of(channel, sc),
            "image": f"assets/generated/{key}_{i:02}.jpg",
            "image_prompt": f"{sc.get('image_prompt', title)}, {channel.image_style}",
        })
    return key, {
        "title": title,
        "category": channel.genre.title(),
        "intro": raw.get("intro", ""),
        "outro": raw.get("outro", ""),
        "scenes": lesson_scenes,
    }


def _story_subject(user_prompt: str, genre: str) -> str:
    """Turn an automation instruction into a publishable story title."""
    text = " ".join(str(user_prompt or "").split()).strip(' "')
    inspired = re.search(r"inspired\s+by\s*:\s*(.+?)(?:\.\s*Date seed\s*:|\.\s*Creator guideline\s*:|$)", text, re.I)
    if inspired:
        text = inspired.group(1).strip(" .:-")
    text = re.sub(r"^(?:create|write|make)\s+(?:a\s+)?(?:complete,?\s*)?(?:original\s+)?(?:\w+\s+)?(?:video|story|episode)\s*(?:about|on)?\s*:?\s*", "", text, flags=re.I)
    text = re.split(r"\b(?:Date seed|Creator guideline|intended for)\s*:", text, maxsplit=1, flags=re.I)[0]
    text = text.strip(" .:-") or f"A New {genre.title()} Story"
    return text[:82]


def _looks_like_instruction_title(title: str) -> bool:
    lowered = str(title or "").lower()
    return any(token in lowered for token in (
        "create a ", "write a ", "date seed", "creator guideline",
        "video inspired by", "intended for",
    ))


def _crime_long_fallback_rows(subject: str) -> list[dict]:
    """Coherent, visually concrete fallback when every script API is unavailable."""
    stages = [
        ("Manor at Dusk", "the isolated Victorian manor at dusk behind iron gates and misty trees"),
        ("Detective Arrives", "a professional detective arriving at the manor with a case folder under moody evening light"),
        ("Sealed Study", "a locked antique study with a heavy wooden door, brass keyhole, and police evidence marker"),
        ("Silent Clock", "an old grandfather clock stopped at a precise time inside a shadowy manor hallway"),
        ("Dusty Footprints", "fresh shoeprints crossing a dusty wooden floor toward the locked study"),
        ("Broken Latch", "close view of a damaged window latch examined with gloved hands and a flashlight"),
        ("Hidden Letter", "an aged handwritten letter discovered inside a secret drawer beside sealed evidence bags"),
        ("Witness Interview", "a detective calmly interviewing a worried manor employee in a dim sitting room"),
        ("Timeline Board", "an investigation board with photographs, clock times, thread, and handwritten evidence notes"),
        ("Missing Key", "an empty velvet key hook inside the manor office photographed as crime evidence"),
        ("Garden Path", "a narrow moonlit garden path with one set of footprints leading toward a stone greenhouse"),
        ("Glasshouse Clue", "a detective finding a dropped silver cufflink on the greenhouse floor under a flashlight"),
        ("Archive Records", "old property records and floor plans spread across a desk under a focused reading lamp"),
        ("Secret Passage", "a concealed passage behind a manor bookshelf revealed by the original architectural plan"),
        ("Second Entrance", "a narrow hidden doorway connecting the passage to the supposedly locked study"),
        ("Evidence Matches", "gloved investigators comparing the cufflink, key, letter, and footprint photographs"),
        ("Final Interview", "the detective presenting verified evidence to a tense suspect across an interrogation table"),
        ("Motive Revealed", "the hidden inheritance letter beside a family photograph and official estate documents"),
        ("Case Reconstructed", "a clear visual reconstruction of the manor route marked on an architectural floor plan"),
        ("Mystery Resolved", "the detective leaving the quiet manor at sunrise as police secure the final evidence"),
    ]
    rows = []
    for index, (label, visual) in enumerate(stages, start=1):
        rows.append({
            "label": label,
            "line": (
                f"In {subject}, part {index} follows the investigation through {label.lower()}, "
                "where a verified detail reshapes the timeline and helps separate physical evidence from rumor."
            ),
            "image_prompt": f"True-crime documentary scene showing {visual}, no text, no poster, no politics, no gore",
        })
    return rows

# Room above the per-scene word target for one whole filler sentence (the longest
# is about 28 words), so a short line can finish its filler instead of losing it.
_FILLER_SLACK_WORDS = 30


def _whole_sentences(text: str, max_words: int) -> str:
    """Trim `text` to at most `max_words` words, cutting only at a sentence end.

    The first sentence is always kept whole, even when it alone is longer than
    `max_words`: a long finished sentence sounds fine, a half sentence does not.
    The result always ends with ., ! or ?.
    """
    text = " ".join(str(text or "").split())
    sentences = re.split(r"(?<=[.!?])\s+", text)
    kept: list[str] = []
    used = 0
    for sentence in sentences:
        count = len(sentence.split())
        if kept and used + count > max_words:
            break
        kept.append(sentence)
        used += count
    result = " ".join(kept).strip()
    if result and result[-1] not in ".!?":
        result = result.rstrip(",;:—-") + "."
    return result


def _complete_long_script(raw: dict, channel: Channel, user_prompt: str, scenes: int) -> dict:
    """Complete short free-provider drafts locally instead of failing a video."""
    raw = dict(raw or {})
    rows = [dict(row) for row in raw.get("scenes", []) if str(row.get("line", "")).strip()]
    if is_urdu(channel) and rows:
        target = max(16, min(24, int(scenes or 20)))
        generated_title = str(raw.get("title") or "").strip()
        title = (_story_subject(user_prompt, channel.genre)
                 if not generated_title or _looks_like_instruction_title(generated_title) else generated_title)
        raw["title"] = title
        raw["scenes"] = rows[:target]
        return raw
    target = max(16, min(24, int(scenes or 20)))
    words_per_scene = (800 + target - 1) // target
    generated_title = str(raw.get("title") or "").strip()
    title = _story_subject(user_prompt, channel.genre) if not generated_title or _looks_like_instruction_title(generated_title) else generated_title
    topic = title
    crime_fallback = _crime_long_fallback_rows(title) if channel.genre == "crime" else []
    if not rows and crime_fallback:
        rows = [dict(row) for row in crime_fallback[:target]]
    elif not rows:
        rows = [{
            "label": "The Beginning",
            "line": f"Today we explore {topic}, beginning with the most important idea and the setting around it.",
            "image_prompt": f"A clear visual scene about {topic}",
        }]

    # No padding. This used to invent "Part N" scenes ("As X continues, this
    # next moment builds on ...") and glue a stock sentence ("This moment adds
    # useful context ...") to every short line, so every long video narrated
    # the same filler 20 times. Short lines are now expanded by the writer with
    # real detail about the subject, and a script that is still short stays
    # short (Video QA then judges it) rather than being filled with filler.
    rows = rows[:target]
    if is_urdu(channel):
        raw["title"] = title
        raw["scenes"] = rows
        return raw
    short = [i for i, row in enumerate(rows) if len(str(row.get("line", "")).split()) < words_per_scene * 0.75]
    if short:
        rows = _expand_lines(rows, short, title, channel, words_per_scene)
    for index, row in enumerate(rows, start=1):
        line = " ".join(str(row.get("line", "")).split())
        row["line"] = _whole_sentences(line, words_per_scene + _FILLER_SLACK_WORDS)
        row["label"] = str(row.get("label") or f"Part {index}")
        row["image_prompt"] = str(row.get("image_prompt") or f"A distinct visual scene about {topic}, part {index}")

    raw["title"] = title
    if not raw.get("intro"):
        raw.pop("intro", None)
    if not raw.get("outro"):
        raw.pop("outro", None)
    raw["scenes"] = rows
    return raw


def _expand_lines(rows: list[dict], indexes: list[int], title: str, channel: Channel,
                  words_per_scene: int) -> list[dict]:
    """Ask the writer to lengthen the short scenes with concrete detail.

    Each new line must stay on the same point, add real specifics and contain
    no stock filler; a line that fails that keeps its original text."""
    from .video_qa import TEMPLATE_PHRASES

    listing = "\n".join(f'{i + 1}. {rows[i].get("line", "")}' for i in indexes)
    context = "\n".join(f'{n + 1}. {row.get("line", "")}' for n, row in enumerate(rows))
    prompt = (
        f'You are editing the narration of a {channel.genre} video titled "{title}".\n'
        f"Full script for context:\n{context}\n\n"
        f"Rewrite ONLY these scenes so each is {words_per_scene - 5}-{words_per_scene + 5} words:\n{listing}\n\n"
        "Rules: keep each scene's point and facts; add concrete, specific detail about this subject "
        "(what happened, who, where, how, what it shows); do not invent names, dates or numbers that are "
        "not already in the script; no generic sentences that could fit any video; do not repeat other "
        "scenes; no greetings or calls to subscribe.\n"
        'Return JSON only: {"scenes": [{"n": <scene number>, "line": "<new narration>"}]}'
    )
    try:
        answer = _script_json(prompt)
    except Exception as exc:
        print(f"[script] could not lengthen short scenes ({exc}); keeping them as written")
        return rows
    rows = [dict(row) for row in rows]
    changed = 0
    for item in answer.get("scenes") or []:
        try:
            n = int(item.get("n")) - 1
        except (TypeError, ValueError):
            continue
        line = " ".join(str(item.get("line") or "").split())
        if n not in indexes or not line:
            continue
        low = line.lower()
        if any(phrase in low for phrase in TEMPLATE_PHRASES):
            continue
        if len(line.split()) <= len(str(rows[n].get("line", "")).split()):
            continue
        rows[n]["line"] = line
        changed += 1
    print(f"[script] lengthened {changed}/{len(indexes)} short scenes with real detail")
    return rows


# A free model asked for 55 scenes in one answer wrote 24 (a 6-minute "15-minute"
# video), so a script longer than this is written in parts that continue
# each other.
_PART_SCENES = 24


def _long_script_in_parts(prompt: str, scenes: int) -> dict:
    """One continuous long script from several answers of about 18 scenes each.

    `prompt` is the full single-answer prompt for `scenes` scenes; each part
    keeps its rules and only changes the scene count and its place in the
    story. Returns what was written (possibly fewer scenes if a part failed).
    """
    parts = -(-scenes // 19)
    sizes = [scenes // parts + (1 if i < scenes % parts else 0) for i in range(parts)]
    merged: dict = {"scenes": []}
    for index, size in enumerate(sizes, start=1):
        part_prompt = re.sub(r"Use exactly \d+ scenes", f"Use exactly {size} scenes", prompt)
        part_prompt = re.sub(r"\(about \d+-\d+ narrated words total\)",
                             f"(about {size * 38}-{size * 43} narrated words in this part)", part_prompt)
        part_prompt += f"\n\nThis is PART {index} of {parts} of one continuous video script."
        if index == 1:
            part_prompt += " Write only the opening part: the hook and the background. Do not conclude yet."
        else:
            done = "\n".join(f"- {row.get('label')}: {row.get('line')}" for row in merged["scenes"][-6:])
            covered = ", ".join(str(row.get("label")) for row in merged["scenes"])
            part_prompt += (
                " Continue straight on from the scenes already written; do not greet, re-introduce "
                f"the topic or repeat a point. Already covered: {covered}.\nThe last scenes so far:\n{done}\n"
                + ("This is the LAST part: end with the conclusion and the takeaway; 'outro' closes the whole video."
                   if index == parts else "Do not conclude yet.")
            )
        try:
            answer = _script_json(part_prompt)
        except Exception as exc:
            print(f"[script] part {index}/{parts} failed: {exc}")
            break
        rows = [row for row in answer.get("scenes") or [] if str(row.get("line") or "").strip()]
        if not rows:
            break
        if index == 1:
            merged.update({k: answer.get(k) for k in ("title", "intro") if answer.get(k)})
        merged["outro"] = answer.get("outro") or merged.get("outro")
        merged["scenes"].extend(rows)
    print(f"[script] long script in {parts} parts: {len(merged['scenes'])}/{scenes} scenes")
    return merged


def generate_from_prompt(
    channel: Channel,
    user_prompt: str,
    scenes: int = 8,
    long_form: bool = False,
) -> str:
    """Write and save a script from a user prompt for any configured channel.

    A script whose title retells one the channel already has is written again,
    up to _FRESH_TRIES times, with the clashing titles named in the prompt. If it
    is still a repeat nothing is saved and no video is made.
    """
    from .verified_facts import is_verified_channel, write_next_lesson

    if is_verified_channel(channel):
        key, lesson = write_next_lesson(channel, scenes, long_form, user_prompt=user_prompt)
        key = f"long_{key}" if long_form else key
        return _save_custom_lesson(channel, key, _reviewed(channel, lesson, long_form, key))
    raw: dict = {}
    clash: str | None = None
    clashes: list[str] = []
    # A brief from competitors.inspiration_brief names the other channel's title;
    # ours must not repeat it.
    theirs = re.search(r'has a video titled "(.+?)" that is getting', user_prompt)
    for _try in range(_FRESH_TRIES):
        raw = _draft_script(channel, user_prompt, scenes, long_form, clashes)
        clash = title_clash(channel, str(raw.get("title") or ""))
        if not clash and theirs:
            from .competitors import too_similar

            if too_similar(str(raw.get("title") or ""), theirs.group(1)):
                print(f"[competitors] {channel.id}: '{str(raw.get('title'))[:60]}' is too close to "
                      "the other channel's title; writing it again")
                user_prompt += ("\nIMPORTANT: your last title was too close to the other channel's title. "
                                "Keep the subject, but write a completely different title in your own words.")
                clash = "competitor title"
                continue
        if not clash:
            break
        print(f"[genre_topics] {channel.id}: '{str(raw.get('title'))[:60]}' repeats "
              f"'{str(clash)[:60]}'; writing it again")
        clashes.append(clash)
    else:
        raise RuntimeError(
            f"Every draft repeated an existing story (last: '{str(clash)[:60]}'); no video made"
        )
    key, lesson = _build_lesson(channel, raw, fallback_title=user_prompt[:60])
    if long_form:
        key = f"long_{key}"
    return _save_custom_lesson(channel, key, _reviewed(channel, lesson, long_form, key))


def _draft_script(channel: Channel, user_prompt: str, scenes: int, long_form: bool,
                  avoid: list[str]) -> dict:
    """One finished script draft as JSON; `avoid` lists titles it must not retell."""
    tone = getattr(channel, "tone", "") or GENRE_TONE.get(channel.genre, "engaging and well-paced")
    if long_form:
        format_instructions = (
            f"Write a YouTube long-form script targeting about {max(1, round(scenes * 40 / 160))} minutes of narration. "
            f"Use exactly {scenes} scenes. Each scene line must contain 38-43 words "
            f"(about {scenes * 38}-{scenes * 43} narrated words total). Open with a hook: the first sentence is the most gripping moment or question of the story, no scene-setting, "
            f"keep a clear story or teaching arc, and end with a satisfying takeaway."
        )
    else:
        format_instructions = (
            f"Write a short video script. Use exactly {scenes} scenes. "
            "Each scene line must be one narrated sentence. " + HOOK_RULE
        )
    prompt = (
        f"You are a scriptwriter for a {channel.genre} YouTube channel. Tone: {tone}.\n"
        f"{format_instructions}\nWrite about this idea from the user:\n"
        f"\"{user_prompt}\"\n"
        f"Return ONLY JSON: {{\"title\": str, \"intro\": str, \"outro\": str, "
        f"\"scenes\": [{{\"label\": str, \"line\": str, \"image_prompt\": str}}]}}.\n"
        f"'label' = a 2-4 word on-screen caption. 'image_prompt' = a visual description "
        f"of that scene (scene only, no art-style words)."
        + script_rules(channel)
        + already_exist_note(avoid)
        + _audit_note(channel)
    )
    if is_urdu(channel):
        prompt = prompt.replace(
            '\"line\": str, \"image_prompt\"', '\"line\": str, \"speech\": str, \"image_prompt\"',
        )
    if long_form and scenes > _PART_SCENES:
        raw = _long_script_in_parts(prompt, scenes)
        # At least two parts' worth, or the single-answer path below tries.
        # _complete_long_script is skipped: it trims every script to 24 scenes.
        if len(raw.get("scenes") or []) > _PART_SCENES:
            if _looks_like_instruction_title(str(raw.get("title") or "")):
                raw["title"] = _story_subject(user_prompt, channel.genre)
            return raw
    raw = None
    best_candidate = None
    # Urdu drafts get a second try: the English filler that tops up short
    # English drafts cannot be used in an Urdu video.
    for attempt in range(2 if is_urdu(channel) else 1):
        attempt_prompt = prompt
        if attempt:
            attempt_prompt += (
                "\nIMPORTANT: The previous draft was too short or had the wrong scene count. "
                f"Return exactly {scenes} scenes and at least 720 narrated words across scene lines."
            )
        try:
            candidate = _script_json(attempt_prompt)
        except Exception:
            continue
        if best_candidate is None or len(candidate.get("scenes", [])) > len(best_candidate.get("scenes", [])):
            best_candidate = candidate
        if not long_form:
            raw = candidate
            break
        scene_rows = candidate.get("scenes", [])
        word_count = sum(len(str(scene.get("line", "")).split()) for scene in scene_rows)
        # Accept a scene-count range instead of an exact match: the 5-minute
        # target is really about narrated word count, and Gemini rarely lands
        # on the exact number. A script with 16-24 solid scenes is fine.
        scene_min = max(4, scenes - 4)
        scene_max = scenes + 4
        if scene_min <= len(scene_rows) <= scene_max and word_count >= 720:
            raw = candidate
            break
    if long_form:
        draft = raw or best_candidate or {}
        if not any(str(row.get("line") or "").strip() for row in draft.get("scenes") or []):
            # No script at all came back. Completing "nothing" used to build a
            # five-minute video out of one filler sentence repeated twenty
            # times, titled with the writing instruction itself, and upload it.
            raise RuntimeError("No script could be written (every script provider failed); no video made.")
        # Free providers often stop early. Complete the best draft locally so a
        # valid five-minute job is not discarded only because of word count.
        raw = _complete_long_script(raw or best_candidate or {}, channel, user_prompt, scenes)
    if raw is None:
        # Every provider failed. This used to fail later with "NoneType has no 'get'".
        raise RuntimeError("No script could be written (every script provider failed); no video made.")
    return raw


def _reviewed(channel: Channel, lesson: dict, long_form: bool, key: str) -> dict:
    """F022/F025: repetition fix + fact check before the script is saved; never stops a video."""
    try:
        from .script_review import review_lesson_dict

        return review_lesson_dict(channel, lesson, long_form=long_form, topic_key=key)
    except Exception as exc:
        print(f"[script_review] {channel.id}: review skipped ({exc})")
        return lesson


def _save_custom_lesson(channel: Channel, key: str, lesson: dict) -> str:
    """Add a written script to the channel's custom bank; returns its final key."""
    path = channel.custom_lessons_path
    lessons = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if key in lessons:
        key = f"{key}_{len(lessons) + 1}"
    lessons[key] = lesson
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lessons, indent=2, ensure_ascii=False), encoding="utf-8")
    return key

def load_custom_lessons(channel: Channel) -> dict:
    path = channel.custom_lessons_path
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def load_genre_lessons(channel: Channel) -> dict:
    path = channel.lessons_path
    if path and path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def generate_genre_topics(channel: Channel, count: int = 5, scenes: int = SHORT_SCENES) -> list[str]:
    """Create `count` new genre topics for a channel and save them. Returns new keys.

    scenes controls video length: ~5 scenes ≈ 30 sec, ~40 scenes ≈ 5-7 min.
    """
    # The kids channel has a 1,200-topic bank, but those entries are bare words
    # that all render into the same four sentences. Fresh written topics go
    # alongside them in custom_kids_lessons.json and keep their own narration.
    if channel.builtin:
        lessons = load_custom_lessons(channel)
    else:
        lessons = load_genre_lessons(channel)
    existing_titles = [v.get("title", "") for v in lessons.values()]
    from .topic_similarity import enabled as avoids_covered

    avoid = avoids_covered(channel)
    recent: list[str] = []
    if avoid:
        # What is really on the channel, not only what the bank remembers: a
        # run whose state was never saved left its videos out of the bank.
        from .topic_similarity import recent_titles

        try:
            recent = recent_titles(channel)
        except Exception as exc:
            print(f"[genre_topics] {channel.id}: could not read recent titles ({exc})")
        existing_titles += [t for t in recent[:60] if t not in existing_titles]
    added: list[str] = []
    path = channel.custom_lessons_path if channel.builtin else channel.lessons_path
    path.parent.mkdir(parents=True, exist_ok=True)

    # avoid_covered_subjects: a dropped script (a repeat, a person already in
    # the bank) does not end the day: up to three tries per wanted script.
    # Story Bot Studio (2026-12-04): every channel gets the three tries, so one
    # repeat (a person already in the bank) no longer ends the channel's day.
    for _ in range(count * 3):
        if len(added) >= count:
            break
        try:
            one = _generate_one(channel, existing_titles + added_titles(lessons, added), scenes=scenes)
        except Exception as e:
            print(f"[genre_topics] {channel.id}: generation failed ({e})")
            break
        key = one.pop("_key")
        if recent:
            from .topic_similarity import covered_by

            earlier = covered_by(one.get("title"), recent)
            if earlier:
                print(f"[genre_topics] {channel.id}: '{one.get('title')}' repeats '{earlier}'; skipped")
                existing_titles.append(str(one.get("title") or ""))
                if one.get("source_title"):
                    from .verified_facts import mark_unusable

                    mark_unusable(channel.id, False, str(one["source_title"]))
                continue
        source = str(one.get("source_title") or "").lower()
        if source and any(str(v.get("source_title") or "").lower() == source for v in lessons.values()):
            print(f"[genre_topics] {channel.id}: {one.get('source_title')} is already in the bank; skipped")
            continue
        if key in lessons:
            key = f"{key}_{len(lessons) + 1}"
        one = _reviewed(channel, one, scenes > 2 * SHORT_SCENES, key)
        lessons[key] = one
        existing_titles.append(one["title"])
        added.append(key)
        # Saved after every script: a fact-only channel picks its next person
        # from what the bank file holds, and saving once at the end gave both
        # of a day's Shorts the same person (two "Sojourner Truth" Shorts).
        path.write_text(json.dumps(lessons, indent=2, ensure_ascii=False), encoding="utf-8")

    path.write_text(json.dumps(lessons, indent=2, ensure_ascii=False), encoding="utf-8")
    return added


def added_titles(lessons: dict, keys: list[str]) -> list[str]:
    return [lessons[k]["title"] for k in keys if k in lessons]
