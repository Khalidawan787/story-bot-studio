"""The bot decides by itself: no video ever waits for a person.

The owner's rule (15 Dec 2026): no approval step, on the dashboard or in
Telegram. Every finished video is either uploaded or rejected by the bot,
and the policy side is strict: anything YouTube could read as misleading,
templated, copied or unverified is rejected, never uploaded "to be safe".
A rejected video is never published as it is. It is re-edited first:

  1. Title only (clickbait, misleading title, title the script does not
     cover): a new honest title is written from the script and the policy
     check runs again, at most TITLE_TRIES times, inside the same run.
  2. Anything else, or a title that still fails: pipeline.run_pipeline
     makes one new copy on the same subject (a new script, told exactly why
     the first one was rejected; the reasons are kept in auto_review.json in
     the run folder), and that copy goes through every check again.
  If the new copy is rejected too, nothing is uploaded; the channel's next
  run makes another video.

What rejects a video
--------------------
Policy check (policy_check.check_video), YouTube monetization and spam rules:
  block level: no narration, near-duplicate script
  review level: clickbait, fiction presented as fact, misleading title,
  title that the script does not cover, script too close to an earlier one,
  thin narration (over stock footage or not)
  Only "hashtags" is let through (too many hashtags are dropped by YouTube,
  not a policy strike).
Video QA (video_qa.run_qa) "review" issues:
  facts: claims that could not be checked against a source. An unverified
  claim is a misinformation risk, so the video is not published.
  Everything else at review level (a blurry picture, a check that could not
  run) is a quality note, not a policy one: the video is uploaded.
"""
from __future__ import annotations

import json
import sqlite3

from .config import settings

POLICY_REJECT = {
    "near_duplicate_script", "no_narration", "clickbait", "fiction_as_fact", "misleading_title",
    "similar_script", "thin_narration", "thin_narration_over_stock", "title_script_mismatch",
}
QA_REJECT_CHECKS = {"facts"}
TITLE_CODES = {"clickbait", "misleading_title", "title_script_mismatch"}
TITLE_TRIES = 2
NOTES_FILE = "auto_review.json"
WHO = "bot"


def _get(item, key, default=""):
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


def policy_rejects(reasons) -> list[str]:
    """The policy findings that stop a video (their texts)."""
    out = []
    for r in reasons or []:
        level, code = _get(r, "level"), _get(r, "code")
        if level == "block" or (level == "review" and code in POLICY_REJECT):
            out.append(str(_get(r, "text") or code))
    return out


def qa_rejects(issues) -> list[str]:
    """The Video QA review issues that stop a video (their messages)."""
    return [str(_get(i, "message") or _get(i, "check"))
            for i in issues or []
            if _get(i, "severity") == "review" and _get(i, "check") in QA_REJECT_CHECKS]


def title_fixable(reasons) -> bool:
    """True when every finding that stops the video is about its title."""
    codes = {_get(r, "code") for r in reasons or []
             if _get(r, "level") == "block" or (_get(r, "level") == "review" and _get(r, "code") in POLICY_REJECT)}
    return bool(codes) and codes <= TITLE_CODES


def honest_title(title: str, script: str, channel, problems: list[str] | None = None) -> str | None:
    """A new title that only promises what the narration delivers, or None.

    It must pass the same rules the policy check applies: no clickbait words,
    ALL-CAPS or repeated punctuation, and most of its words in the script."""
    from .genre_topics import _script_json
    from .policy_check import _clickbait, _title_overlap, clean_title

    suffix = title.split(" | ", 1)[1].strip() if " | " in title else ""
    prompt = (
        f"A YouTube video on the channel '{getattr(channel, 'name', '')}' was stopped before upload because of "
        f"its title: {'; '.join(problems or []) or 'the title does not match the video'}.\n"
        f"OLD TITLE: {clean_title(title)}\n"
        f"NARRATION:\n{script[:3000]}\n\n"
        "Write one new title, at most 70 characters, that:\n"
        "- promises only what the narration actually shows and answers;\n"
        "- uses the narration's own key words (names, places, the main thing it explains);\n"
        "- is curious and specific, but has no clickbait words (shocking, insane, you won't believe, exposed, "
        "the truth about, ...), no ALL-CAPS words, no '!!' or '??', no emoji;\n"
        "- states nothing as fact that the narration does not.\n"
        'Return JSON: {"title": "..."}'
    )
    try:
        data = _script_json(prompt)
    except Exception as exc:
        print(f"[auto-review] title re-edit failed: {exc}")
        return None
    new = str(data.get("title", "") if isinstance(data, dict) else "").strip().strip('"').strip()
    if suffix and " | " not in new:
        new = f"{new} | {suffix}"
    if not new or len(new) > 100 or new == title or _clickbait(new) or _title_overlap(new, script) < 0.6:
        return None
    return new


