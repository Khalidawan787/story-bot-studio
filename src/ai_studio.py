"""AI Studio: a senior SEO expert, a thumbnail designer and a competitor analyst.

Three dashboard tabs work per channel through this module:

SEO Expert
  seo_audit(channel)            the channel as a whole: score, problems with fixes,
                                keywords to target, next topics with their hook
  seo_for_video(channel, vid)   3 titles, description, tags, hashtags for one video;
                                apply_seo() puts the chosen ones on YouTube
Thumbnail Studio
  design_variants(...)          cards in the channel's own designed style, drawn
                                from the video's title (and an optional direction)
  redraw(...)                   the same picture with an edited headline
  set_on_youtube(...)           checked: card shape must fit the video
Competitors
  competitor_hooks(channel)     hook patterns, title formulas, gaps and original
                                hooks for us, from the competitors' best videos

What is read from a competitor is public: titles, the start of descriptions,
tags, views. Nothing of theirs is copied; the analyst is told to learn the
pattern and write our own lines (src/competitors.py has the same rule).

Results are kept in the ai_studio table so the tabs show the latest ones.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .config import settings

STUDIO_DIR = settings.root / "runs" / "thumb_studio"


# ------------------------------------------------------------------ storage

def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS ai_studio (
        id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, kind TEXT NOT NULL,
        target TEXT, title TEXT, result TEXT NOT NULL, created_at TEXT NOT NULL)""")
    return conn


def _save(channel_id: str, kind: str, result: dict, target: str = "", title: str = "") -> int:
    conn = _conn()
    try:
        cur = conn.execute(
            "INSERT INTO ai_studio (channel, kind, target, title, result, created_at) VALUES (?,?,?,?,?,?)",
            (channel_id, kind, target, title, json.dumps(result, ensure_ascii=False),
             datetime.now(timezone.utc).isoformat(timespec="seconds")))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def latest(channel_id: str, kind: str, limit: int = 1, target: str | None = None) -> list[dict]:
    conn = _conn()
    try:
        sql = "SELECT * FROM ai_studio WHERE channel = ? AND kind = ?"
        params: list = [channel_id, kind]
        if target is not None:
            sql += " AND target = ?"
            params.append(target)
        rows = conn.execute(sql + " ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        item = dict(row)
        item["result"] = json.loads(item["result"])
        out.append(item)
    return out


# The SEO expert asks the stronger Gemini Flash first (more judgement, a little
# slower); the usual model order follows if it is unavailable.
SEO_MODELS = ["gemini-flash-latest"]


def _ai(prompt: str, strong: bool = False) -> dict:
    from .genre_topics import _script_json

    return _script_json(prompt, prefer_models=SEO_MODELS if strong else None)


def _seeds(text: str) -> list[str]:
    """Search phrases to ask YouTube's suggestions about, from a title or keyword."""
    core = re.sub(r"\s*[|:–—]\s.*$", "", str(text or "")).lower()
    lead = {"why", "how", "what", "when", "where", "who", "do", "does", "did", "can", "could", "would",
            "will", "is", "are", "was", "the", "a", "an"}
    words = [w for w in re.findall(r"[a-z0-9']+", core) if w not in {"the", "a", "an", "of"}]
    while words and words[0] in lead:     # "Why Tree Kangaroos ..." -> "tree kangaroos ..."
        words.pop(0)
    subject = " ".join(words[:2])
    singular = subject[:-1] if subject.endswith("s") and not subject.endswith("ss") else ""
    seeds = [subject, singular, " ".join(words[:3]), f"why {subject}" if subject else ""]
    return [x for x in dict.fromkeys(seeds) if len(x) > 3]


def _data_block(summary: dict | None, demand: dict, titles: dict | None = None) -> tuple[str, dict]:
    """The real numbers for the prompt, and what was used (shown on the tab)."""
    used = {"analytics": summary is not None, "search_terms": [], "ctr": None, "keywords": demand, "notes": []}
    parts = []
    if summary:
        titles = titles or {}
        lines = [f"- {v.get('video')} \"{titles.get(v.get('video'), '')[:60]}\": {v.get('views')} views, {float(v.get('averageViewPercentage') or 0):.0f}% watched, "
                 f"{v.get('averageViewDuration')} s average, +{v.get('subscribersGained')} subs"
                 for v in summary.get("videos", [])[:20]]
        parts.append("YouTube Analytics, last 28 days, per video id:\n" + "\n".join(lines))
        terms = [(t.get("insightTrafficSourceDetail"), t.get("views")) for t in summary.get("search_terms", [])]
        used["search_terms"] = terms
        if terms:
            parts.append("What viewers searched on YouTube to find this channel (views):\n" +
                         "\n".join(f"- {t} ({n})" for t, n in terms))
        if summary.get("traffic"):
            parts.append("Traffic sources (views): " + ", ".join(
                f"{t.get('insightTrafficSourceType')} {t.get('views')}" for t in summary["traffic"]))
        if summary.get("ctr"):
            used["ctr"] = summary["ctr"]
            parts.append("Impressions and click-through rate per video id:\n" + "\n".join(
                f"- {r.get('video')}: {r.get('videoThumbnailImpressions')} impressions, "
                f"{float(r.get('videoThumbnailImpressionsClickRate') or 0):.1f}% CTR" for r in summary["ctr"][:20]))
        used["notes"] = summary.get("notes", [])
    else:
        parts.append("YouTube Analytics is not connected for this channel: no watch time, retention, "
                     "search terms or CTR are known. Say which advice would change with that data.")
    if demand:
        parts.append("What people really type in YouTube search (autocomplete; shows demand, not volume):\n" +
                     "\n".join(f"- '{seed}': " + "; ".join(found) for seed, found in demand.items()))
    return "\n\n".join(parts), used


def _channel_brief(channel) -> str:
    from .language import channel_language

    keywords = ", ".join(list(getattr(channel, "keywords", ()) or ())[:12])
    return (f'Channel "{channel.name}" ({channel.id}): genre "{getattr(channel, "genre", "")}", '
            f"language {channel_language(channel)}, audience {getattr(channel, 'audience', '') or 'general'}, "
            f"current keywords: {keywords or 'none set'}.")


# ------------------------------------------------------------------ our videos

def _duration(value: str) -> int:
    match = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value or "")
    if not match:
        return 0
    d, h, m, s = (int(x or 0) for x in match.groups())
    return ((d * 24 + h) * 60 + m) * 60 + s


