"""SEO Expert, part 2: the channel audit's fixes go into the channel's settings.

ai_studio.seo_audit() writes a report (problems, keywords, topics, title
formulas). Without this module nothing acted on it, so the same problems came
back in every audit. apply_audit() turns the parts a setting can fix into
channels.json changes that every NEXT video uses:

  keywords        the audit's search terms first, then the channel's own (max 20)
  ideas           the audit's topic titles first (max 30)
  seo_notes       title formulas and fixes, given to the script writer
                  (language.script_rules) for titles, hooks and descriptions
  seo_suffix      emptied when the audit says the channel name in titles hurts
  title_limit     70 when the audit says titles are too long
  early_subscribe_call  on when the audit asks for an earlier call to action

What no setting can fix ("look at search terms after 30 days", "publish the
first videos") is returned as advice only. Videos already on YouTube are left
to the Autopilot. Every run is saved (ai_studio kind "seo_applied") so the
SEO Expert tab shows what changed. SEO_AUTO_APPLY=off turns it off.

The values live in data/seo_overrides.json (see _write) and are laid over
channels.json whenever channels are loaded (channels.apply_overrides).
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

MAX_KEYWORDS = 20
MAX_IDEAS = 30
MAX_NOTES = 8

_BRAND = re.compile(r"(channel name|brand(ing)?|suffix|category suffix).{0,60}title|title.{0,60}(channel name|brand|suffix)", re.I)
_LONG_TITLE = re.compile(r"(70|seventy)[ -]?char|title(s)? (are |is )?(too long|exceed|over)|shorter titles|trim .*titles", re.I)
_CTA = re.compile(r"call[- ]to[- ]action|subscribe (prompt|call|line)|subscription prompt|\bCTA\b", re.I)
_ADVICE_ONLY = re.compile(r"after \d+ days|once .{0,30}(data|impressions)|no (uploaded )?videos|publish the first|"
                          r"monitor|review .{0,30}report|analy[sz]e (retention|the structural)|"
                          r"no (watch time|retention|click-through|ctr)|unknown|baseline", re.I)


def enabled() -> bool:
    return (os.getenv("SEO_AUTO_APPLY") or "on").strip().lower() not in ("off", "false", "0", "no")


def _channels_file() -> Path:
    from .channels import CONFIG_FILE

    return Path(CONFIG_FILE)


def _clean(text: object, limit: int) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _merge(first: list[str], then: list[str], limit: int) -> list[str]:
    out, seen = [], set()
    for item in first + then:
        key = item.lower().strip(" .!?")
        if item and key not in seen:
            seen.add(key)
            out.append(item)
    return out[:limit]


def plan(channel, audit: dict) -> tuple[dict, list[str], list[str]]:
    """(field changes, what changed in words, advice that no setting can fix)."""
    changes, said, advice = {}, [], []
    old_kw = [str(k) for k in (getattr(channel, "keywords", ()) or ())]
    terms = [_clean(k.get("term") if isinstance(k, dict) else k, 40) for k in audit.get("keywords") or []]
    terms = [t for t in terms if len(t) >= 3]
    # Keywords none of the recent uploads is about are dropped, not kept forever
    # ("world war battle maps" on a borders channel; seo_scorecard.py).
    stale = {str(k).lower() for k in (audit.get("scorecard") or {}).get("unsupported_keywords") or []}
    if stale:
        kept = [k for k in old_kw if k.lower() not in stale]
        if kept != old_kw:
            changes["keywords"] = kept
            said.append(f"keywords: removed {len(old_kw) - len(kept)} that no recent video is about")
            old_kw = kept
    if len(terms) >= 3:
        merged = _merge(terms, old_kw, MAX_KEYWORDS)
        if merged != old_kw:
            changes["keywords"] = merged
            said.append(f"keywords: {len([t for t in merged if t not in old_kw])} new search terms from the audit")
    old_ideas = [str(i) for i in (getattr(channel, "ideas", ()) or ())]
    topics = [_clean(t.get("title") if isinstance(t, dict) else t, 100) for t in audit.get("topics") or []]
    topics = [t for t in topics if len(t) >= 8]
    if topics:
        merged = _merge(topics, old_ideas, MAX_IDEAS)
        if merged != old_ideas:
            changes["ideas"] = merged
            said.append(f"ideas: {len([t for t in merged if t not in old_ideas])} new topics put first in line")

    notes = [f"Title formula: {_clean(f, 160)}" for f in (audit.get("title_formulas") or [])[:4]]
    for problem in audit.get("problems") or []:
        if not isinstance(problem, dict):
            continue
        issue, fix = _clean(problem.get("issue"), 140), _clean(problem.get("fix"), 220)
        text = f"{issue} {fix}"
        acted = False
        if _BRAND.search(text) and getattr(channel, "seo_suffix", ""):
            changes["seo_suffix"] = ""
            said.append(f"titles: the '{channel.seo_suffix.strip()}' ending is no longer added")
            acted = True
        if _LONG_TITLE.search(text) and int(getattr(channel, "title_limit", 0) or 0) != 70:
            changes["title_limit"] = 70
            said.append("titles: kept under 70 characters")
            acted = True
        if _CTA.search(text) and not getattr(channel, "early_subscribe_call", False):
            changes["early_subscribe_call"] = True
            said.append("subscribe line: also said early in each video")
            acted = True
        if _ADVICE_ONLY.search(text) and not acted:
            advice.append(f"{issue}: {fix}")
        elif fix and not acted:
            notes.append(f"Fix: {fix}")
    old_notes = [str(n) for n in (getattr(channel, "seo_notes", ()) or ())]
    notes = notes[:MAX_NOTES]
    if notes and notes != old_notes:
        changes["seo_notes"] = notes
        said.append(f"script writer: {len(notes)} title and hook rules from the audit")
    return changes, said, advice


def _write(channel_id: str, changes: dict) -> None:
    """Saved in data/seo_overrides.json, not channels.json: the daily GitHub run
    replaces channels.json with the PC's copy on every start, but keeps data/*.json
    on its state branch. Each value remembers the channels.json value it was made
    from ("base"); when the owner changes that setting, the owner's value wins
    (channels.apply_overrides)."""
    from datetime import datetime, timezone

    from .channels import OVERRIDES_FILE

    rows = json.loads(_channels_file().read_text(encoding="utf-8"))
    rows = rows["channels"] if isinstance(rows, dict) else rows
    row = next((r for r in rows if r.get("id") == channel_id), {})
    try:
        saved = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    mine = saved.setdefault(channel_id, {})
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for field, value in changes.items():
        mine[field] = {"value": value, "base": row.get(field), "at": now}
    OVERRIDES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = OVERRIDES_FILE.with_suffix(".json.part")
    tmp.write_text(json.dumps(saved, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(OVERRIDES_FILE)


def apply_audit(channel, audit: dict) -> dict:
    """Put the audit's fixable points into channels.json; returns what happened."""
    if not enabled():
        return {"applied": [], "advice": [], "skipped": "SEO_AUTO_APPLY is off"}
    changes, said, advice = plan(channel, audit)
    if changes:
        _write(channel.id, changes)
    result = {"applied": said, "advice": advice, "fields": sorted(changes)}
    try:
        from .ai_studio import _save

        _save(channel.id, "seo_applied", result)
    except Exception as exc:
        print(f"[seo] could not log the applied audit: {exc}")
    print(f"[seo] {channel.id}: audit applied: {'; '.join(said) or 'nothing to change'}")
    return result


def prompt_note(channel) -> str:
    notes = [str(n) for n in (getattr(channel, "seo_notes", ()) or ()) if str(n).strip()]
    if not notes:
        return ""
    return ("\nThe channel's SEO Expert asked for these (follow them where they fit the video truthfully):\n- "
            + "\n- ".join(notes) + "\n")