def remember(run_dir, reasons: list[str]) -> None:
    """Keep why the bot rejected this copy, for the remake's script writer."""
    try:
        from pathlib import Path

        Path(run_dir, NOTES_FILE).write_text(json.dumps({"rejected": reasons}, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
    except Exception:
        pass


def remembered(run_dir) -> list[str]:
    try:
        from pathlib import Path

        return list(json.loads(Path(run_dir, NOTES_FILE).read_text(encoding="utf-8")).get("rejected", []))
    except Exception:
        return []


def _conn():
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _has(conn, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def decide_video(video_id: int) -> str:
    """Decide one video that is waiting for approval: upload it or reject it."""
    from .video_qa import decide

    conn = _conn()
    try:
        video = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
        if video is None or video["status"] != "awaiting_approval":
            return f"{video_id}: not waiting"
        qa = None
        if _has(conn, "video_qa"):
            qa = conn.execute("SELECT * FROM video_qa WHERE video_id = ? ORDER BY id DESC LIMIT 1",
                              (video_id,)).fetchone()
        policy = None
        if _has(conn, "policy_checks") and video["job_id"]:
            policy = conn.execute("SELECT reasons FROM policy_checks WHERE job_id = ? ORDER BY id DESC LIMIT 1",
                                  (video["job_id"],)).fetchone()
    finally:
        conn.close()
    why = []
    if policy is not None:
        try:
            why += policy_rejects(json.loads(policy["reasons"] or "[]"))
        except Exception:
            pass
    if qa is not None:
        try:
            why += qa_rejects(json.loads(qa["report"] or "{}").get("issues", []))
        except Exception:
            pass
    decision = "reject" if why else "approve"
    note = ("; ".join(why) if why else "passed the bot's policy rules")[:300]
    if qa is not None and not qa["decision"] and not (decision == "approve" and qa["verdict"] == "blocked"):
        decide(int(qa["id"]), decision, who=WHO, note=note)
    # A video held only by the policy check (or with no QA row) has nothing to
    # decide in video_qa: set its status here.
    conn = _conn()
    try:
        if decision == "approve":
            conn.execute("""UPDATE videos SET status = 'daily_upload_pending', error = ?
                            WHERE id = ? AND status = 'awaiting_approval'""",
                         (f"Approved by the bot: {note}", video_id))
        else:
            conn.execute("""UPDATE videos SET status = 'quality_failed', error = ?
                            WHERE id = ? AND video_url IS NULL""",
                         (f"Rejected by the bot (YouTube policy): {note}", video_id))
        conn.commit()
    finally:
        conn.close()
    return f"{video_id}: {'approved' if decision == 'approve' else 'rejected'} ({note[:120]})"


def sweep(channel_id: str | None = None) -> list[str]:
    """Decide every video still waiting for approval (older builds)."""
    conn = _conn()
    try:
        sql = "SELECT id FROM videos WHERE status = 'awaiting_approval'"
        args: tuple = ()
        if channel_id:
            sql += " AND channel = ?"
            args = (channel_id,)
        ids = [int(r["id"]) for r in conn.execute(sql, args).fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    out = []
    for vid in ids:
        try:
            out.append(decide_video(vid))
        except Exception as exc:
            out.append(f"{vid}: not decided ({exc})")
    if out:
        print("[auto-review] " + " | ".join(out)[:600])
    return out