def our_videos(channel, limit: int = 25) -> list[dict]:
    """This channel's latest uploads with title, description, tags and numbers (YouTube API)."""
    from .youtube_upload import _youtube

    youtube = _youtube(channel.client_secret_path, channel.token_path)
    items = youtube.channels().list(part="contentDetails", mine=True).execute().get("items") or []
    if not items:
        return []
    uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    listed = youtube.playlistItems().list(part="contentDetails", playlistId=uploads,
                                          maxResults=min(50, limit)).execute()
    ids = [i["contentDetails"]["videoId"] for i in listed.get("items", [])]
    if not ids:
        return []
    details = youtube.videos().list(part="snippet,statistics,contentDetails,status", id=",".join(ids)).execute()
    out = []
    for v in details.get("items", []):
        stats, snip = v.get("statistics", {}), v["snippet"]
        short = 0 < _duration(v["contentDetails"].get("duration", "")) <= 180
        out.append({
            "id": v["id"], "title": snip.get("title", ""), "description": snip.get("description", ""),
            "tags": snip.get("tags") or [], "published": snip.get("publishedAt", ""),
            "views": int(stats.get("viewCount", 0) or 0), "likes": int(stats.get("likeCount", 0) or 0),
            "comments": int(stats.get("commentCount", 0) or 0), "short": short,
            "privacy": v.get("status", {}).get("privacyStatus", ""),
            "thumb": f"https://i.ytimg.com/vi/{v['id']}/{'sardefault' if short else 'mqdefault'}.jpg",
        })
    return out


def _video(channel, video_id: str) -> dict:
    for v in our_videos(channel, 50):
        if v["id"] == video_id:
            return v
    raise ValueError("That video is not among this channel's latest 50 uploads.")


# ------------------------------------------------------------------ SEO expert

_SEO_RULES = (
    "You are a senior YouTube SEO strategist with 10+ years growing channels in this niche. "
    "Be specific to THIS channel and its numbers; no generic advice that fits any channel. "
    "Titles: under 70 characters, the main keyword early, a clear curiosity gap or benefit, no clickbait "
    "the video does not deliver, no ALL CAPS sentences. Description: the first 150 characters carry the "
    "keyword and the hook (they show in search). Tags: 10-15, specific first then broad, total under 450 "
    "characters. Hashtags: 3, relevant. Never invent facts about the video's content. Topic and hook "
    "ideas must be truthful: no conspiracy framing ('they are hiding…'), no invented events, and "
    "speculation framed as a question ('Could…'). "
    "Write in the channel's language."
)


# How many of the weakest uploads get a rewrite draft with each audit.
FIX_DRAFTS = 3


def _claim_sources(videos: list[dict]) -> dict[str, str]:
    """Wikipedia text for uploads whose title makes a strong claim, so the
    scorecard checks the claim against the source (video id -> article text)."""
    from urllib.parse import unquote

    from .seo_scorecard import _CLAIM_WORDS

    out: dict[str, str] = {}
    for v in videos:
        if not any(re.search(rf"\b{re.escape(c)}\b", v["title"].lower()) for c in _CLAIM_WORDS):
            continue
        match = re.search(r"en\.wikipedia\.org/wiki/([^\s)]+)", v.get("description") or "")
        if not match:
            continue
        try:
            from .verified_facts import fetch_article

            out[v["id"]] = fetch_article(unquote(match.group(1)).replace("_", " ")).text
        except Exception as exc:
            print(f"[seo] source for {v['id']} unavailable: {exc}")
    return out


