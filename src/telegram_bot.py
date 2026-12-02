"""Phone alerts and approvals on Telegram (the owner's choice, 2026-12-02).

Messages: a video went up (with its link), a video waits for approval (with
Approve / Reject buttons), a video was blocked or failed (with the reason), and
one short summary a day. Commands from the owner: /status and /approve <id>.

The scheduled run reads button presses at its START (`telegram-poll` step), so
an approval made on the phone is uploaded in that same run. Only the owner's
chat is obeyed; a blocked video can never be approved; each press is acted on
once (Telegram's update offset is kept in data/telegram_state.json, which
travels with the bot's state).

The bot token and the owner's chat id live in credentials/telegram.json
(git-ignored, carried to GitHub by Send to GitHub), or TELEGRAM_BOT_TOKEN /
TELEGRAM_CHAT_ID in .env. Never printed.
"""
from __future__ import annotations

import html
import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .config import settings

CREDENTIALS = settings.root / "credentials" / "telegram.json"
STATE = settings.root / "data" / "telegram_state.json"
APPROVABLE = {"awaiting_approval"}
BLOCKED = {"quality_failed", "duplicate_blocked"}


# ------------------------------------------------------------------ settings
def _saved() -> dict:
    try:
        return json.loads(CREDENTIALS.read_text(encoding="utf-8"))
    except Exception:
        return {}


def token() -> str:
    return str(_saved().get("token") or os.getenv("TELEGRAM_BOT_TOKEN") or settings.telegram_bot_token or "").strip()


def chat_id() -> str:
    # The state copy is found by GitHub when this PC cannot reach Telegram
    # (its network blocks it; see connect_from_here).
    return str(_saved().get("chat_id") or os.getenv("TELEGRAM_CHAT_ID") or settings.telegram_chat_id
               or _state().get("chat_id") or "").strip()


def configured() -> bool:
    return bool(token() and chat_id())


def save(token_value: str | None = None, chat: str | None = None) -> None:
    data = _saved()
    if token_value is not None:
        data["token"] = token_value.strip()
    if chat is not None:
        data["chat_id"] = str(chat).strip()
    CREDENTIALS.parent.mkdir(parents=True, exist_ok=True)
    CREDENTIALS.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")


# ------------------------------------------------------------------ Telegram API
def api(method: str, **params) -> dict:
    """One Bot API call. Raises RuntimeError with Telegram's own description."""
    if not token():
        raise RuntimeError("no Telegram bot token saved")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token()}/{method}",
        data=json.dumps(params).encode("utf-8"), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read())
        except Exception:
            body = {"ok": False, "description": f"HTTP {exc.code}"}
    except Exception as exc:
        raise RuntimeError(f"Telegram could not be reached ({type(exc).__name__})") from None
    if not body.get("ok"):
        raise RuntimeError(f"Telegram refused {method}: {body.get('description', 'unknown error')}")
    return body.get("result")


