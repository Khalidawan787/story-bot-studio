"""Channel Guardian: watches the bot and every channel, fixes the small things,
asks the owner about the big ones, and reports once a day.

Runs at the end of every daily GitHub run (about every two hours) and from the
dashboard's Guardian tab: `python -m src.cli guardian`.

What it looks at, per channel:
  health      upload pause / quota, a YouTube login that stopped working,
              the last GitHub runs that failed
  videos      videos blocked by Video QA today, videos waiting to upload for
              more than two days, videos waiting for your approval for a day
  thumbnails  what YouTube shows (thumbnail health from the Thumbnail Studio)
  analytics   a day with no views, a sharp drop against the week, a video that
              takes off (with Analytics connected)
  comments    new comments: questions and complaints get a drafted reply,
              spam is flagged
  competitors a competitor video far above its usual views in the last 3 days

What it does by itself (safe): retries a stuck upload, puts a stored thumbnail
card back, adds a follow-up topic for a video that takes off.
What it asks first (Telegram Approve / Reject, or the Guardian tab): posting a
reply to a comment, holding a spam comment for review, pausing a channel's
uploads, resuming them.

Every finding is kept once (by key) in guardian_findings; a new warning or
critical finding is sent to the phone straight away, the rest go into the daily
report. Approvals live in guardian_actions.
"""
from __future__ import annotations

import json
import os
import sqlite3
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config import settings

DAILY_REPORT_HOUR_UTC = 15          # 20:00 in Pakistan
STUCK_AFTER = timedelta(days=2)
APPROVAL_REMIND_AFTER = timedelta(days=1)


@dataclass
class Finding:
    key: str
    channel: str
    area: str
    severity: str        # info | warn | critical
    title: str
    detail: str = ""
    video_id: str = ""
    done: str = ""       # what the Guardian did about it


# ------------------------------------------------------------------ storage

def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    from .db import migrate_other_bot_tables

    migrate_other_bot_tables(conn)  # older bots' layouts first (once per process)
    conn.execute("""CREATE TABLE IF NOT EXISTS guardian_findings (
        key TEXT PRIMARY KEY, channel TEXT, area TEXT, severity TEXT, title TEXT, detail TEXT,
        video_id TEXT, done TEXT, first_seen TEXT, last_seen TEXT, status TEXT DEFAULT 'open', notified INTEGER DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS guardian_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, kind TEXT, payload TEXT, summary TEXT,
        status TEXT DEFAULT 'pending', created_at TEXT, decided_at TEXT, result TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS guardian_seen (
        kind TEXT, item TEXT, seen_at TEXT, PRIMARY KEY (kind, item))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS guardian_meta (k TEXT PRIMARY KEY, v TEXT)""")
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record(findings: list[Finding]) -> list[Finding]:
    """Store the findings; returns the ones that are new (not seen before)."""
    new = []
    conn = _conn()
    try:
        seen_now = {f.key for f in findings}
        for f in findings:
            row = conn.execute("SELECT key FROM guardian_findings WHERE key = ?", (f.key,)).fetchone()
            if row is None:
                conn.execute("""INSERT INTO guardian_findings (key, channel, area, severity, title, detail, video_id,
                                done, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                             (f.key, f.channel, f.area, f.severity, f.title, f.detail[:600], f.video_id,
                              f.done[:300], _now(), _now()))
                new.append(f)
            else:
                conn.execute("""UPDATE guardian_findings SET last_seen = ?, status = 'open', detail = ?,
                                done = CASE WHEN ? != '' THEN ? ELSE done END WHERE key = ?""",
                             (_now(), f.detail[:600], f.done, f.done[:300], f.key))
        # Problems that were open but are not seen any more are resolved.
        for row in conn.execute("SELECT key FROM guardian_findings WHERE status = 'open'").fetchall():
            if row["key"] not in seen_now and not row["key"].startswith(("comment:", "spike:", "hot:")):
                conn.execute("UPDATE guardian_findings SET status = 'resolved' WHERE key = ?", (row["key"],))
        conn.commit()
    finally:
        conn.close()
    return new


def _seen(kind: str, item: str) -> bool:
    conn = _conn()
    try:
        if conn.execute("SELECT 1 FROM guardian_seen WHERE kind = ? AND item = ?", (kind, item)).fetchone():
            return True
        conn.execute("INSERT INTO guardian_seen (kind, item, seen_at) VALUES (?,?,?)", (kind, item, _now()))
        conn.commit()
        return False
    finally:
        conn.close()


def ask(channel_id: str, kind: str, payload: dict, summary: str) -> int:
    """Queue an action that needs the owner's yes; sends Approve / Reject to the phone."""
    from .notifier import notify, on_github

    conn = _conn()
    try:
        cur = conn.execute("INSERT INTO guardian_actions (channel, kind, payload, summary, created_at) VALUES (?,?,?,?,?)",
                           (channel_id, kind, json.dumps(payload, ensure_ascii=False), summary[:900], _now()))
        conn.commit()
        action_id = int(cur.lastrowid)
    finally:
        conn.close()
    buttons = [[("✅ Approve", f"g:approve:{action_id}"), ("❌ Reject", f"g:reject:{action_id}")]] if on_github() else None
    notify(f"🛡 Guardian asks ({channel_id}):\n{summary}" + ("" if buttons else "\n\nDecide on the dashboard: Guardian tab."),
           buttons)
    return action_id


def pending_actions(limit: int = 30) -> list[dict]:
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM guardian_actions ORDER BY (status = 'pending') DESC, id DESC LIMIT ?", (limit,))]
    finally:
        conn.close()


def findings(limit: int = 60) -> list[dict]:
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            """SELECT * FROM guardian_findings ORDER BY (status = 'open') DESC,
               CASE severity WHEN 'critical' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, last_seen DESC LIMIT ?""", (limit,))]
    finally:
        conn.close()