def seo_audit(channel) -> dict:
    """Review the whole channel: what works, what to fix, keywords and next topics."""
    from .competitors import overview

    from .language import channel_language
    from .seo_data import analytics_summary, keyword_demand

    videos = our_videos(channel, 30)
    ours = "\n".join(f"- {v['id']} | {'Short' if v['short'] else 'Long '} | {v['views']} views | "
                     f"{len(v['tags'])} tags | {v['title']}" for v in videos) or "- (no uploads yet)"
    try:
        summary = analytics_summary(channel)
    except Exception as exc:
        print(f"[seo] analytics unavailable: {exc}")
        summary = None
    seeds = list(getattr(channel, "keywords", ()) or ())[:6] or [str(getattr(channel, "genre", ""))]
    demand = keyword_demand(seeds, channel_language(channel))
    data, used = _data_block(summary, demand, {v["id"]: v["title"] for v in videos})
    theirs = "\n".join(f"- {v['ratio']}x their usual | {v['views']} views | {v['title']}"
                       for v in overview(channel.id, 20)["videos"]) or "- (no competitors set)"
    # Measured checks on every upload's title, description and tags
    # (seo_scorecard.py): the score comes from these, not from the AI.
    from .seo_scorecard import audit as score_uploads, prompt_block

    card = score_uploads(channel, videos, _claim_sources(videos))
    result = _ai(
        f"{_SEO_RULES}\n\n{_channel_brief(channel)}\n\nOur latest videos (views so far):\n{ours}\n\n"
        f"{prompt_block(card)}\n\n"
        f"Competitors' best recent videos (views per day against their usual):\n{theirs}\n\n{data}\n\n"
        "Audit this channel's YouTube SEO. Base every point on the numbers above and name them "
        "(a video by its TITLE, a search term, a % watched); where a number is missing, say so instead "
        "of guessing. Impressions and click-through rate are not available unless listed above. "
        "Start from the measured checks: the biggest point losses are the first problems. Mark each "
        "problem as 'observed' (the data above shows it) or 'hypothesis' (a likely cause to test), and "
        "never present a hypothesis as fact. Do not invent search volumes or retention numbers. "
        "Return JSON only:\n"
        '{"score": <0-100>, "summary": "<3 sentences>", '
        '"strengths": ["..."], '
        '"problems": [{"issue": "...", "kind": "observed|hypothesis", "evidence": "<the number or video>", '
        '"why": "...", "fix": "..."}], '
        '"keywords": [{"term": "...", "intent": "what the viewer wants", "use_in": "title|tags|description"}], '
        '"topics": [{"title": "<our original title>", "why": "<evidence from the data above>", '
        '"search_intent": "...", "hook": "<first spoken line>"}], '
        '"title_formulas": ["<pattern with an example>"]}\n'
        "Give 5-8 problems, 10-15 keywords, 8 topics, 4 title formulas.", strong=True)
    result["videos_seen"] = len(videos)
    result["data_used"] = used
    result["ai_score"] = result.get("score")
    if card.get("score") is not None:
        result["score"] = card["score"]
    result["scorecard"] = {**card, "videos": card["videos"][:30]}
    # Ready-to-approve rewrites for the weakest uploads; nothing goes to
    # YouTube until the owner presses Apply on the video's SEO card.
    result["fix_drafts"] = []
    for row in [r for r in card["videos"] if r["score"] < 70][:FIX_DRAFTS]:
        try:
            draft = seo_for_video(channel, row["id"])
            result["fix_drafts"].append({"id": row["id"], "title": row["title"],
                                         "before": row["score"], "after": (draft.get("checks") or {}).get("after")})
        except Exception as exc:
            print(f"[seo] no draft for {row['id']}: {exc}")
    # The fixable points go into the channel's settings (seo_apply.py).
    try:
        from .seo_apply import apply_audit

        result["applied"] = apply_audit(channel, result)
    except Exception as exc:
        print(f"[seo] audit not applied: {exc}")
    # The channel's own page: About text, channel tags, country, language, trailer.
    try:
        from .channel_profile import apply_audit as apply_profile

        result["profile"] = apply_profile(channel, result)
    except Exception as exc:
        print(f"[seo] channel page not updated: {exc}")
    # Saved last, so the dashboard shows what was applied with the audit.
    _save(channel.id, "seo_audit", result)
    return result


