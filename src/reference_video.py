"""Make a video from a link: analyse someone's video, then make our OWN better one.

The owner pastes a link (a YouTube video or Short, or any web page). The bot:

  1. reads it: a YouTube video is WATCHED by Gemini (it accepts public YouTube
     links), so the analysis covers the real hook, pacing and pictures; any
     other page is read as text;
  2. analyses it: the subject, the hook and how strong it is, the structure,
     the pacing, the look, what works and the weak points;
  3. plans our version for this channel: our own title and angle, a stronger
     hook, and a fix for every weak point;
  4. puts it first in the channel's line of next videos (topic_queue, source
     "reference"), or makes it on this PC right away (dashboard "Make now").

Nothing of theirs is reused. Their footage is never downloaded; their lines
are never passed to the script writer (only the analysis is), and the writer
is told to use its own words, its own title and the channel's own style.
Copying a video, even edited, is "reused content" on YouTube: claims, strikes
and no monetization. A subject and a structure are not protected; words and
pictures are.
"""
from __future__ import annotations

import html
import json
import re
import urllib.error
import urllib.request

from .config import settings

_YT_ID = re.compile(r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/))([\w-]{11})")

_ANALYSIS = """You are a YouTube content strategist for the channel "{name}" ({genre}).
Channel tone and rules: {tone}

{source}

Analyse this reference video so our channel can make its OWN, BETTER original video
on the same subject. Do not quote its lines. Answer in JSON only:
{{
 "subject": "the subject in a few words",
 "their_title": "the reference's title, if known",
 "format": "short" or "long",
 "hook": {{"what_it_does": "how the first 3 seconds grab attention",
           "strength": 1-10, "problem": "why it could lose viewers, or empty"}},
 "structure": ["beat 1 (what happens, in a few words)", "beat 2", "..."],
 "pacing": "how fast it moves, how long each shot holds",
 "visual_style": "what is on screen: characters, footage, text, colours",
 "what_works": ["specific things that make people watch", "..."],
 "weak_points": ["specific problems: slow middle, unclear payoff, weak ending, no CTA, ...", "..."],
 "our_video": {{
   "title": "OUR title: clearly different wording, never 3 of their words in a row, max 70 characters",
   "angle": "our own angle or question on this subject, fitting our channel",
   "hook": "our stronger opening line idea (our own words)",
   "beats": ["our beat 1", "our beat 2", "..."],
   "fixes": ["how our video fixes each weak point", "..."]
 }}
}}"""


def youtube_id(url: str) -> str:
    m = _YT_ID.search(url or "")
    return m.group(1) if m else ""