def decide(action_id: int, decision: str, who: str = "owner") -> str:
    """Run (approve) or drop (reject) a queued action."""
    from .channels import get_channel

    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM guardian_actions WHERE id = ?", (action_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return f"Guardian action #{action_id} not found"
    if row["status"] != "pending":
        return f"Guardian action #{action_id} was already {row['status']}"
    result = "rejected"
    if decision == "approve":
        payload = json.loads(row["payload"])
        channel = get_channel(row["channel"])
        try:
            result = _execute(channel, row["kind"], payload)
        except Exception as exc:
            result = f"failed: {str(exc)[:200]}"
    conn = _conn()
    try:
        conn.execute("UPDATE guardian_actions SET status = ?, decided_at = ?, result = ? WHERE id = ?",
                     ("done" if decision == "approve" and not result.startswith("failed") else
                      ("failed" if decision == "approve" else "rejected"), _now(), f"{who}: {result}"[:400], action_id))
        conn.commit()
    finally:
        conn.close()
    return f"Guardian #{action_id} ({row['kind']}): {result}"


def _execute(channel, kind: str, payload: dict) -> str:
    from .youtube_upload import _youtube

    if kind == "reply_comment":
        from .comment_replies import already_replied

        if already_replied(payload["comment_id"]):
            return "already answered by the automatic comment replies"
        youtube = _youtube(channel.client_secret_path, channel.token_path)
        youtube.comments().insert(part="snippet", body={"snippet": {
            "parentId": payload["comment_id"], "textOriginal": payload["reply"][:1000]}}).execute()
        return "reply posted"
    if kind == "hold_comment":
        youtube = _youtube(channel.client_secret_path, channel.token_path)
        youtube.comments().setModerationStatus(id=payload["comment_id"], moderationStatus="heldForReview").execute()
        return "comment held for review"
    if kind == "pause_uploads":
        from .db import set_upload_backoff

        set_upload_backoff(channel.id, "Paused by the owner (Guardian)", hours=float(payload.get("hours", 24)))
        return f"uploads paused for {payload.get('hours', 24)} h"
    if kind == "resume_uploads":
        conn = sqlite3.connect(settings.db_path, timeout=30)
        try:
            conn.execute("DELETE FROM upload_backoff WHERE scope = ?", (channel.id,))
            conn.commit()
        finally:
            conn.close()
        return "uploads resumed"
    raise ValueError(f"unknown action {kind}")