def seo_for_video(channel, video_id: str) -> dict:
    """Title options, description, tags and hashtags for one of our videos."""
    from .language import channel_language
    from .seo_data import keyword_demand, video_insights

    video = _video(channel, video_id)
    try:
        insight = video_insights(channel, video_id)
    except Exception as exc:
        print(f"[seo] video analytics unavailable: {exc}")
        insight = None
    demand = keyword_demand(_seeds(video["title"]), channel_language(channel))
    used = {"analytics": insight is not None, "keywords": demand,
            "search_terms": [(t.get("insightTrafficSourceDetail"), t.get("views"))
                             for t in (insight or {}).get("search_terms", [])],
            "drops": (insight or {}).get("biggest_drops", []), "totals": (insight or {}).get("totals", {}),
            "notes": (insight or {}).get("notes", [])}
    facts = []
    if insight:
        t = used["totals"]
        facts.append(f"Analytics: {t.get('views')} views, {float(t.get('averageViewPercentage') or 0):.0f}% watched "
                     f"on average, {t.get('averageViewDuration')} s average.")
        if used["drops"]:
            facts.append("Biggest audience drops: " + ", ".join(
                f"{d['lost']}% leave at {d['at_percent']}% of the video" for d in used["drops"]))
        if used["search_terms"]:
            facts.append("Searches that found this video: " + "; ".join(f"{q} ({n})" for q, n in used["search_terms"]))
    else:
        facts.append("YouTube Analytics is not connected: retention and search terms are unknown.")
    if demand:
        facts.append("What people type in YouTube search about this subject: " + " | ".join(
            f"'{seed}' -> " + "; ".join(found) for seed, found in demand.items()))
    data = "\n".join(facts)
    result = _ai(
        f"{_SEO_RULES}\n\n{_channel_brief(channel)}\n\n{data}\n\nUse the real search phrases above where they "
        f"fit the video truthfully. Optimize this {'Short' if video['short'] else 'long video'} "
        f"({video['views']} views so far).\nCurrent title: {video['title']}\nCurrent tags: "
        f"{', '.join(video['tags']) or 'none'}\nCurrent description:\n{video['description'][:2500]}\n\n"
        "Keep every fact from the current description; do not add claims. Return JSON only:\n"
        '{"titles": ["<option 1>", "<option 2>", "<option 3>"], "best": <0-2>, '
        '"description": "<full new description; keep any source and credit lines>", '
        '"tags": ["..."], "hashtags": ["#..."], "why": "<what was wrong and what each change does, citing the data>"}',
        strong=True)
    result = _clean_seo(result, video)
    result["data_used"] = used
    # The same measured checks as the audit, on the old and the drafted copy.
    try:
        from .seo_scorecard import check_video

        best = result["titles"][result["best"]] if result.get("titles") else video["title"]
        before = check_video(video, channel)
        after = check_video({**video, "title": best, "description": result["description"],
                             "tags": result["tags"]}, channel)
        result["checks"] = {"before": before["score"], "after": after["score"],
                            "still_failing": [f"{f['check']}: {f['detail']}" for f in after["fails"]]}
    except Exception as exc:
        print(f"[seo] draft not scored: {exc}")
    _save(channel.id, "seo_video", result, target=video_id, title=video["title"])
    return result


_SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to", "vs", "via"}


def _title_case(title: str) -> str:
    """A title the writer returned in lower case ("Why african elephants have
    names" went live on Pondermals) gets the channel's Title Case. Words that
    already carry a capital (DNA, iPhone, 2045) are left as they are."""
    words = title.split(" ")
    long_words = [w for w in words[1:] if len(w) > 3 and w[:1].isalpha()]
    if not long_words or any(w[:1].isupper() for w in long_words):
        return title
    out = []
    for i, word in enumerate(words):
        if any(ch.isupper() for ch in word) or (i and word.lower() in _SMALL_WORDS):
            out.append(word)
        else:
            out.append(word[:1].upper() + word[1:])
    return " ".join(out)


def _clean_seo(result: dict, video: dict) -> dict:
    from .video_qa import TEMPLATE_PHRASES

    titles = [_title_case(str(t).strip()[:100]) for t in result.get("titles") or [] if str(t).strip()][:3]
    tags, used = [], 0
    for tag in result.get("tags") or []:
        tag = str(tag).strip().lstrip("#")[:60]
        if tag and tag.lower() not in {t.lower() for t in tags} and used + len(tag) + 1 <= 480:
            tags.append(tag)
            used += len(tag) + 1
    hashtags = ["#" + re.sub(r"[^\w]", "", str(h).lstrip("#")) for h in (result.get("hashtags") or [])][:3]
    description = str(result.get("description") or "").strip()
    # Lines the old description had for a reason (source, credits) must survive.
    for line in video["description"].splitlines():
        low = line.lower()
        if any(word in low for word in ("source:", "pexels", "credit", "wikipedia", "licensed")) and line not in description:
            description += "\n" + line
    if hashtags and not any(h.lower() in description.lower() for h in hashtags):
        description += "\n\n" + " ".join(hashtags)
    # Older descriptions carry the stock padding sentences of their scripts, and
    # "keep every fact" made the writer keep them too. They are cut here.
    from .lessons import _strip_filler

    description = "\n".join(_strip_filler(line) if any(p in line.lower() for p in TEMPLATE_PHRASES) else line
                            for line in description.splitlines())
    warnings = [p for p in TEMPLATE_PHRASES if p in description.lower()]
    return {"titles": titles, "best": min(int(result.get("best") or 0), max(0, len(titles) - 1)),
            "description": description[:4900], "tags": tags, "hashtags": hashtags,
            "why": str(result.get("why") or ""), "warnings": warnings,
            "current": {"title": video["title"], "tags": video["tags"], "description": video["description"]}}


