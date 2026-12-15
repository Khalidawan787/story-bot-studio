"""The bot decides by itself: no video ever waits for a person.

The owner's rule (15 Dec 2026): no approval step, on the dashboard or in
Telegram. Every finished video is either uploaded or rejected by the bot,
and the policy side is strict: anything YouTube could read as misleading,
templated, copied or unverified is rejected, never uploaded "to be safe".
A rejected video is simply not published (status quality_failed); the
channel's next run makes a new one.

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
