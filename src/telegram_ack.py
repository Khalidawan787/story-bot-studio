"""Quick answer to Approve / Reject presses on Telegram.

The daily run reads presses only when it starts (every 2-6 hours), so a press
used to get no answer for hours. This runs every ~10 minutes from a tiny
GitHub workflow (telegram-ack.yml): for each press it has not answered yet it

  - edits the message: the buttons go away and "✅ Approved: uploading now" (or
    "❌ Rejected") is written under it, so the owner sees it was received;
  - starts a short "Daily videos" run with no new videos, which reads the press
    (src/telegram_commands.py), uploads the approved video and replies "👍".

It does not consume the update (no offset): the daily run still reads and acts
on it. A message already edited is recognised by its marker and skipped.
"""
from __future__ import annotations

import json
import os
import urllib.request

from .config import settings
from .notifier import api, is_configured

MARK = "— received"
SEEN_FILE = settings.root / "data" / "telegram_acked.json"   # kept between runs by the workflow cache


def _seen() -> set[int]:
    try:
        return set(json.loads(SEEN_FILE.read_text(encoding="utf-8")))
    except Exception:
        return set()


def _save_seen(ids: set[int]) -> None:
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(sorted(ids)[-300:]), encoding="utf-8")


def _dispatch_run() -> str:
    """Start a 'Daily videos' run that only reads presses and uploads waiting videos."""
    repo, token = os.getenv("GITHUB_REPOSITORY", ""), os.getenv("GITHUB_TOKEN", "")
    if not (repo and token):
        return "no GitHub token: the next scheduled run will act on it"
    # A run that is already queued or building would be cancelled by a second
    # queued one (one pending run per concurrency group): leave it to that run.
    try:
        listing = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/actions/workflows/daily-videos.yml/runs?per_page=5",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        runs = json.load(urllib.request.urlopen(listing, timeout=30)).get("workflow_runs", [])
        if any(r.get("status") in ("queued", "in_progress", "waiting", "pending") for r in runs):
            return "a run is already going; the next one acts on it"
    except Exception:
        pass
    body = json.dumps({"ref": os.getenv("GITHUB_REF_NAME", "main"),
                       "inputs": {"shorts_per_channel": "0", "long_videos": False, "upload": True,
                                  "slot": "all"}}).encode()
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/workflows/daily-videos.yml/dispatches", data=body,
        method="POST", headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    try:
        urllib.request.urlopen(request, timeout=30).read()
        return "upload run started"
    except Exception as exc:
        return f"could not start a run ({exc}); the next scheduled run will act on it"


def ack_pending() -> list[str]:
    if not is_configured():
        return ["[telegram-ack] not configured"]
    owner = str(settings.telegram_chat_id)
    try:
        updates = api("getUpdates", {"timeout": 0, "allowed_updates": ["callback_query", "message"]}).get("result", [])
    except Exception as exc:
        return [f"[telegram-ack] could not read updates: {exc}"]
    acted, notes = 0, []
    seen = _seen()
    for update in updates:
        callback = update.get("callback_query")
        if not callback or int(update["update_id"]) in seen:
            continue
        seen.add(int(update["update_id"]))
        message = callback.get("message") or {}
        if str((message.get("chat") or {}).get("id", "")) != owner:
            continue
        data = str(callback.get("data", ""))
        old = str(message.get("text") or "")
        if MARK in old or ":" not in data:
            continue
        approve = ":approve:" in data
        line = ("✅ Approved — received. It uploads in the next run; you get a 👍 when it is done."
                if approve else "❌ Rejected — received. It will not be uploaded.")
        try:
            api("answerCallbackQuery", {"callback_query_id": callback["id"], "text": line[:190]})
        except Exception:
            pass  # older than Telegram's answer window: the message edit below still shows it
        try:
            api("editMessageText", {"chat_id": message["chat"]["id"], "message_id": message["message_id"],
                                    "text": f"{old}\n\n{line} {MARK}"[:4000], "disable_web_page_preview": True})
        except Exception as exc:
            notes.append(f"[telegram-ack] could not edit message: {exc}")
        acted += 1
        notes.append(f"[telegram-ack] {data}: answered")
    _save_seen(seen)
    if acted:
        notes.append(f"[telegram-ack] {_dispatch_run()}")
    return notes or ["[telegram-ack] nothing new"]


if __name__ == "__main__":
    for note in ack_pending():
        print(note)