# ------------------------------------------------------------------ watchers

def _videos_rows(sql: str, params: tuple) -> list[sqlite3.Row]:
    if not settings.db_path.exists():
        return []
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def watch_health(channel) -> list[Finding]:
    from .db import active_upload_backoff
    from .youtube_upload import _youtube

    out = []
    pause = active_upload_backoff(channel.id)
    if pause:
        out.append(Finding(f"pause:{channel.id}:{pause[1][:13]}", channel.id, "health", "warn",
                           "Uploads are paused", f"{pause[0][:200]} (until {pause[1][:16]})"))
    try:
        _youtube(channel.client_secret_path, channel.token_path).channels().list(part="id", mine=True).execute()
    except Exception as exc:
        out.append(Finding(f"login:{channel.id}", channel.id, "health", "critical",
                           "YouTube login stopped working", f"Reconnect the channel on the dashboard: {str(exc)[:160]}"))
    return out


def watch_runs() -> list[Finding]:
    """Failed GitHub runs (only inside a GitHub run, where the token is available)."""
    repo, token = os.getenv("GITHUB_REPOSITORY", ""), os.getenv("GITHUB_TOKEN", "")
    if not (repo and token):
        return []
    import urllib.request

    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/runs?per_page=12",
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            runs = json.loads(r.read()).get("workflow_runs", [])
    except Exception:
        return []
    # Only the latest finished run of each workflow counts (a failure that a
    # later run fixed is history), and the hand-run Telegram setup is expected
    # to fail until the owner presses Start on the bot.
    latest: dict[str, dict] = {}
    for run in runs:
        if run.get("status") == "completed" and run.get("name") not in latest:
            latest[str(run.get("name"))] = run
    return [Finding(f"run:{run['id']}", "all", "health", "warn", f"GitHub run failed: {run['name']}",
                    run.get("html_url", "")) for name, run in latest.items()
            if run.get("conclusion") == "failure" and name != "Telegram connect"]


def watch_videos(channel) -> list[Finding]:
    from .pending_uploads import upload_one

    out = []
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    for r in _videos_rows("""SELECT id, title, error FROM videos WHERE channel = ? AND status = 'quality_failed'
                             AND substr(created_at, 1, 10) = ? AND hidden_at IS NULL""", (channel.id, today)):
        out.append(Finding(f"qa:{r['id']}", channel.id, "videos", "info", f"Blocked by Video QA: {r['title'][:70]}",
                           (r["error"] or "")[:300]))
    stuck = _videos_rows("""SELECT id, title, created_at, error FROM videos WHERE channel = ? AND hidden_at IS NULL
                            AND video_url IS NULL AND status IN ('daily_upload_pending', 'rendered', 'upload_failed')""",
                         (channel.id,))
    for r in stuck:
        try:
            age = now - datetime.fromisoformat(r["created_at"]).astimezone(timezone.utc)
        except Exception:
            continue
        if age < STUCK_AFTER:
            continue
        done = ""
        try:
            done = "retried: " + str(upload_one(int(r["id"])))[:200]
        except Exception as exc:
            done = f"retry failed: {str(exc)[:150]}"
        out.append(Finding(f"stuck:{r['id']}", channel.id, "videos", "warn",
                           f"Waiting to upload for {age.days} days: {r['title'][:60]}", (r["error"] or "")[:300], done=done))
    for r in _videos_rows("""SELECT id, title, created_at FROM videos WHERE channel = ? AND status = 'awaiting_approval'
                             AND hidden_at IS NULL""", (channel.id,)):
        try:
            age = now - datetime.fromisoformat(r["created_at"]).astimezone(timezone.utc)
        except Exception:
            continue
        if age >= APPROVAL_REMIND_AFTER:
            out.append(Finding(f"approve:{r['id']}", channel.id, "videos", "warn",
                               f"Waiting for your approval for {age.days} day(s): {r['title'][:60]}",
                               "Approve or reject it in Video QA (or the Telegram message)."))
    return out