def audit_brief(channel, facts_only: bool = False) -> str:
    """The newest SEO audit of this channel as a note for the script writer, so the
    next video is made with what the audit found (Story Bot Studio, the owner's
    request 2026-12-02). facts_only: wording, title and opening only."""
    try:
        audit = latest(channel.id, "seo_audit")
    except Exception:
        return ""
    if not audit:
        return ""
    result = audit[0].get("result") or {}
    lines = [f"\nSEO EXPERT'S AUDIT of this channel ({str(audit[0].get('created_at', ''))[:10]}, "
             f"score {result.get('score', '?')}/100). Make this video with it: the TITLE, the HOOK "
             "(scene 1) and the first seconds must follow it."]
    problems = [p for p in result.get("problems") or [] if isinstance(p, dict)][:5]
    if problems:
        lines.append("Why our views are low, and the fix:")
        lines += [f"- {str(p.get('issue', ''))[:160]} -> {str(p.get('fix', ''))[:200]}" for p in problems]
    formulas = result.get("title_formulas") or result.get("formulas") or []
    formulas = [str(f.get("formula") if isinstance(f, dict) else f)[:120] for f in formulas][:4]
    if formulas:
        lines.append("Title formulas that work here: " + " | ".join(formulas))
    words = [str(k.get("term") if isinstance(k, dict) else k)[:40] for k in result.get("keywords") or []][:10]
    if words:
        lines.append("Words viewers search for (use one in the title where it is true): " + ", ".join(words))
    if facts_only:
        lines.append("These lessons change only the wording, the title and which TRUE fact opens; every "
                     "fact still comes from the SOURCE alone.")
    return "\n".join(lines)[:1800] + "\n"


def apply_seo(channel, video_id: str, title: str | None, description: str | None, tags: list[str] | None) -> list[str]:
    """Put the chosen parts on YouTube and keep the change for the before/after check."""
    from .bot_api import update_video_seo
    from .seo_data import record_change

    video = _video(channel, video_id)
    changed = update_video_seo(channel, video_id, title=title, description=description, tags=tags)
    try:
        record_change(channel, video_id, changed, video["title"], title or video["title"],
                      video["views"], video["published"])
    except Exception as exc:
        print(f"[seo] change not recorded for the before/after check: {exc}")
    return changed


def measure_changes(channel) -> int:
    """Fill in the week-after numbers of changes that are 7 days old."""
    from .seo_data import changes, measure

    if not any(not c["measured_at"] for c in changes(channel.id)):
        return 0
    return measure(channel, {v["id"]: v["views"] for v in our_videos(channel, 50)})


# ------------------------------------------------------------------ thumbnail studio

def _style_module(channel):
    style = str(getattr(channel, "thumbnail_style", "") or "")
    if style == "doodle":
        from . import doodle_thumbnail as mod
    elif style == "mystery":
        from . import mystery_thumbnail as mod
    elif style == "future":
        from . import future_thumbnail as mod
    else:
        raise ValueError(f"{channel.name} has no designed thumbnail style yet (Overview → Brand & thumbnail style).")
    return mod


# The fields a person may edit on each style's card.
EDITABLE = {"doodle": ["headline"], "mystery": ["top", "big", "tag"], "future": ["top", "big", "sub"]}


