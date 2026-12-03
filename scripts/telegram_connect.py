"""Find the owner's Telegram chat and send a test message (run on GitHub).

For networks where Telegram is blocked on the PC: the GitHub runner can reach
Telegram, reads the bot's updates (the owner pressed Start), and sends a test
message that contains the chat ID. The ID is never printed to the (public) log;
the owner reads it on the phone and puts it in the dashboard.

    python scripts/telegram_connect.py
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path


def _token() -> str:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    env = Path(__file__).resolve().parent.parent / ".env"
    if not token and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("TELEGRAM_BOT_TOKEN="):
                token = line.split("=", 1)[1].strip()
    if not token:
        # Story Bot Studio keeps the token in credentials/telegram.json (dashboard
        # → Connections → Telegram alerts), not in .env.
        saved = env.parent / "credentials" / "telegram.json"
        try:
            token = str(json.loads(saved.read_text(encoding="utf-8")).get("token") or "").strip()
        except (OSError, ValueError):
            token = ""
    return token


def _api(token: str, method: str, payload: dict) -> dict:
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def main() -> int:
    token = _token()
    if not token:
        print("No TELEGRAM_BOT_TOKEN in the private files; save it on the dashboard and Send to GitHub.")
        return 1
    me = _api(token, "getMe", {}).get("result", {})
    print(f"Bot: @{me.get('username')}")
    chats = {}
    for update in _api(token, "getUpdates", {"timeout": 0}).get("result", []):
        chat = (update.get("message") or {}).get("chat") or {}
        if chat.get("type") == "private":
            chats[chat["id"]] = chat.get("first_name", "")
    if not chats:
        print("No message from you yet: open the bot in Telegram, press Start, send 'hi', then run this again.")
        return 1
    for chat_id, name in chats.items():
        print(f"::add-mask::{chat_id}")
        _api(token, "sendMessage", {"chat_id": chat_id, "text":
             f"✅ Story Bot can reach you, {name}!\n\nYour chat ID: {chat_id}\n\n"
             "Paste this number in the dashboard (System → Phone notifications) or give it to Claude. "
             "Uploads, Video QA holds with Approve / Reject, Guardian alerts and the daily report will come here."})
    print(f"Test message sent to {len(chats)} chat(s); the chat ID is in that message, not in this log.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