def watch_production(channel) -> list[Finding]:
    """Is the channel still making videos? Builds that keep failing (Pondermals
    made nothing on 2 Dec: no image service had quota left) or a whole day
    without a new video. One finding per channel per day."""
    from .run_log import LOG_FILE

    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    try:
        entries = json.loads(LOG_FILE.read_text(encoding="utf-8"))
    except Exception:
        entries = []
    mine = [e for e in entries if isinstance(e, dict) and e.get("channel") == channel.id
            and str(e.get("at", ""))[:10] == today]
    failed = [e for e in mine if not e.get("ok")]
    made = sum(1 for e in mine if e.get("ok"))
    if not made:
        conn = _conn()
        try:
            made = conn.execute("SELECT COUNT(*) FROM videos WHERE channel = ? AND substr(created_at, 1, 10) = ?",
                                (channel.id, today)).fetchone()[0]
        finally:
            conn.close()
    if made:
        return []
    if len(failed) >= 2:
        reason = str(failed[-1].get("detail") or "")[:220]
        return [Finding(f"production:{channel.id}:{today}", channel.id, "videos", "warn",
                        f"No video made today: {len(failed)} builds failed", reason)]
    if now.hour >= 14:
        return [Finding(f"production:{channel.id}:{today}", channel.id, "videos", "warn",
                        "No video made today", "No build ran or finished for this channel since midnight UTC.")]
    return []


def watch_thumbnails(channel) -> list[Finding]:
    from . import ai_studio
    from .thumbnail_memory import card_for

    out = []
    try:
        ai_studio.check_thumbnails(channel, 20)
    except Exception as exc:
        return [Finding(f"thumbcheck:{channel.id}", channel.id, "thumbnails", "info", "Thumbnail check could not run",
                        str(exc)[:200])]
    for row in ai_studio.thumbnail_health(channel.id):
        if not row["problem"]:
            continue
        done = ""
        if card_for(row["video_id"], channel) is not None:
            try:
                done = ai_studio.fix_thumbnail(channel, row["video_id"])
            except Exception as exc:
                done = f"fix failed: {str(exc)[:120]}"
        out.append(Finding(f"thumb:{row['video_id']}:{row['state']}", channel.id, "thumbnails", "warn",
                           f"{row['label']}: {row['title'][:60]}", row.get("note") or "", row["video_id"],
                           done or "left for the daily autopilot (needs a new design)"))
    return out


def watch_analytics(channel) -> list[Finding]:
    from .seo_data import _query, _service, connected

    if not connected(channel):
        return []
    out = []
    service = _service(channel)
    end = datetime.now(timezone.utc).date() - timedelta(days=1)
    start = end - timedelta(days=13)
    days = _query(service, start.isoformat(), end.isoformat(), "views", dimensions="day", sort="day")
    views = [int(d["views"]) for d in days]
    if len(views) >= 8:
        last, week = views[-1], views[-8:-1]
        usual = statistics.mean(week) if week else 0
        if last == 0 and usual > 5:
            out.append(Finding(f"zero:{channel.id}:{end}", channel.id, "analytics", "critical",
                               f"No views at all on {end}", f"The week before averaged {usual:.0f} a day."))
        elif usual >= 20 and last < usual * 0.4:
            out.append(Finding(f"drop:{channel.id}:{end}", channel.id, "analytics", "warn",
                               f"Views fell to {last} on {end}", f"The week before averaged {usual:.0f} a day."))
    rows = _query(service, (end - timedelta(days=2)).isoformat(), end.isoformat(), "views",
                  dimensions="video", sort="-views", maxResults=10)
    if rows:
        typical = statistics.median([int(r["views"]) for r in rows]) or 1
        top = rows[0]
        if int(top["views"]) >= max(100, typical * 4):
            vid = top["video"]
            done = ""
            if not _seen("spike", vid):
                try:
                    from . import ai_studio
                    from .genre_topics import generate_from_prompt

                    title = next((v["title"] for v in ai_studio.our_videos(channel, 50) if v["id"] == vid), vid)
                    key = generate_from_prompt(channel, f"A follow-up to our video \"{title}\", which viewers loved: "
                                                        "go deeper into the most surprising part, new facts only.")
                    done = f"follow-up topic added: {key}"
                except Exception as exc:
                    done = f"follow-up topic not added: {str(exc)[:120]}"
            out.append(Finding(f"spike:{vid}", channel.id, "analytics", "info",
                               f"A video is taking off: {top['views']} views in 3 days", f"https://youtu.be/{vid}",
                               vid, done))
    return out


