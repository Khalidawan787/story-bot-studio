"""What the dashboard does differently when the Bot Hub (hub.py) runs it in a tab.

Nothing here changes a dashboard started the normal way (START_DASHBOARD.bat):
every switch below is on only when the hub sets STORY_BOT_HUB=1 in the
dashboard's environment, except /__hub/whoami, a read-only answer the hub uses
to tell which bot is on a port.

In the hub:
- each bot gets its own session cookie name (cookies are per host, not per
  port, so three dashboards on 127.0.0.1 would otherwise share one cookie and
  show each other's messages);
- a redirect to another site (Google sign-in, TikTok, ...) asked for inside the
  hub's frame becomes a small page with a link that opens it in a new browser
  tab, because Google refuses to be shown inside a frame. Google then returns to
  this dashboard's own address in that tab and the sign-in finishes as usual.
"""
from __future__ import annotations

import html
import os
from urllib.parse import urlsplit

from flask import Flask, jsonify, request

from .config import settings


def in_hub() -> bool:
    return os.getenv("STORY_BOT_HUB") == "1"


_BOUNCE = """<!doctype html><meta charset="utf-8"><title>Open in a new tab</title>
<style>body{{font-family:system-ui,Segoe UI,sans-serif;max-width:560px;margin:60px auto;padding:0 20px;color:#222}}
a.go{{display:inline-block;margin:14px 0;padding:12px 18px;background:#2563eb;color:#fff;border-radius:8px;text-decoration:none;font-weight:600}}
.ur{{color:#555}}</style>
<h2>This page opens in its own browser tab</h2>
<p>{site} cannot be shown inside the Bot Hub. Open it in a new tab; when you finish there,
you come back to this bot's dashboard in that tab.</p>
<p class="ur">{site} Hub ke andar nahi khulta. Neeche wala button dabayein, yeh nayi tab mein khulega.
Kaam khatam hone ke baad usi tab mein bot ka dashboard wapas aa jayega.</p>
<a class="go" href="{url}" target="_blank" rel="noopener">Open {site} in a new tab ↗</a>
<p><a href="/">Back to the dashboard</a></p>"""


def install(app: Flask) -> None:
    if in_hub():
        port = os.getenv("DASHBOARD_PORT", "8000")
        app.config["SESSION_COOKIE_NAME"] = f"story_bot_session_{port}"

    @app.get("/__hub/whoami")
    def _hub_whoami():
        return jsonify(root=str(settings.root), pid=os.getpid(), hub=in_hub())

    @app.after_request
    def _hub_frame_redirects(response):
        if not in_hub() or response.status_code not in (301, 302, 303, 307, 308):
            return response
        if request.headers.get("Sec-Fetch-Dest") != "iframe":
            return response
        target = response.headers.get("Location", "")
        parts = urlsplit(target)
        if not parts.netloc or parts.hostname in ("127.0.0.1", "localhost"):
            return response
        body = _BOUNCE.format(site=html.escape(parts.hostname or "This site"), url=html.escape(target, quote=True))
        return app.response_class(body, status=200, mimetype="text/html")
