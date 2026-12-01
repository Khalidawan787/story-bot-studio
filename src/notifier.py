"""Plain text alerts; kept for old callers. Sent by src/telegram_bot.py."""
from __future__ import annotations

import html


def is_configured() -> bool:
    from .telegram_bot import configured

    return configured()


def notify(message: str) -> bool:
    from .telegram_bot import send

    return send(html.escape(str(message or "")))