def watch_comments(channel) -> list[Finding]:
    """New comments: questions and complaints get a drafted reply to approve; spam is flagged."""
    from .youtube_upload import _youtube

    youtube = _youtube(channel.client_secret_path, channel.token_path)
    me = youtube.channels().list(part="id", mine=True).execute()["items"][0]["id"]
    threads = youtube.commentThreads().list(part="snippet", allThreadsRelatedToChannelId=me, maxResults=30,
                                            order="time", textFormat="plainText").execute().get("items", [])
    # First look at a channel: today's comments become the baseline, so the
    # phone is not flooded with replies to old comments. Only new ones count.
    conn = _conn()
    try:
        first = conn.execute("SELECT v FROM guardian_meta WHERE k = ?", (f"comments:{channel.id}",)).fetchone() is None
        conn.execute("INSERT OR REPLACE INTO guardian_meta (k, v) VALUES (?, ?)", (f"comments:{channel.id}", _now()))
        conn.commit()
    finally:
        conn.close()
    if first:
        for t in threads:
            _seen("comment", t["snippet"]["topLevelComment"]["id"])
        return [Finding(f"comments-start:{channel.id}", channel.id, "comments", "info",
                        f"Watching comments from now on ({len(threads)} older ones left as they are)")]
    fresh = []
    for t in threads:
        top = t["snippet"]["topLevelComment"]
        if t["snippet"].get("totalReplyCount", 0) or top["snippet"].get("authorChannelId", {}).get("value") == me:
            continue
        if _seen("comment", top["id"]):
            continue
        fresh.append({"id": top["id"], "video": t["snippet"].get("videoId", ""),
                      "text": top["snippet"].get("textDisplay", "")[:500],
                      "author": top["snippet"].get("authorDisplayName", "")})
    fresh = fresh[:5]     # at most five questions to the phone per run
    if not fresh:
        return []
    from .genre_topics import _script_json

    try:
        verdicts = _script_json(
            f"You moderate the YouTube channel \"{channel.name}\" ({channel.genre}). For each comment decide: "
            "question, complaint, praise, spam or other. For a question or complaint write a short, friendly, "
            "truthful reply in the comment's language (no promises, no links, no invented facts; if unsure, thank "
            "them and say we will look into it). Return JSON only: {\"items\": [{\"id\": \"...\", \"type\": \"...\", "
            "\"reply\": \"...\"}]}\n\n" + "\n".join(f"- id {c['id']}: {c['text']}" for c in fresh)).get("items", [])
    except Exception as exc:
        return [Finding(f"comments:{channel.id}:{datetime.now(timezone.utc).date()}", channel.id, "comments", "info",
                        f"{len(fresh)} new comment(s), not sorted", str(exc)[:150])]
    by_id = {c["id"]: c for c in fresh}
    out = []
    for v in verdicts:
        c = by_id.get(str(v.get("id")))
        if not c:
            continue
        kind = str(v.get("type", "other")).lower()
        if kind in ("question", "complaint") and v.get("reply"):
            action = ask(channel.id, "reply_comment", {"comment_id": c["id"], "reply": v["reply"]},
                         f"{kind.title()} from {c['author']}:\n\"{c['text'][:300]}\"\n\nReply:\n\"{v['reply'][:400]}\"")
            out.append(Finding(f"comment:{c['id']}", channel.id, "comments", "info", f"{kind.title()}: {c['text'][:80]}",
                               f"Reply drafted, waiting for your approval (#{action})", c["video"]))
        elif kind == "spam":
            action = ask(channel.id, "hold_comment", {"comment_id": c["id"]},
                         f"Spam from {c['author']}:\n\"{c['text'][:300]}\"\n\nApprove = hold it for review (hidden).")
            out.append(Finding(f"comment:{c['id']}", channel.id, "comments", "info", f"Spam: {c['text'][:80]}",
                               f"Waiting for your approval (#{action})", c["video"]))
    return out