def _studio_dir(channel_id: str, video_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", video_id or ""):
        raise ValueError("bad video id")
    path = STUDIO_DIR / channel_id / video_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _lesson(title: str, channel):
    from .thumbnail_audit import _title_lesson

    return _title_lesson(title, channel)


def design_variants(channel, video_id: str, count: int = 2, direction: str = "") -> list[dict]:
    """New cards for a video in the channel's style; each keeps its plan for redraws."""
    from .brand import style_text
    from .thumbnail_check import check_thumbnail

    mod = _style_module(channel)
    video = _video(channel, video_id)
    folder = _studio_dir(channel.id, video_id)
    vertical = video["short"]
    made = []
    for n in range(count):
        brief = video["title"] + (f". Design direction: {direction}" if direction else "") + \
            (f". Variant {n + 1}: a different angle from the others." if count > 1 else "")
        try:
            plan = mod.plan_for(brief, style_text(channel.id), vertical)
        except Exception as exc:
            print(f"[studio] headline writer unavailable ({exc}); using the title")
            plan = mod.fallback_plan(video["title"], vertical)
        stamp = datetime.now().strftime("%H%M%S")
        out = folder / f"v{stamp}_{n + 1}.jpg"
        visual = mod.render_visual(plan["visual"], folder / f"v{stamp}_{n + 1}_visual.jpg", vertical)
        if visual is None:
            raise RuntimeError("no picture could be made (the image services are out of quota); try again later")
        mod.compose_for_lesson(_lesson(video["title"], channel), out, channel,
                               "short" if vertical else "long", plan=plan, visual=Path(visual))
        check = check_thumbnail(out)
        meta = {"file": out.name, "visual": Path(visual).name, "plan": plan, "short": vertical,
                "check": "ok" if check.ok else check.summary, "title": video["title"]}
        out.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        made.append(meta)
    return made


def variants(channel_id: str, video_id: str) -> list[dict]:
    folder = STUDIO_DIR / channel_id / video_id
    if not folder.exists():
        return []
    out = []
    for meta in sorted(folder.glob("v*.json"), reverse=True):
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
            if (folder / data["file"]).exists():
                out.append(data)
        except Exception:
            continue
    return out


def redraw(channel, video_id: str, file: str, fields: dict) -> dict:
    """The same picture with an edited headline (no new AI picture is made)."""
    from .thumbnail_check import check_thumbnail

    mod = _style_module(channel)
    folder = _studio_dir(channel.id, video_id)
    meta = json.loads((folder / Path(file).with_suffix(".json").name).read_text(encoding="utf-8"))
    plan = dict(meta["plan"])
    for key in EDITABLE.get(str(channel.thumbnail_style), []):
        if key in fields and str(fields[key]).strip():
            plan[key] = str(fields[key]).strip()[:60]
    out = folder / f"v{datetime.now().strftime('%H%M%S')}_edit.jpg"
    mod.compose_for_lesson(_lesson(meta["title"], channel), out, channel,
                           "short" if meta["short"] else "long", plan=plan, visual=folder / meta["visual"])
    check = check_thumbnail(out)
    new = {**meta, "file": out.name, "plan": plan, "check": "ok" if check.ok else check.summary}
    out.with_suffix(".json").write_text(json.dumps(new, ensure_ascii=False, indent=2), encoding="utf-8")
    return new


def studio_file(channel_id: str, video_id: str, file: str) -> Path:
    if not re.fullmatch(r"v[\w-]+\.jpg", file or ""):
        raise ValueError("bad file name")
    path = (STUDIO_DIR / channel_id / video_id / file).resolve()
    if STUDIO_DIR.resolve() not in path.parents or not path.is_file():
        raise ValueError("no such card")
    return path


def set_on_youtube(channel, video_id: str, file: str) -> str:
    from PIL import Image

    from .thumbnail_check import check_thumbnail
    from .youtube_upload import set_thumbnail

    path = studio_file(channel.id, video_id, file)
    meta = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    with Image.open(path) as im:
        portrait = im.height > im.width
    if portrait != bool(meta.get("short")):
        raise ValueError("this card's shape does not fit the video (Short = 9:16, long = 16:9)")
    check = check_thumbnail(path)
    if not check.ok:
        raise ValueError(f"the card fails the thumbnail check: {check.summary}")
    set_thumbnail(video_id, path, attempts=2, client_secret_file=channel.client_secret_path,
                  token_file=channel.token_path)
    try:
        from .thumbnail_memory import remember

        remember(video_id, channel, path)
    except Exception:
        pass
    return f"Thumbnail set on {video_id}."


# ------------------------------------------------------------------ competitors

def competitor_hooks(channel) -> dict:
    """What makes the competitors' best videos work, and original hooks for ours."""
    from .competitors import _conn as comp_conn

    conn = comp_conn()
    try:
        rows = [dict(r) for r in conn.execute(
            """SELECT competitor_name, title, views, ratio, short, description, tags FROM competitor_videos
               WHERE channel = ? ORDER BY ratio DESC LIMIT 30""", (channel.id,))]
    finally:
        conn.close()
    if not rows:
        raise ValueError("No competitor videos yet: add competitors and press Refresh first.")
    listing = "\n".join(
        f"- {r['ratio']}x | {r['views']} views | {'Short' if r['short'] else 'Long'} | {r['competitor_name']} | "
        f"{r['title']} | desc: {(r['description'] or '')[:160].replace(chr(10), ' ')} | tags: {(r['tags'] or '')[:120]}"
        for r in rows)
    ours = "\n".join(f"- {v['title']} ({v['views']} views)" for v in our_videos(channel, 15)) or "- none yet"
    result = _ai(
        "You are a senior YouTube content strategist analysing competitors for the channel below. "
        "Learn the PATTERNS that make their best videos work; never copy a title, line or thumbnail. "
        "Every hook and title you write for us must be original and clearly different from theirs. "
        "Hooks must be TRUE and deliverable: no claims that someone is hiding something, no invented "
        "events, deadlines or breakthroughs, nothing stated as happening now that is speculation. For a "
        "future or speculative subject, frame it as a question or a possibility ('Could…', 'What if…'). "
        "Curiosity is welcome; deception is not.\n\n"
        f"{_channel_brief(channel)}\n\nCompetitors' videos, best first (views per day vs their usual):\n{listing}\n\n"
        f"Our recent videos:\n{ours}\n\nReturn JSON only:\n"
        '{"summary": "<what is working in this niche right now, 3 sentences>", '
        '"hook_patterns": [{"pattern": "...", "examples": ["<their title>"], "why_it_works": "..."}], '
        '"title_formulas": ["<formula> e.g. <our own example>"], '
        '"thumbnail_text": ["<short text styles that recur on their best videos>"], '
        '"emotions": ["curiosity|fear|awe|..."], '
        '"gaps": [{"topic": "<what they cover that we do not, or no one covers>", "evidence": "..."}], '
        '"our_hooks": [{"title": "<our original title>", "hook": "<our first spoken line, under 20 words>", '
        '"pattern": "<which pattern it uses>"}], '
        '"avoid": ["<what underperforms for them>"]}\n'
        "Give 5 hook patterns, 5 title formulas, 6 gaps, 8 of our hooks.")
    result["videos_seen"] = len(rows)
    _save(channel.id, "competitor_hooks", result)
    return result


# ------------------------------------------------------------------ thumbnail health

def _health_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS thumb_health (
        channel TEXT, video_id TEXT, title TEXT, short INTEGER, state TEXT, note TEXT,
        checked_at TEXT, fixed_at TEXT, PRIMARY KEY (channel, video_id))""")
    return conn


PROBLEMS = {"frame", "shelf_frame", "wrong"}
HEALTH_LABELS = {
    "ok": "✅ Correct thumbnail",
    "frame": "❌ YouTube frame (thumbnail not set)",
    "shelf_frame": "⚠️ Shorts list shows a frame",
    "wrong": "❌ Not the bot's card, a different picture",
    "waiting": "⏳ Not public yet",
}


def check_thumbnails(channel, limit: int = 30) -> dict:
    """Look at what YouTube shows for each recent video and store the verdict."""
    from .thumbnail_audit import shorts_card_shown, thumbnail_state
    from .thumbnail_memory import compare

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    counts: dict[str, int] = {}
    conn = _health_conn()
    try:
        for v in our_videos(channel, limit):
            if v["privacy"] != "public":
                state, note = "waiting", v["privacy"]
            else:
                shown = thumbnail_state(v["id"])
                state, note = "ok", ""
                if shown == "missing":
                    state = "frame"
                elif v["short"] and shorts_card_shown(v["id"]) is False:
                    state = "shelf_frame"
                else:
                    verdict, diff = compare(v["id"])
                    if verdict == "different":
                        state, note = "wrong", f"difference {diff:.0f}"
            counts[state] = counts.get(state, 0) + 1
            conn.execute("""INSERT INTO thumb_health (channel, video_id, title, short, state, note, checked_at)
                            VALUES (?,?,?,?,?,?,?) ON CONFLICT(channel, video_id) DO UPDATE SET
                            title=excluded.title, state=excluded.state, note=excluded.note,
                            checked_at=excluded.checked_at""",
                         (channel.id, v["id"], v["title"], 1 if v["short"] else 0, state, note, now))
        conn.commit()
    finally:
        conn.close()
    return counts


def thumbnail_health(channel_id: str) -> list[dict]:
    conn = _health_conn()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM thumb_health WHERE channel = ? ORDER BY (state IN ('frame','shelf_frame','wrong')) DESC, "
            "checked_at DESC", (channel_id,))]
    finally:
        conn.close()
    for r in rows:
        r["label"] = HEALTH_LABELS.get(r["state"], r["state"])
        r["problem"] = r["state"] in PROBLEMS
    return rows


def fix_thumbnail(channel, video_id: str) -> str:
    """Put the right card on: the stored one if there is one, else a new design from the SEO Expert."""
    from .thumbnail_memory import card_for
    from .youtube_upload import set_thumbnail

    video = _video(channel, video_id)
    stored = card_for(video_id, channel)
    if stored is not None:
        from PIL import Image

        with Image.open(stored) as im:
            fits = (im.height > im.width) == bool(video["short"])
        if fits:
            set_thumbnail(video_id, stored, attempts=2, client_secret_file=channel.client_secret_path,
                          token_file=channel.token_path)
            result = "stored card set again"
        else:
            stored = None
    if stored is None:
        seo = seo_for_video(channel, video_id)
        direction = (seo["titles"][seo.get("best", 0)] if seo.get("titles") else video["title"])
        made = design_variants(channel, video_id, 1, f"headline idea: {direction}")
        card = next((m for m in made if m["check"] == "ok"), None)
        if card is None:
            raise ValueError("the new card did not pass the thumbnail check")
        set_on_youtube(channel, video_id, card["file"])
        result = f"new card from the SEO Expert's title: {direction}"
    conn = _health_conn()
    try:
        conn.execute("UPDATE thumb_health SET state = 'ok', note = ?, fixed_at = ? WHERE channel = ? AND video_id = ?",
                     (result[:200], datetime.now(timezone.utc).isoformat(timespec="seconds"), channel.id, video_id))
        conn.commit()
    finally:
        conn.close()
    return result


def fix_all_thumbnails(channel, limit: int = 5) -> list[str]:
    notes = []
    for row in [r for r in thumbnail_health(channel.id) if r["problem"]][:limit]:
        try:
            notes.append(f"{row['title'][:50]}: {fix_thumbnail(channel, row['video_id'])}")
        except Exception as exc:
            notes.append(f"{row['title'][:50]}: not fixed ({str(exc)[:120]})")
    return notes


# ------------------------------------------------------------------ one competitor video, in depth

def _vision_json(prompt: str, image: bytes | None) -> dict:
    """Gemini with the thumbnail attached (it reads pictures); text-only writers if that fails."""
    import base64
    import urllib.request

    from .genre_topics import _extract_json, gemini_keys, gemini_request

    if image:
        for model in [*SEO_MODELS, settings.gemini_model]:
            for key in gemini_keys():
                body = json.dumps({
                    "contents": [{"parts": [{"text": prompt},
                                            {"inline_data": {"mime_type": "image/jpeg",
                                                             "data": base64.b64encode(image).decode()}}]}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7},
                }).encode("utf-8")
                try:
                    with urllib.request.urlopen(gemini_request(model, key, body), timeout=120) as r:
                        payload = json.loads(r.read())
                    result = _extract_json(payload["candidates"][0]["content"]["parts"][0]["text"])
                    result["saw_thumbnail"] = True
                    return result
                except Exception as exc:
                    print(f"[competitors] vision with {model} failed: {str(exc)[:120]}")
    result = _ai(prompt + "\n(The thumbnail image could not be attached; judge it from the title only.)",
                 strong=True)
    result["saw_thumbnail"] = False
    return result


def analyse_competitor_video(channel, video_id: str) -> dict:
    """Why one competitor video works: hook, title, SEO, thumbnail; and how we beat it."""
    import urllib.request

    from .competitors import _conn as comp_conn
    from .youtube_upload import _youtube

    if not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", video_id or ""):
        raise ValueError("bad video id")
    youtube = _youtube(channel.client_secret_path, channel.token_path)
    items = youtube.videos().list(part="snippet,statistics,contentDetails", id=video_id).execute().get("items") or []
    if not items:
        raise ValueError("that video is not available")
    v = items[0]
    snip, stats = v["snippet"], v.get("statistics", {})
    conn = comp_conn()
    try:
        row = conn.execute("SELECT ratio FROM competitor_videos WHERE channel = ? AND video_id = ?",
                           (channel.id, video_id)).fetchone()
    finally:
        conn.close()
    ratio = float(row["ratio"]) if row else 0.0
    image = None
    for name in ("maxresdefault", "hqdefault"):
        try:
            with urllib.request.urlopen(f"https://i.ytimg.com/vi/{video_id}/{name}.jpg", timeout=20) as r:
                image = r.read()
            break
        except Exception:
            continue
    seconds = _duration(v["contentDetails"].get("duration", ""))
    chapters = [line for line in snip.get("description", "").splitlines() if re.match(r"^\s*\d{1,2}:\d{2}", line)]
    facts = (f'Video: "{snip.get("title")}" by {snip.get("channelTitle")}\n'
             f"Published {snip.get('publishedAt', '')[:10]}, {seconds // 60}:{seconds % 60:02d} long "
             f"({'Short' if 0 < seconds <= 180 else 'long video'}).\n"
             f"Views {stats.get('viewCount')}, likes {stats.get('likeCount')}, comments {stats.get('commentCount')}; "
             f"{ratio:.1f}x the channel's usual views per day.\n"
             f"Tags: {', '.join(snip.get('tags') or []) or 'none'}\n"
             f"Chapters: {' | '.join(chapters[:12]) or 'none'}\n"
             f"Description (start):\n{snip.get('description', '')[:1500]}")
    result = _vision_json(
        "You are a senior YouTube strategist. Explain precisely why this competitor video is getting views, "
        "then how OUR channel can make a clearly better, original video on the same subject. Never copy their "
        "title, lines or thumbnail; everything for us must be our own and truthful (speculation as a question). "
        "Do not identify any person in the thumbnail by their face: describe expression, pose and framing "
        "only (a name is fine only if it is written in the title or on the image).\n\n"
        f"{_channel_brief(channel)}\n\n{facts}\n\nThe attached image is their thumbnail.\n\n"
        "Return JSON only:\n"
        '{"verdict": "<one sentence: the main reason it works>", '
        '"hook": {"promise": "<what the title+thumbnail promise the viewer>", "type": "<curiosity|fear|awe|urgency|...>", '
        '"likely_opening": "<what the first 10 seconds most likely say, inferred>"}, '
        '"title": {"formula": "<pattern>", "power_words": ["..."], "length_chars": <n>}, '
        '"thumbnail": {"text": "<words on it>", "faces_or_subject": "<expression, pose, framing; no identification from faces>", "emotion": "...", "colours": "...", '
        '"why_it_gets_clicks": "..."}, '
        '"seo": {"main_keyword": "...", "keywords_in_title": ["..."], "tags_strategy": "...", '
        '"description_strategy": "..."}, '
        '"what_we_can_do_better": ["..."], '
        '"our_video": {"title": "<our original title>", "hook": "<our first spoken line, under 20 words>", '
        '"thumbnail_text": "<2-4 words>", "angle": "<what makes ours different and better>"}}',
        image)
    result.update({"video_id": video_id, "their_title": snip.get("title"), "channel_title": snip.get("channelTitle"),
                   "views": int(stats.get("viewCount", 0) or 0), "ratio": ratio})
    _save(channel.id, "competitor_video", result, target=video_id, title=str(snip.get("title")))
    return result