def _seconds(iso: str) -> int:
    m = re.fullmatch(r"P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    return sum(int(v or 0) * k for v, k in zip(m.groups(), (3600, 60, 1))) if m else 0


def _youtube_meta(channel, vid: str) -> dict:
    """Title, description, length and views from the YouTube Data API (our own login)."""
    try:
        from .competitors import _service

        items = _service(channel).videos().list(part="snippet,contentDetails,statistics", id=vid).execute()
        item = (items.get("items") or [{}])[0]
    except Exception as exc:
        print(f"[from-link] could not read the video's details ({exc}); Gemini will still watch it")
        return {}
    snip = item.get("snippet", {})
    return {"title": snip.get("title", ""), "description": (snip.get("description") or "")[:1500],
            "channel": snip.get("channelTitle", ""), "tags": (snip.get("tags") or [])[:15],
            "seconds": _seconds(item.get("contentDetails", {}).get("duration", "")),
            "views": int(item.get("statistics", {}).get("viewCount") or 0)}


def _page_text(url: str) -> tuple[str, str]:
    """(title, visible text) of an ordinary web page."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; story-bot)"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read(2_000_000).decode(resp.headers.get_content_charset() or "utf-8", "replace")
    title = html.unescape((re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I) or [None, ""])[1]).strip()
    raw = re.sub(r"<(script|style|noscript|svg|nav|footer|header)\b.*?</\1>", " ", raw, flags=re.S | re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    return title, re.sub(r"\s+", " ", text).strip()[:12000]


def _watch(vid: str, prompt: str) -> dict:
    """Gemini watches the public YouTube video itself (picture and sound)."""
    from .genre_topics import _extract_json, gemini_keys, gemini_request

    # Models that can watch a YouTube link; the older 2.5 ones are closed to new keys.
    models = list(dict.fromkeys(["gemini-3.5-flash", "gemini-3.5-flash-lite", settings.gemini_model]))
    body = json.dumps({
        "contents": [{"parts": [{"file_data": {"file_uri": f"https://www.youtube.com/watch?v={vid}"}},
                                {"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.6,
                             "mediaResolution": "MEDIA_RESOLUTION_LOW"},
    }).encode("utf-8")
    errors = []
    for model in models:
        for key in gemini_keys():
            try:
                with urllib.request.urlopen(gemini_request(model, key, body), timeout=300) as resp:
                    payload = json.loads(resp.read())
                return _extract_json(payload["candidates"][0]["content"]["parts"][0]["text"])
            except urllib.error.HTTPError as exc:
                errors.append(f"{model}: HTTP {exc.code}")
                if exc.code == 503:     # busy for a moment: once more after a pause
                    import time

                    time.sleep(8)
                    try:
                        with urllib.request.urlopen(gemini_request(model, key, body), timeout=300) as resp:
                            payload = json.loads(resp.read())
                        return _extract_json(payload["candidates"][0]["content"]["parts"][0]["text"])
                    except Exception:
                        pass
            except Exception as exc:
                errors.append(f"{model}: {str(exc)[:80]}")
    raise RuntimeError("Gemini could not watch the video (" + "; ".join(errors[-3:]) + ")")


def analyse(channel, url: str) -> dict:
    """The analysis and our plan; "watched" says whether the video itself was seen."""
    url = (url or "").strip()
    if not re.match(r"https?://", url):
        raise ValueError("Paste a full link that starts with https://")
    fmt = dict(name=channel.name, genre=channel.genre, tone=(channel.tone or "as the channel always is")[:600])
    vid = youtube_id(url)
    meta, watched, result = {}, False, None
    if vid:
        meta = _youtube_meta(channel, vid)
        known = (f"Known details: title \"{meta.get('title', '')}\", {meta.get('seconds', 0)} s long, "
                 f"{meta.get('views', 0):,} views.") if meta else ""
        try:
            result = _watch(vid, _ANALYSIS.format(source="The reference video is attached. " + known, **fmt))
            watched = True
        except Exception as exc:
            print(f"[from-link] {exc}; analysing from its title and description instead")
        if result is None:
            if not meta:
                raise RuntimeError("Could not watch the video or read its details; is it public?")
            source = (f"The reference video (could not be watched; judge from these): title \"{meta['title']}\", "
                      f"{meta['seconds']} s, {meta['views']:,} views, tags {meta['tags']}.\n"
                      f"Description: {meta['description']}")
    else:
        title, text = _page_text(url)
        if len(text) < 200:
            raise RuntimeError("That page has almost no readable text.")
        meta = {"title": title}
        source = f"The reference is a web page titled \"{title}\". Its text:\n{text}"
    if result is None:
        from .genre_topics import _script_json

        result = _script_json(_ANALYSIS.format(source=source, **fmt))
    if not isinstance(result, dict) or not (result.get("our_video") or {}).get("title"):
        raise RuntimeError("The analysis came back without a plan; try again.")
    result["their_title"] = meta.get("title") or result.get("their_title", "")
    if meta.get("seconds"):
        result["format"] = "short" if meta["seconds"] <= 180 or "/shorts/" in url else "long"
    result.update(url=url, watched=watched, views=meta.get("views", 0), seconds=meta.get("seconds", 0))
    _keep_title_ours(result)
    return result


def _keep_title_ours(result: dict) -> None:
    """Our title must not repeat theirs (same check as the competitor topics)."""
    from .competitors import too_similar

    ours, theirs = result["our_video"]["title"], result.get("their_title") or ""
    if theirs and too_similar(ours, theirs):
        angle = (result["our_video"].get("angle") or "").strip().rstrip("?.")
        result["our_video"]["title"] = (angle[:68] + ("?" if "?" in result["our_video"].get("angle", "") else "")) \
            if angle and not too_similar(angle, theirs) else f"The Real Reason Behind {result.get('subject', ours)}"[:70]


def brief(item: dict) -> str:
    """What the script writer gets for a queued "reference" topic: the analysis, never their lines."""
    ref = item.get("ref") or {}
    plan = ref.get("our_video") or {}
    lines = [f"\nMAKE THIS VIDEO (the owner sent a reference video; ours must be ORIGINAL and BETTER): {item['title']}."]
    if plan.get("angle"):
        lines.append(f"Our angle: {plan['angle']}")
    if item.get("hook") or plan.get("hook"):
        lines.append(f"Open with this hook, in your own words: {item.get('hook') or plan['hook']}")
    if ref.get("style"):
        lines.append(f"Picture each scene in this look (the same kind of animation, drawn our own way): {ref['style']}")
    if plan.get("beats"):
        lines.append("Our beats, in order: " + " | ".join(str(b) for b in plan["beats"][:10]))
    if ref.get("what_works"):
        lines.append("What made the reference work (use the idea, not its words): "
                     + "; ".join(str(w) for w in ref["what_works"][:5]))
    if plan.get("fixes") or ref.get("weak_points"):
        lines.append(("How ours does better: " if plan.get("fixes") else "Its weak points, which ours must avoid: ")
                     + "; ".join(str(w) for w in (plan.get("fixes") or ref.get("weak_points"))[:5]))
    lines.append("Rules: every line is ours, from well-known facts; never invent study names, numbers or named effects; "
                 "never quote, retell or summarise the reference; "
                 "never mention it or any other channel; the title stays our own; all the channel rules above apply.")
    return "\n".join(lines) + "\n"


def short_summary(result: dict) -> str:
    hook = result.get("hook") or {}
    plan = result.get("our_video") or {}
    weak = "; ".join(str(w) for w in (result.get("weak_points") or [])[:3])
    return (f"{'Watched' if result.get('watched') else 'Read'} \"{(result.get('their_title') or result.get('subject', ''))[:60]}\": "
            f"hook {hook.get('strength', '?')}/10. Weak points: {weak or 'none found'}. "
            f"Ours: \"{plan.get('title', '')}\"")


def queue_from_link(channel, url: str, kind: str = "") -> tuple[dict, str]:
    """Analyse the link and put our video first in the channel's line (on GitHub)."""
    from . import ai_studio, topic_queue

    result = analyse(channel, url)
    kind = kind if kind in ("short", "long") else (result.get("format") if result.get("format") in ("short", "long") else "any")
    ai_studio._save(channel.id, "reference_analysis", result, target=url, title=result["our_video"]["title"])
    msg = topic_queue.add(channel.id, result["our_video"]["title"], hook=result["our_video"].get("hook", ""),
                          kind=kind, source="reference", from_title=result.get("their_title", ""),
                          extra={"ref": _for_queue(result)}, first=True)
    return result, msg


def _for_queue(result: dict) -> dict:
    """The parts of the analysis the writer needs, kept small for the queue file."""
    keep = {k: result.get(k) for k in ("subject", "what_works", "weak_points", "url")}
    keep["style"] = result.get("visual_style", "")
    keep["our_video"] = {k: (result.get("our_video") or {}).get(k) for k in ("angle", "hook", "beats", "fixes")}
    for part in (keep, keep["our_video"]):
        for k, v in part.items():
            if isinstance(v, list):
                part[k] = [str(x)[:200] for x in v[:10]]
            elif isinstance(v, str):
                part[k] = v[:300]
    return keep


# ------------------------------------------------------------ a whole channel

_CHANNEL = """You are a YouTube growth strategist. Study this channel so our channel "{name}"
({genre}; tone: {tone}) can make its OWN, BETTER videos in the same kind of animation,
on subjects its audience clearly wants.

THE CHANNEL: {title} ({subs} subscribers). {about}
Its latest {n} videos (title | views | length | days old), best first:
{rows}
Median views: {median:,}. Shorts share: {shorts}%. Uploads: about {per_week} per week.

What a viewer sees in its best videos (watched by AI):
{watched}

Our video engines (pick the ONE closest to their animation): {engines}

Answer in JSON only:
{{
 "niche": "what the channel is about, for whom",
 "visual_style": "their animation look in concrete words (characters, colours, backgrounds, text, motion)",
 "engine": "one of: {engine_keys}",
 "engine_why": "why that engine is the closest match, and what will look different",
 "hook_patterns": ["how their best videos open", "..."],
 "title_patterns": ["title formulas that win for them", "..."],
 "what_works": ["what makes their best videos win", "..."],
 "weak_points": ["channel-level weaknesses we can beat: weak hooks, slow pacing, gaps in topics, no payoff, irregular uploads, poor titles ...", "..."],
 "our_videos": [
   {{"title": "OUR title: own wording, never 3 of their words in a row, max 70 chars",
     "kind": "short" or "long",
     "angle": "our own angle", "hook": "our opening line idea (own words)",
     "beats": ["beat 1", "beat 2", "..."],
     "fixes": ["how this video beats their weak points", "..."]}}
 ]
}}
Give {count} videos in "our_videos", each on a subject their audience wants (from their best videos)
but told our own way; never a retelling of one of their videos."""


def _median(values: list[int]) -> int:
    values = sorted(values)
    return values[len(values) // 2] if values else 0


def analyse_channel(channel, url: str, count: int = 5) -> dict:
    """A whole channel: its best videos, look, hooks and weak points, and our plans."""
    from datetime import datetime, timezone

    from .channel_factory import VISUALS
    from .competitors import _resolve, _service

    youtube = _service(channel)
    item = _resolve(youtube, url)
    if not item:
        raise RuntimeError("Could not find that YouTube channel; paste its link or @handle.")
    snip, stats = item.get("snippet", {}), item.get("statistics", {})
    uploads = item.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    ids = [x["contentDetails"]["videoId"] for x in youtube.playlistItems().list(
        part="contentDetails", playlistId=uploads, maxResults=50).execute().get("items", [])]
    videos = []
    for start in range(0, len(ids), 50):
        for v in youtube.videos().list(part="snippet,contentDetails,statistics",
                                       id=",".join(ids[start:start + 50])).execute().get("items", []):
            published = datetime.fromisoformat(v["snippet"]["publishedAt"].replace("Z", "+00:00"))
            videos.append({"id": v["id"], "title": v["snippet"]["title"],
                           "views": int(v.get("statistics", {}).get("viewCount") or 0),
                           "seconds": _seconds(v["contentDetails"].get("duration", "")),
                           "days": max(1, (datetime.now(timezone.utc) - published).days)})
    if not videos:
        raise RuntimeError("That channel has no public videos to learn from.")
    best = sorted(videos, key=lambda v: v["views"] / v["days"] ** 0.5, reverse=True)
    span = max(v["days"] for v in videos) or 1
    watched = []
    for v in best[:2]:
        try:
            r = _watch(v["id"], _ANALYSIS.format(
                name=channel.name, genre=channel.genre, tone=(channel.tone or "")[:300],
                source=f"The reference video is attached (\"{v['title']}\", {v['views']:,} views)."))
            watched.append({"title": v["title"], "hook": r.get("hook"), "visual_style": r.get("visual_style"),
                            "pacing": r.get("pacing"), "what_works": r.get("what_works"),
                            "weak_points": r.get("weak_points")})
        except Exception as exc:
            print(f"[from-link] could not watch '{v['title'][:50]}': {exc}")
    engines = dict(VISUALS) | {"map": "The story drawn on a satellite map"}
    prompt = _CHANNEL.format(
        name=channel.name, genre=channel.genre, tone=(channel.tone or "as the channel always is")[:400],
        title=snip.get("title", ""), subs=stats.get("subscriberCount", "?"),
        about=(snip.get("description") or "")[:400].replace("\n", " "), n=len(videos),
        rows="\n".join(f"- {v['title']} | {v['views']:,} | {v['seconds']} s | {v['days']}" for v in best[:30]),
        median=_median([v["views"] for v in videos]),
        shorts=round(100 * sum(v["seconds"] <= 180 for v in videos) / len(videos)),
        per_week=round(7 * len(videos) / span, 1),
        watched=json.dumps(watched, ensure_ascii=False)[:5000] or "(could not watch; judge from titles)",
        engines="; ".join(f"{k}: {d}" for k, d in engines.items()), engine_keys=", ".join(engines), count=count)
    from .genre_topics import _script_json

    result = _script_json(prompt)
    plans = [p for p in (result.get("our_videos") or []) if isinstance(p, dict) and p.get("title")]
    if not plans:
        raise RuntimeError("The analysis came back without video plans; try again.")
    from .competitors import too_similar

    plans = [p for p in plans if not any(too_similar(p["title"], v["title"]) for v in videos)] or plans[:0]
    if not plans:
        raise RuntimeError("Every planned title repeated one of theirs; try again.")
    result["our_videos"] = plans[:count]
    if result.get("engine") not in engines:
        result["engine"] = channel.visuals or "stock"
    result.update(url=url, kind="channel", watched=bool(watched), their_title=snip.get("title", ""),
                  subscribers=stats.get("subscriberCount", ""), median_views=_median([v["views"] for v in videos]),
                  top=[{k: v[k] for k in ("id", "title", "views", "seconds")} for v in best[:5]],
                  target_visuals=channel.visuals or "stock")
    return result


def plan_item(result: dict, plan: dict) -> dict:
    """A queue item (title, hook, kind, ref) for one of our planned videos."""
    ref = {"subject": result.get("niche", ""), "what_works": result.get("what_works") or [],
           "weak_points": result.get("weak_points") or [], "url": result.get("url", ""),
           "style": result.get("visual_style", ""),
           "our_video": {k: plan.get(k) for k in ("angle", "hook", "beats", "fixes")}}
    for part in (ref, ref["our_video"]):
        for k, v in part.items():
            if isinstance(v, list):
                part[k] = [str(x)[:200] for x in v[:8]]
            elif isinstance(v, str):
                part[k] = v[:300]
    return {"title": plan["title"][:100], "hook": plan.get("hook", ""),
            "kind": plan.get("kind") if plan.get("kind") in ("short", "long") else "short", "ref": ref}


def queue_channel_plans(channel, result: dict) -> str:
    """All planned videos go first in the channel's line, in order (one GitHub write each)."""
    from . import topic_queue

    added = 0
    for plan in reversed(result["our_videos"]):
        item = plan_item(result, plan)
        topic_queue.add(channel.id, item["title"], hook=item["hook"], kind=item["kind"], source="reference",
                        from_title=result.get("their_title", ""), extra={"ref": item["ref"]}, first=True)
        added += 1
    return f"{added} videos put first in {channel.name}'s line; the daily runs make them one by one."


def is_channel_link(url: str) -> bool:
    return not youtube_id(url) and bool(re.search(r"youtube\.com/(@|channel/|c/|user/)|^@", url.strip()))


# ------------------------------------------------------------ a new channel like it

def new_channel_from_analysis(result: dict) -> str:
    """A NEW channel of ours in the analysed channel's niche and kind of animation:
    our own name and voice, its best subjects as the first topics, and the
    analysed channel as a competitor to keep learning from. Returns the new id.

    The channel then needs its YouTube account connected on the dashboard (and
    "Send to GitHub") before the daily runs make its videos."""
    from .channel_factory import VISUALS, _load_config, _save_config, create_channel, design_channel

    topic = f"{result.get('niche', '')} Look: {result.get('visual_style', '')}"[:200]
    spec = design_channel(topic)
    engine = result.get("engine") or ""
    if engine in VISUALS:
        spec["visuals"] = engine
    plans = [p.get("title") for p in result.get("our_videos") or [] if isinstance(p, dict) and p.get("title")]
    spec["first_topics"] = (plans + spec.get("first_topics", []))[:10]
    from .competitors import too_similar

    if too_similar(spec["name"], result.get("their_title") or "~"):
        raise RuntimeError("The planned name is too close to theirs; try again.")
    channel_id = create_channel(spec)
    config = _load_config()
    for row in config.get("channels", []):
        if row.get("id") == channel_id:
            if engine == "stick":
                row["thumbnail_style"] = "stick"
            row["competitors"] = [result.get("url", "")] if result.get("url") else []
            row["seo_notes"] = [f"Title formula: {t}" for t in (result.get("title_patterns") or [])[:3]] + \
                               [f"Beat this weak point: {w}" for w in (result.get("weak_points") or [])[:3]]
    _save_config(config)
    return channel_id
