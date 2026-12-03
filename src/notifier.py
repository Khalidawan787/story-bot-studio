"""Telegram notifications to the owner's phone, with Approve / Reject buttons.

Set TELEGRAM_BOT_TOKEN (from @BotFather) and TELEGRAM_CHAT_ID in .env. Then:

  - every upload, Video QA block or review, and autopilot change is sent here
    (pipeline.py, autopilot.py; the dashboard sends its job results)
  - a video waiting for review comes with Approve / Reject buttons; the daily
    GitHub run reads the presses (telegram_commands.py) and acts on them, so a
    decision takes effect on the next run
  - /status in the chat answers with today's numbers

Only presses and commands from TELEGRAM_CHAT_ID are acted on.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

from .config import settings


def is_configured() -> bool:
    return bool(settings.telegram_bot_token and settings.telegram_chat_id)


def api(method: str, payload: dict, timeout: int = 20) -> dict:
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/{method}"
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def on_github() -> bool:
    """Buttons only work where the decision is read back: the GitHub runs' database."""
    return os.getenv("GITHUB_ACTIONS", "").lower() == "true"


def notify(message: str, buttons: list[list[tuple[str, str]]] | None = None) -> bool:
    """Send a message; buttons are rows of (text, callback data or https:// link)."""
    if not is_configured():
        return False
    payload: dict = {"chat_id": settings.telegram_chat_id, "text": message[:3800],
                     "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": [
            [{"text": text, ("url" if value.startswith("https://") else "callback_data"): value}
             for text, value in row] for row in buttons]}
    try:
        return bool(api("sendMessage", payload).get("ok"))
    except Exception as exc:
        print(f"[notify] Telegram message not sent: {exc}")
        return False


def video_event(channel_name: str, title: str, status: str, url: str | None = None,
                qa=None, qa_id: int | None = None) -> None:
    """One message per finished video: uploaded, held for review, or blocked."""
    if not is_configured():
        return
    lines = []
    if status in ("uploaded", "scheduled"):
        lines.append(f"✅ {channel_name}: uploaded" + (" (scheduled)" if status == "scheduled" else ""))
    elif status == "awaiting_approval":
        lines.append(f"🟡 {channel_name}: waiting for your approval")
    elif status == "quality_failed":
        lines.append(f"🚫 {channel_name}: blocked by Video QA (not published)")
    else:
        return
    lines.append(title)
    if url:
        lines.append(url)
    buttons = None
    if qa is not None and qa.issues:
        top = [i for i in qa.issues if i.severity in ("critical", "review")][:4] or qa.issues[:2]
        lines.append("")
        for issue in top:
            where = f" (scene {issue.scene})" if issue.scene else ""
            lines.append(f"• [{issue.severity}]{where} {issue.message[:140]}")
    if status == "awaiting_approval" and qa_id:
        if on_github():
            buttons = [[("✅ Approve", f"qa:approve:{qa_id}"), ("❌ Reject", f"qa:reject:{qa_id}")]]
            lines.append("\nApprove = it uploads on the next run (within ~2 hours).")
        else:
            lines.append(f"\nApprove on the dashboard: Video QA → #{qa_id}")
    notify("\n".join(lines), buttons)
