"""SEO Expert, part 3: the YouTube channel's own page settings.

After each channel audit (ai_studio.seo_audit) the SEO Expert rewrites what
YouTube's API lets a channel's owner change on the channel itself:

  description        the About text (first 150 characters carry the search
                     words, then what the channel is, the upload rhythm, a
                     subscribe line); kept under 1000 characters
  keywords           the channel tags (YouTube's "channel keywords")
  country            the channel's country ("US" when it has none)
  defaultLanguage    the channel's language
  unsubscribedTrailer  the video shown to visitors who are not subscribed:
                     our most-viewed public video

Never changed: the channel name and handle (the API cannot), the profile
picture, the Google account, its email and its password.

Every change is saved (ai_studio kind "channel_profile") with the values it
replaced, so the dashboard can show it and put the old ones back (restore).
CHANNEL_PROFILE_SEO=off turns it off. The channel's login needs the
youtube.force-ssl permission, which every channel connected from the
dashboard has; an older login is told to reconnect.
"""
from __future__ import annotations

import os
import re

FIELDS = ("description", "keywords", "country", "defaultLanguage", "unsubscribedTrailer")


def enabled() -> bool:
    return (os.getenv("CHANNEL_PROFILE_SEO") or "on").strip().lower() not in ("off", "false", "0", "no")


def _service(channel):
    from .youtube_upload import _youtube

    return _youtube(channel.client_secret_path, channel.token_path)


def current(channel) -> tuple[dict, dict]:
    """(the channel item, its brandingSettings.channel) as YouTube has them now."""
    items = _service(channel).channels().list(part="snippet,brandingSettings", mine=True).execute().get("items") or []
    if not items:
        raise RuntimeError("no YouTube channel on this login")
    item = items[0]
    return item, dict((item.get("brandingSettings") or {}).get("channel") or {})


def _keywords_text(words: list[str]) -> str:
    """YouTube's format: space-separated, a phrase in quotes; at most 500 characters."""
    out, seen = [], set()
    for w in words:
        w = re.sub(r'[<>"]', "", str(w)).strip()
        if not w or w.lower() in seen:
            continue
        seen.add(w.lower())
        piece = f'"{w}"' if " " in w else w
        if len(" ".join(out + [piece])) > 480:
            break
        out.append(piece)
    return " ".join(out)


def _rhythm(channel) -> str:
    per_day = int(getattr(channel, "topics_per_day", 0) or 0)
    days = list(getattr(channel, "long_days", ()) or ())
    shorts = f"{per_day} Shorts every day" if per_day else "new Shorts often"
    return shorts + (f", a long video every {', '.join(days)}" if days else ", long videos too")


def plan(channel, audit: dict, now: dict, videos: list[dict]) -> dict:
    """The new values, written by the AI from the audit; only fields that change."""
    from .ai_studio import _ai, _channel_brief
    from .language import channel_language

    lang = channel_language(channel)
    terms = [k.get("term") if isinstance(k, dict) else k for k in audit.get("keywords") or []]
    locked_about = str(getattr(channel, "about_text", "") or "").strip()
    locked_tags = [str(k) for k in (getattr(channel, "channel_keywords", ()) or ())]
    # Owner-approved text is put on the page as it is; the AI writes only what
    # is not locked (Atlas Novera brief, 2026-12-09).
    result = {"description": locked_about, "keywords": locked_tags} if locked_about and locked_tags else _ai(
        f"{_channel_brief(channel)}\nChannel tone: {getattr(channel, 'tone', '')[:300]}\n"
        f"Upload rhythm (state it truthfully): {_rhythm(channel)}\n"
        f"The channel's About text now:\n{(now.get('description') or '(empty)')[:1200]}\n\n"
        f"Search terms from this week's SEO audit: {', '.join(str(t) for t in terms[:15])}\n"
        f"Audit summary: {str(audit.get('summary', ''))[:500]}\n\n"
        "Write this YouTube channel's About text and channel tags for search. Rules:\n"
        "- the first 150 characters say what the channel is with the 2-3 strongest search terms, naturally;\n"
        "- then what viewers get, how often new videos come, and one line asking them to subscribe;\n"
        "- 500-900 characters, plain text, no < or >, no hashtags walls, no made-up numbers, "
        "no other channel names, no promises the channel cannot keep;\n"
        f"- written in the channel's language ({lang});\n"
        "- tags: 10-15 search phrases real viewers type, most important first.\n"
        'Return JSON only: {"description": "...", "keywords": ["...", "..."]}', strong=True)
    new: dict = {}
    desc = locked_about or re.sub(r"[<>]", "", str(result.get("description") or "")).strip()[:1000]
    if (len(desc) >= 120 or locked_about) and desc != (now.get("description") or "").strip():
        new["description"] = desc
    kw = _keywords_text(locked_tags or (list(result.get("keywords") or []) + list(getattr(channel, "keywords", ()) or ())))
    if kw and kw != (now.get("keywords") or ""):
        new["keywords"] = kw
    if not now.get("country"):
        new["country"] = "PK" if lang == "ur" else "US"
    want_lang = "ur" if lang == "ur" else "en"
    if now.get("defaultLanguage") != want_lang:
        new["defaultLanguage"] = want_lang
    public = [v for v in videos if v.get("privacy") == "public"]
    if public:
        best = max(public, key=lambda v: v.get("views", 0))
        if best["id"] != now.get("unsubscribedTrailer") and best.get("views", 0) > 0:
            new["unsubscribedTrailer"] = best["id"]
    return new


def _write(channel, item: dict, now: dict, values: dict) -> None:
    """channels.update replaces all of brandingSettings.channel: send the whole of it."""
    body_channel = {k: v for k, v in now.items() if k != "title"} | values
    _service(channel).channels().update(
        part="brandingSettings", body={"id": item["id"], "brandingSettings": {"channel": body_channel}}).execute()


def apply_audit(channel, audit: dict) -> dict:
    """Update the channel page from the audit; returns what changed (and the old values)."""
    from .ai_studio import _save, our_videos

    if not enabled():
        return {"changed": [], "skipped": "CHANNEL_PROFILE_SEO is off"}
    try:
        item, now = current(channel)
        try:
            videos = our_videos(channel, 30)
        except Exception:
            videos = []
        new = plan(channel, audit, now, videos)
        if not new:
            out = {"changed": [], "note": "the channel page already matches the audit"}
        else:
            _write(channel, item, now, new)
            out = {"changed": sorted(new), "new": new, "old": {k: now.get(k, "") for k in new},
                   "channel_title": item.get("snippet", {}).get("title", "")}
    except Exception as exc:
        text = str(exc)
        hint = (" Reconnect this channel's YouTube on the dashboard (Connections) to give the bot permission "
                "to edit the channel page." if "insufficient" in text.lower() or "403" in text else "")
        out = {"changed": [], "error": text[:300] + hint}
    _save(channel.id, "channel_profile", out)
    print(f"[seo] {channel.id}: channel page: {', '.join(out.get('changed') or []) or out.get('error') or out.get('note')}")
    return out


def restore(channel, record: dict) -> list[str]:
    """Put back the values a saved change replaced."""
    old = record.get("old") or {}
    if not old:
        return []
    item, now = current(channel)
    _write(channel, item, now, {k: v for k, v in old.items() if k in FIELDS})
    from .ai_studio import _save

    _save(channel.id, "channel_profile", {"changed": sorted(old), "new": old, "old": {k: now.get(k, "") for k in old},
                                          "restored": True})
    return sorted(old)