def send(text: str, buttons: list[list[tuple[str, str]]] | None = None) -> bool:
    """Send an HTML message to the owner; buttons are rows of (label, callback data). Never raises."""
    if not configured():
        return False
    params = {"chat_id": chat_id(), "text": text[:3900], "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:
        params["reply_markup"] = {"inline_keyboard": [
            [{"text": label, "callback_data": data} for label, data in row] for row in buttons]}
    try:
        api("sendMessage", **params)
        return True
    except Exception as exc:
        print(f"[telegram] not sent ({exc})")
        return False


def find_owner_chat() -> tuple[str, str]:
    """(chat id, name) of the last private chat that wrote to the bot (the owner pressed Start)."""
    for update in reversed(api("getUpdates", limit=100, timeout=0) or []):
        message = update.get("message") or update.get("edited_message") or {}
        chat = message.get("chat") or {}
        if chat.get("type") == "private":
            return str(chat["id"]), str(chat.get("first_name") or chat.get("username") or "you")
    raise RuntimeError("no message found: open YOUR bot in Telegram (not BotFather), press Start, then try again")


# ------------------------------------------------------------------ events
def _e(value) -> str:
    return html.escape(str(value or ""))


def _channel_name(channel_id: str) -> str:
    try:
        from .channels import get_channel

        return get_channel(channel_id).name
    except Exception:
        return channel_id


def video_event(video_id: int, channel_id: str, title: str, status: str, video_url: str | None = None,
                error: str | None = None, publish_at: str | None = None, qa_note: str = "") -> None:
    """One message for a video that was just built: up, waiting for approval, or stopped.

    `qa_note`: the QA gate's review items (video_qa.warning_text); the video
    still goes up and the owner sees what to check.
    """
    name = _channel_name(channel_id)
    note = f"\n\n{_e(qa_note)}" if qa_note else ""
    if status in {"scheduled", "uploaded"} and video_url:
        when = f"\nGoes public: {_e(publish_at[:16].replace('T', ' '))} UTC" if publish_at else ""
        send(f"✅ <b>{_e(name)}</b>\n{_e(title)}\n{_e(video_url)}{when}{note}")
    elif status in APPROVABLE:
        send(f"🟡 <b>{_e(name)}</b> waits for your approval (#{video_id})\n{_e(title)}{note}",
             buttons=[[("✅ Approve", f"qa:approve:{video_id}"), ("❌ Reject", f"qa:reject:{video_id}")]])
    elif status in BLOCKED:
        send(f"⛔ <b>{_e(name)}</b> blocked (#{video_id})\n{_e(title)}\n<i>{_e((error or status)[:400])}</i>")
    elif status in {"upload_failed", "thumbnail_pending"}:
        send(f"⚠️ <b>{_e(name)}</b> {'upload failed' if status == 'upload_failed' else 'up, but waits for its thumbnail'}"
             f" (#{video_id})\n{_e(title)}\n<i>{_e((error or '')[:300])}</i>{note}")
    elif note:
        # Not up yet (it waits for quota or its thumbnail): the QA warning is
        # still worth knowing now.
        send(f"🔎 <b>{_e(name)}</b> (#{video_id}, {_e(status)})\n{_e(title)}{note}")


def attempt_failed(channel_id: str, kind: str, detail: str) -> None:
    """A video that could not be made at all (no whole script, no topic...)."""
    send(f"⚠️ <b>{_e(_channel_name(channel_id))}</b>: a {_e(kind)} video was not made\n<i>{_e(detail[:400])}</i>")


# ------------------------------------------------------------------ reading the owner's presses
def _set_status(video_id: int, status: str, note: str) -> tuple[str, str] | None:
    """(old status, title) and the new status written; None when there is no such video."""
    from .db import connect

    conn = connect()
    try:
        row = conn.execute("SELECT status, title FROM videos WHERE id = ?", (video_id,)).fetchone()
        if not row:
            return None
        if row[0] in APPROVABLE:
            conn.execute("UPDATE videos SET status = ?, error = ? WHERE id = ?", (status, note, video_id))
            conn.commit()
        return row[0], row[1]
    finally:
        conn.close()


def decide(video_id: int, approve: bool) -> str:
    """Approve (uploaded by this run's retry step) or reject a held video. Words for the reply."""
    found = _set_status(video_id, "rendered" if approve else "rejected",
                        "approved on Telegram" if approve else "rejected on Telegram")
    if found is None:
        return f"#{video_id}: no such video"
    old, title = found
    if old in BLOCKED:
        return f"#{video_id} is blocked ({old}) and cannot be approved."
    if old not in APPROVABLE:
        return f"#{video_id} is not waiting for approval (it is {old})."
    return (f"✅ Approved #{video_id}: it goes up in this run.\n{title}" if approve
            else f"❌ Rejected #{video_id}: it will not be uploaded.\n{title}")


def status_text() -> str:
    from .db import connect

    today = datetime.now(timezone.utc).date().isoformat()
    conn = connect()
    try:
        up = conn.execute("SELECT COUNT(*) FROM videos WHERE video_url IS NOT NULL AND upload_date >= ?",
                          (today,)).fetchone()[0]
        held = conn.execute("SELECT id, title FROM videos WHERE status = 'awaiting_approval' "
                            "ORDER BY id DESC LIMIT 5").fetchall()
        waiting = conn.execute("SELECT COUNT(*) FROM videos WHERE video_url IS NULL AND status IN "
                               "('rendered','upload_failed','daily_upload_pending','queued_for_upload')").fetchone()[0]
    finally:
        conn.close()
    lines = [f"📊 Today (UTC): {up} uploaded, {waiting} waiting to upload."]
    lines += [f"🟡 #{vid} {title[:60]}" for vid, title in held] or ["Nothing waits for approval."]
    return "\n".join(lines)


def connect_from_here() -> str:
    """Token saved but no chat yet: find the owner's chat from wherever this runs.

    The owner's PC network blocks api.telegram.org (2026-12-02), so the dashboard
    only saves the token; the next GitHub run finds the chat (the owner pressed
    Start), keeps its id in data/telegram_state.json and sends a test message.
    """
    chat, name = find_owner_chat()
    state = _state()
    state["chat_id"] = chat
    _save_state(state)
    send(f"✅ Story Bot Studio is connected, {_e(name)}. Alerts will come here.\n"
         "Commands: /status, /approve &lt;id&gt;")
    return f"connected to {name}'s chat"


def poll() -> list[str]:
    """Read new presses and commands; act on the owner's only, each once."""
    if token() and not chat_id():
        return [connect_from_here()]
    if not configured():
        return ["Telegram is not set up; nothing read"]
    state = _state()
    owner = chat_id()
    done: list[str] = []
    updates = api("getUpdates", offset=int(state.get("offset", 0)), limit=100, timeout=0,
                  allowed_updates=["message", "callback_query"]) or []
    for update in updates:
        state["offset"] = int(update["update_id"]) + 1
        _save_state(state)  # saved before acting: a crash never repeats a press
        press = update.get("callback_query")
        message = update.get("message") or {}
        sender = str(((press or {}).get("message") or {}).get("chat", {}).get("id") if press
                     else (message.get("chat") or {}).get("id"))
        if sender != owner:
            done.append(f"ignored an update from another chat")
            continue
        if press:
            data = str(press.get("data") or "")
            parts = data.split(":")
            reply = "Unknown button"
            if len(parts) == 3 and parts[0] == "qa" and parts[1] in {"approve", "reject"} and parts[2].isdigit():
                reply = decide(int(parts[2]), parts[1] == "approve")
            elif len(parts) == 3 and parts[0] == "g" and parts[1] in {"approve", "reject"} and parts[2].isdigit():
                # A Guardian decision (reply to a comment, hide one, add a topic).
                from .guardian import decide as guardian_decide

                reply = guardian_decide(int(parts[2]), parts[1] == "approve")
            try:
                api("answerCallbackQuery", callback_query_id=press["id"], text=reply[:190])
            except Exception:
                pass
            send(_e(reply))
            done.append(reply.splitlines()[0])
            continue
        text = str(message.get("text") or "").strip()
        if text.startswith("/status"):
            send(_e(status_text()))
            done.append("answered /status")
        elif text.startswith("/approve"):
            arg = text.split()[1:2]
            reply = decide(int(arg[0].lstrip("#")), True) if arg and arg[0].lstrip("#").isdigit() \
                else "Write /approve and the video's number, e.g. /approve 1712"
            send(_e(reply))
            done.append(reply.splitlines()[0])
    return done or ["no new presses"]


def daily_summary(force: bool = False) -> str:
    """Once a day, from the day's first run: the last 24 hours. It waited for a run
    after 16:00 UTC, but from 1 Dec GitHub ran only once a day, in the morning, so
    it was never sent (2026-12-02)."""
    from datetime import timedelta

    state = _state()
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    if not force and state.get("summary_day") == today:
        return "summary not due"
    since = (now - timedelta(hours=24)).isoformat()
    from .db import connect

    conn = connect()
    try:
        rows = conn.execute(
            "SELECT channel, SUM(video_url IS NOT NULL), COUNT(*) FROM videos WHERE created_at >= ? "
            "GROUP BY channel ORDER BY channel", (since,)).fetchall()
    finally:
        conn.close()
    lines = [f"🗓 <b>Daily summary</b> (last 24 hours, {today})"]
    lines += [f"• {_e(_channel_name(ch))}: {up or 0} up of {made} made" for ch, up, made in rows] \
        or ["No videos were made in the last 24 hours."]
    try:
        from .guardian import report_lines

        lines += report_lines()
    except Exception:
        pass
    try:
        from . import run_log

        failed = [a for a in run_log.read() if not a.get("ok") and str(a.get("at", "")) >= since]
        if failed:
            lines.append(f"⚠️ {len(failed)} attempt(s) failed in 24 hours; /status for what waits.")
    except Exception:
        pass
    if send("\n".join(lines)):
        state["summary_day"] = today
        _save_state(state)
        return "summary sent"
    return "summary not sent"
