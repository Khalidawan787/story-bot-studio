"""Read the owner's Telegram presses and commands, and act on them.

Run by the daily GitHub run before it uploads (python -m src.cli telegram),
so an approved video goes up in that same run.

  qa:approve:<id> / qa:reject:<id>   buttons under a "waiting for approval" message
  /approve <id>  /reject <id>         the same, typed
  /status                             today's uploads and anything waiting

Updates are read from where the last run stopped (data/telegram_offset.json,
kept with the bot's state). Anything not from TELEGRAM_CHAT_ID is ignored.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from .config import settings
from .notifier import api, is_configured, notify

OFFSET_FILE = settings.root / "data" / "telegram_offset.json"


def _offset() -> int:
    try:
        return int(json.loads(OFFSET_FILE.read_text(encoding="utf-8")).get("offset", 0))
    except Exception:
        return 0


def _save_offset(value: int) -> None:
    OFFSET_FILE.parent.mkdir(parents=True, exist_ok=True)
    OFFSET_FILE.write_text(json.dumps({"offset": value}), encoding="utf-8")


def _decide(qa_id: int, decision: str) -> str:
    from .video_qa import decide

    try:
        return decide(qa_id, decision, who="telegram")
    except ValueError as exc:
        return f"QA #{qa_id}: {exc}"


def status_text() -> str:
    today = datetime.now(timezone.utc).date().isoformat()
    if not settings.db_path.exists():
        return "No videos yet."
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        rows = conn.execute(
            """SELECT channel, SUM(status IN ('uploaded','scheduled') AND substr(created_at,1,10) = ?),
                      SUM(status = 'awaiting_approval'), SUM(status = 'daily_upload_pending'),
                      SUM(status = 'quality_failed' AND substr(created_at,1,10) = ?)
               FROM videos WHERE hidden_at IS NULL GROUP BY channel""", (today, today)).fetchall()
    finally:
        conn.close()
    lines = [f"📊 Story Bot, {today}"]
    for channel, done, review, waiting, blocked in rows:
        lines.append(f"{channel}: {done or 0} made today · {review or 0} to approve · "
                     f"{waiting or 0} waiting to upload · {blocked or 0} blocked today")
    return "\n".join(lines)


def process() -> list[str]:
    if not is_configured():
        return ["[telegram] not configured"]
    owner = str(settings.telegram_chat_id)
    offset = _offset()
    try:
        updates = api("getUpdates", {"offset": offset + 1 if offset else 0, "timeout": 0,
                                     "allowed_updates": ["message", "callback_query"]}).get("result", [])
    except Exception as exc:
        return [f"[telegram] could not read updates: {exc}"]
    notes = []
    for update in updates:
        offset = max(offset, int(update["update_id"]))
        callback = update.get("callback_query")
        message = update.get("message") or {}
        if callback:
            chat = str(((callback.get("message") or {}).get("chat") or {}).get("id", ""))
            if chat != owner:
                continue
            parts = str(callback.get("data", "")).split(":")
            answer = "Unknown button."
            if len(parts) == 3 and parts[0] == "qa" and parts[1] in ("approve", "reject") and parts[2].isdigit():
                answer = _decide(int(parts[2]), parts[1])
            elif len(parts) == 3 and parts[0] == "g" and parts[1] in ("approve", "reject") and parts[2].isdigit():
                from .guardian import decide as guardian_decide

                answer = guardian_decide(int(parts[2]), parts[1], who="telegram")
            try:
                api("answerCallbackQuery", {"callback_query_id": callback["id"], "text": answer[:190]})
            except Exception:
                pass
            notify(f"👍 {answer}")
            notes.append(f"[telegram] {answer}")
        elif message:
            if str((message.get("chat") or {}).get("id", "")) != owner:
                continue
            words = str(message.get("text") or "").strip().split()
            if not words:
                continue
            command = words[0].lower().split("@")[0]
            if command in ("/approve", "/reject") and len(words) > 1 and words[1].lstrip("#").isdigit():
                answer = _decide(int(words[1].lstrip("#")), command[1:])
                notify(f"👍 {answer}")
                notes.append(f"[telegram] {answer}")
            elif command in ("/status", "/start"):
                notify(status_text())
    _save_offset(offset)
    return notes or ["[telegram] no new presses"]
