"""Script review before rendering: repetition/filler fix (F025) then fact check (F022).

Hooks (each wrapped by the caller in try/except, so a failure never stops a video):

  review_lesson_dict(channel, lesson, long_form, topic_key)  -> lesson dict
      genre_topics.generate_from_prompt / generate_genre_topics, before a script is saved.
  review_lesson(lesson, channel, content_type)                -> models.Lesson
      pipeline, for a bank lesson that never went through the hook above.
  check_script(lines, title, channel, ...)                    -> (lines, report)
      any list of narrated lines (map channel).
  review_map_story(story, channel, long_form, source, topic_key) -> story dict
      map_video plan output {"title", "lines": [{"text", ...}]}.

Every review is stored in the `script_checks` table of settings.db_path.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import settings

_TABLE = """
CREATE TABLE IF NOT EXISTS script_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    topic_key TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT 'short',
    hook TEXT NOT NULL DEFAULT '',
    fact_verdict TEXT NOT NULL DEFAULT '',
    claims_json TEXT NOT NULL DEFAULT '[]',
    fact_changes_json TEXT NOT NULL DEFAULT '[]',
    fact_notes_json TEXT NOT NULL DEFAULT '[]',
    repetition_issues_json TEXT NOT NULL DEFAULT '[]',
    repetition_changes_json TEXT NOT NULL DEFAULT '[]',
    lines_before_json TEXT NOT NULL DEFAULT '[]',
    lines_after_json TEXT NOT NULL DEFAULT '[]',
    kept_from_json TEXT NOT NULL DEFAULT '[]',
    ai_calls INTEGER NOT NULL DEFAULT 0,
    seconds REAL NOT NULL DEFAULT 0
)
"""


def _connect(db_path=None) -> sqlite3.Connection:
    path = Path(db_path or settings.db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(_TABLE)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_script_checks_topic ON script_checks(channel_id, topic_key)")
    return conn


def _save(channel_id: str, topic_key: str, title: str, content_type: str, hook: str, report: dict,
          db_path=None) -> None:
    fact, rep = report.get("fact") or {}, report.get("repetition") or {}
    claims = [{k: c.get(k) for k in ("id", "line", "claim", "kind", "query", "verdict", "note", "evidence")}
              for c in fact.get("claims") or []]
    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT INTO script_checks (created_at, channel_id, topic_key, title, content_type, hook, "
            "fact_verdict, claims_json, fact_changes_json, fact_notes_json, repetition_issues_json, "
            "repetition_changes_json, lines_before_json, lines_after_json, kept_from_json, ai_calls, seconds) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), channel_id, topic_key, title,
             content_type, hook, fact.get("verdict", ""),
             json.dumps(claims, ensure_ascii=False),
             json.dumps(fact.get("changes") or [], ensure_ascii=False),
             json.dumps((fact.get("notes") or []) + [f"refused: {r}" for r in fact.get("refused") or []],
                        ensure_ascii=False),
             json.dumps(rep.get("issues") or [], ensure_ascii=False),
             json.dumps(rep.get("changes") or [], ensure_ascii=False),
             json.dumps(report.get("before") or [], ensure_ascii=False),
             json.dumps(report.get("after") or [], ensure_ascii=False),
             json.dumps(report.get("kept_from") or []),
             int(report.get("ai_calls") or 0), float(report.get("seconds") or 0)),
        )
        conn.commit()
    finally:
        conn.close()


def rows(db_path=None, limit: int = 10) -> list[dict]:
    """Newest script_checks rows with the JSON columns decoded."""
    conn = _connect(db_path)
    try:
        found = conn.execute("SELECT * FROM script_checks ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    finally:
        conn.close()
    out = []
    for row in found:
        item = dict(row)
        for col in [c for c in item if c.endswith("_json")]:
            try:
                item[col[:-5]] = json.loads(item.pop(col) or "[]")
            except ValueError:
                item[col[:-5]] = []
        out.append(item)
    return out


def last_check(channel_id: str, topic_key: str, db_path=None) -> dict | None:
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT * FROM script_checks WHERE channel_id=? AND topic_key=? ORDER BY id DESC "
                           "LIMIT 1", (channel_id, topic_key)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    item = dict(row)
    item["lines_before"] = json.loads(item.get("lines_before_json") or "[]")
    item["lines_after"] = json.loads(item.get("lines_after_json") or "[]")
    item["kept_from"] = json.loads(item.get("kept_from_json") or "[]")
    return item


# --------------------------------------------------------------- the check --

def check_script(lines: list[str], title: str, channel=None, long_form: bool = False, source=None,
                 topic_key: str = "", hook: str = "check_script", record: bool = True,
                 fact_check: bool | None = None, use_ai: bool = True) -> tuple[list[str], dict]:
    """Repetition/filler fix, then fact check, of narrated `lines`. Never raises.

    Returns (new lines, report). report["kept_from"][k] is the index in the INPUT `lines` that
    output line k came from (lines may be dropped, never added or reordered), so a caller with
    per-line data (map focus/fill, scene image prompts) keeps the matching rows.
    fact_check=None: on for every channel except verified_facts ones (already checked against
    their Wikipedia article when written).
    """
    from . import fact_check as fc
    from . import repetition

    started = time.time()
    original = [" ".join(str(l or "").split()) for l in lines]
    report: dict = {"before": original, "ai_calls": 0}
    current, index = list(original), list(range(len(original)))
    try:
        current, rep = repetition.fix(current, title, long_form=long_form, use_ai=use_ai)
        index = [index[k] for k in rep.get("kept_from", range(len(current)))]
        report["repetition"] = rep
        report["ai_calls"] += rep.get("ai_calls", 0)
    except Exception as exc:
        report["repetition"] = {"error": str(exc)[:300], "issues": [], "changes": []}
        print(f"[script_review] repetition check failed: {exc}")
    if fact_check is None:
        fact_check = not bool(getattr(channel, "verified_facts", False))
    if fact_check:
        try:
            checked, fact = fc.check(current, title, channel, long_form=long_form, source=source, use_ai=use_ai)
            index = [index[k] for k in fact.get("kept_from", range(len(checked)))]
            current = checked
            report["fact"] = fact
            report["ai_calls"] += fact.get("ai_calls", 0)
        except Exception as exc:
            report["fact"] = {"verdict": "error", "notes": [str(exc)[:300]]}
            print(f"[script_review] fact check failed: {exc}")
    else:
        report["fact"] = {"verdict": "skipped", "notes": ["verified_facts channel: checked when written"]}
    if not current:          # never hand back an empty script
        current, index = original, list(range(len(original)))
    report["after"], report["kept_from"] = current, index
    report["seconds"] = round(time.time() - started, 1)
    rep, fact = report.get("repetition") or {}, report.get("fact") or {}
    print(f"[script_review] '{str(title)[:50]}': {len(rep.get('changes') or [])} repetition fix(es), "
          f"fact check {fact.get('verdict')} ({len(fact.get('changes') or [])} fix(es)), "
          f"{len(original)}->{len(current)} lines, {report['ai_calls']} AI call(s), {report['seconds']}s")
    if record:
        try:
            _save(getattr(channel, "id", "") or "unknown", topic_key, title,
                  "long" if long_form else "short", hook, report)
        except Exception as exc:
            print(f"[script_review] could not record the check: {exc}")
    return current, report


def _is_urdu(channel) -> bool:
    try:
        from .language import is_urdu
        return bool(channel is not None and is_urdu(channel))
    except Exception:
        return False


def review_lesson_dict(channel, lesson: dict, long_form: bool = False, topic_key: str = "",
                       hook: str = "genre_topics") -> dict:
    """The lesson dict (title, scenes[{line, ...}]) with its scene lines reviewed."""
    if _is_urdu(channel):
        return lesson      # line and speech would drift apart
    scenes = list(lesson.get("scenes") or [])
    lines = [str(s.get("line") or "") for s in scenes]
    if len(lines) < 3:
        return lesson
    new, report = check_script(lines, str(lesson.get("title") or ""), channel, long_form=long_form,
                               topic_key=topic_key, hook=hook)
    kept = []
    for k, i in enumerate(report["kept_from"]):
        scene = dict(scenes[i])
        scene["line"] = new[k]
        kept.append(scene)
    return {**lesson, "scenes": kept}


def review_lesson(lesson, channel, content_type: str = "short"):
    """models.Lesson version for the pipeline. Re-uses an earlier review of the same script."""
    import dataclasses

    if channel is None or _is_urdu(channel) or len(lesson.scenes) < 3:
        return lesson
    lines = [" ".join(str(s.line or "").split()) for s in lesson.scenes]
    done = last_check(channel.id, lesson.topic_key)
    if done and done["lines_after"] == lines:
        return lesson                        # already the reviewed script
    if done and done["lines_before"] == lines and done["lines_after"]:
        new, kept_from = done["lines_after"], done["kept_from"]   # same script: same result, no AI
        if len(kept_from) != len(new) or any(not 0 <= i < len(lines) for i in kept_from):
            return lesson                    # mapping unknown; leave it
    else:
        new, report = check_script(lines, lesson.title, channel, long_form=content_type == "long",
                                   topic_key=lesson.topic_key, hook="pipeline")
        kept_from = report["kept_from"]
    scenes = [dataclasses.replace(lesson.scenes[i], line=new[k]) for k, i in enumerate(kept_from)]
    return dataclasses.replace(lesson, scenes=scenes)


def review_map_story(story: dict, channel=None, long_form: bool = False, source=None,
                     topic_key: str = "") -> dict:
    """map_video plan output with its lines reviewed; dropped lines lose their map row too."""
    rows_ = list(story.get("lines") or [])
    lines = [str(r.get("text") or "") for r in rows_]
    if len(lines) < 3:
        return story
    new, report = check_script(lines, str(story.get("title") or ""), channel, long_form=long_form,
                               source=source, topic_key=topic_key, hook="map_video")
    kept = []
    for k, i in enumerate(report["kept_from"]):
        row = dict(rows_[i])
        row["text"] = new[k]
        kept.append(row)
    if story.get("words"):
        story = {**story, "words": sum(len(r["text"].split()) for r in kept)}
    return {**story, "lines": kept}