def watch_competitors(channel) -> list[Finding]:
    from .competitors import overview

    out = []
    since = datetime.now(timezone.utc) - timedelta(days=3)
    for v in overview(channel.id, 10)["videos"]:
        try:
            recent = datetime.fromisoformat(v["published_at"]) >= since
        except Exception:
            recent = False
        if (v.get("ratio") or 0) >= 5 and recent:
            out.append(Finding(f"hot:{v['video_id']}", channel.id, "competitors", "info",
                               f"Competitor hit: {v['title'][:70]} ({v['ratio']}x their usual)",
                               f"{v['competitor_name']} · state: {v['state']}", v["video_id"],
                               "the daily run picks hot topics by itself" if v["state"] == "next" else ""))
    return out


# ------------------------------------------------------------------ run + report

def guardian_enabled() -> bool:
    """GUARDIAN=off in .env (or the GitHub repository variable) switches the Guardian off."""
    return (os.getenv("GUARDIAN") or "on").strip().lower() not in ("off", "false", "0", "no")


def run() -> list[str]:
    from .channels import load_channels
    from .notifier import notify

    if not guardian_enabled():
        return ["[guardian] off (GUARDIAN=off)"]

    found: list[Finding] = watch_runs()
    for channel in load_channels():
        if not channel.token_path.exists():
            continue
        for watcher in (watch_health, watch_production, watch_videos, watch_thumbnails, watch_analytics, watch_comments,
                        watch_competitors):
            try:
                found += watcher(channel)
            except Exception as exc:
                found.append(Finding(f"watcher:{watcher.__name__}:{channel.id}", channel.id, "health", "info",
                                     f"{watcher.__name__} could not run", str(exc)[:200]))
    new = _record(found)
    loud = [f for f in new if f.severity in ("warn", "critical")]
    if loud:
        lines = [f"{'🔴' if f.severity == 'critical' else '🟠'} {f.channel}: {f.title}" +
                 (f"\n   ↳ {f.done}" if f.done else "") for f in loud[:12]]
        notify("🛡 Guardian found:\n" + "\n".join(lines))
    _daily_report()
    return [f"[guardian] {f.severity} {f.channel}: {f.title}" + (f" -> {f.done}" if f.done else "") for f in found] \
        or ["[guardian] all quiet"]


def _daily_report() -> None:
    from .notifier import notify

    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    conn = _conn()
    try:
        sent = conn.execute("SELECT v FROM guardian_meta WHERE k = 'report_day'").fetchone()
        if (sent and sent["v"] == today) or now.hour < DAILY_REPORT_HOUR_UTC:
            return
        rows = conn.execute("SELECT * FROM guardian_findings WHERE last_seen >= ?",
                            ((now - timedelta(days=1)).isoformat(),)).fetchall()
        pending = conn.execute("SELECT COUNT(*) FROM guardian_actions WHERE status = 'pending'").fetchone()[0]
        conn.execute("INSERT OR REPLACE INTO guardian_meta (k, v) VALUES ('report_day', ?)", (today,))
        conn.commit()
    finally:
        conn.close()
    try:
        from .telegram_commands import status_text

        status = status_text()
    except Exception:
        status = ""
    open_rows = [r for r in rows if r["status"] == "open" and r["severity"] != "info"]
    fixed = [r for r in rows if r["done"]]
    lines = [f"🛡 Guardian daily report, {today}", status, "",
             f"Open problems: {len(open_rows)} · handled by itself: {len(fixed)} · waiting for you: {pending}"]
    lines += [f"• {r['channel']}: {r['title'][:80]}" for r in open_rows[:8]]
    if fixed:
        lines.append("\nDone by itself:")
        lines += [f"• {r['title'][:60]} → {r['done'][:80]}" for r in fixed[:8]]
    notify("\n".join(lines))
