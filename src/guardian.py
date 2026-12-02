"""Channel Guardian: an "AI person" on duty for every channel (growth prompt 13, 2026-12-02).

It runs at the end of every scheduled run (`guardian` step, source "ci") and from
the dashboard's "Check now" (source "pc"). Watchers write findings (critical /
warn / info) under a key, so one problem is one row that updates "last seen" and
closes itself when it is gone:

  health       uploads paused by a quota/backoff, a thumbnail hold, a YouTube
               login that no longer refreshes
  runs         the last scheduled GitHub runs failed
  videos       blocked by QA, waiting to upload over 2 days (retried ONCE by
               itself, CI only), waiting for approval over 1 day (reminder)
  thumbnails   what the daily thumbnail audit (thumbnail_audit.py) still sees
  analytics    a day with no new views, views under 40% of the usual, a spike
  comments     new comments only (the first run records a baseline), at most 5
               a run, sorted by the AI into question / praise / spam / abuse
               with a short true reply drafted
  competitors  a competitor video at 5x their usual within 3 days
  topics       a weekly channel audit, and each day one new topic idea

Small, safe things are done alone and logged (one retry). Anything public or
that changes what is made (reply to a comment, hold a comment, add a topic to
the bank) is a pending action approved on Telegram (buttons g:approve:<id> /
g:reject:<id>, owner's chat only) or on the dashboard. The owner's choices
(2026-12-02): comments are read and replies drafted, posted only after approval
(and only once the channel is reconnected with full YouTube access); topics are
suggested, never added by themselves. GUARDIAN=off switches it off.
"""
from __future__ import annotations

import json
import os
import re
import statistics
from datetime import datetime, timedelta, timezone

SEVERITIES = ("critical", "warn", "info")
MAX_COMMENTS = 5
WAITING_DAYS = 2
APPROVAL_DAYS = 1


def enabled() -> bool:
    return os.getenv("GUARDIAN", "on").strip().lower() not in {"off", "0", "false", "no"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime | None = None) -> str:
    return (when or _now()).isoformat(timespec="seconds")


def _parse(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ------------------------------------------------------------------ storage
def _conn():
    from .db import connect

    conn = connect()
    conn.execute("""CREATE TABLE IF NOT EXISTS guardian_findings (
        key TEXT PRIMARY KEY, channel TEXT, watcher TEXT, severity TEXT, title TEXT, detail TEXT,
        done TEXT, first_seen TEXT, last_seen TEXT, resolved_at TEXT, notified INTEGER DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS guardian_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, kind TEXT, channel TEXT, title TEXT,
        payload TEXT, status TEXT, created_at TEXT, decided_at TEXT, result TEXT, notified INTEGER DEFAULT 0)""")
    conn.execute("CREATE TABLE IF NOT EXISTS guardian_memory (key TEXT PRIMARY KEY, value TEXT, at TEXT)")
    conn.execute("""CREATE TABLE IF NOT EXISTS guardian_views (
        channel TEXT, day TEXT, total INTEGER, PRIMARY KEY (channel, day))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS guardian_video_views (
        video_id INTEGER, day TEXT, views INTEGER, PRIMARY KEY (video_id, day))""")
    return conn


def remember(key: str, value: str = "1") -> None:
    conn = _conn()
    try:
        conn.execute("INSERT OR REPLACE INTO guardian_memory VALUES (?, ?, ?)", (key, value, _iso()))
        conn.commit()
    finally:
        conn.close()


def recall(key: str) -> str | None:
    conn = _conn()
    try:
        row = conn.execute("SELECT value FROM guardian_memory WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def finding(key: str, channel: str, watcher: str, severity: str, title: str, detail: str = "",
            done: str = "") -> dict:
    return {"key": key, "channel": channel, "watcher": watcher, "severity": severity,
            "title": title[:200], "detail": str(detail)[:600], "done": done[:300]}


def propose(key: str, kind: str, channel: str, title: str, payload: dict) -> int | None:
    """A pending action for the owner, once per key. Returns its id when it is new."""
    conn = _conn()
    try:
        if conn.execute("SELECT 1 FROM guardian_actions WHERE key = ?", (key,)).fetchone():
            return None
        cur = conn.execute(
            "INSERT INTO guardian_actions (key, kind, channel, title, payload, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (key, kind, channel, title[:300], json.dumps(payload, ensure_ascii=False), _iso()))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


# ------------------------------------------------------------------ outside world (replaced in tests)
def _service(channel):
    from .youtube_upload import _youtube

    return _youtube(channel.client_secret_path, channel.token_path)


def _ai(prompt: str) -> dict:
    from .genre_topics import _script_json

    return _script_json(prompt)


def _send(text: str, buttons=None) -> bool:
    from .telegram_bot import send

    return send(text, buttons=buttons)


def _channels() -> list:
    from .channels import load_channels

    return [c for c in load_channels() if c.token_path.is_file()]


def _connect_db():
    from .db import connect

    return connect()


# ------------------------------------------------------------------ watchers
def watch_health(channels, source: str) -> list[dict]:
    from .db import active_upload_backoff

    found = []
    for ch in channels:
        backoff = active_upload_backoff(ch.id)
        if backoff:
            reason, until = backoff
            found.append(finding(f"health:backoff:{ch.id}", ch.id, "health", "warn",
                                 f"{ch.name}: uploads paused until {until}", reason))
        try:
            from .pending_uploads import thumbnail_wait_reason

            wait = thumbnail_wait_reason(ch.id)
            if wait:
                found.append(finding(f"health:thumbhold:{ch.id}", ch.id, "health", "info",
                                     f"{ch.name}: new videos wait for their thumbnail", wait))
        except Exception:
            pass
        for label, path in (("upload", ch.token_path),
                            ("analytics", ch.token_path.with_name(f"token_{ch.id}_analytics.json"))):
            if not path.is_file():
                continue
            problem = _login_problem(path)
            if problem:
                found.append(finding(f"health:login:{label}:{ch.id}", ch.id, "health",
                                     "critical" if label == "upload" else "warn",
                                     f"{ch.name}: the YouTube {label} login stopped working",
                                     f"{problem}. Reconnect it on the dashboard, then Send to GitHub."))
    return found


def _login_problem(path) -> str:
    """'' when the saved login still works (refreshed in memory only, never written)."""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials

        creds = Credentials.from_authorized_user_file(str(path))
        if creds.valid:
            return ""
        if not creds.refresh_token:
            return "no refresh token"
        creds.refresh(Request())
        return ""
    except Exception as exc:
        text = str(exc)
        if "invalid_grant" in text or "expired or revoked" in text:
            return "Google says the login was revoked or expired (invalid_grant)"
        if "Unable to find" in text or "Failed to establish" in text or "timed out" in text.lower():
            return ""  # no internet here: not the login's fault
        return text[:200]


def watch_runs(source: str) -> list[dict] | None:
    """None when the GitHub API cannot be read here (the findings stay as they are)."""
    from . import github_artifacts

    if not github_artifacts.available():
        return None
    data = json.loads(github_artifacts.github("actions/runs?per_page=30"))
    runs = [r for r in data.get("workflow_runs") or [] if r.get("status") == "completed"]
    # Only the latest finished run of each workflow counts: a failure that a
    # later run fixed is history (copied from the Chronovanta bot, prompt 21).
    # Workflows run by hand (Studio export, setup) are not watched.
    latest: dict[str, dict] = {}
    for run in runs:
        name = str(run.get("name") or "")
        if run.get("event") == "workflow_dispatch" and name != "Daily videos":
            continue
        if any(word in name.lower() for word in ("setup", "connect", "studio export")):
            continue
        latest.setdefault(name, run)
    return [finding(f"runs:{name}", "", "runs", "critical" if name == "Daily videos" else "warn",
                    f"GitHub run failed: {name}", run.get("html_url") or "")
            for name, run in latest.items() if run.get("conclusion") in {"failure", "timed_out"}]


def watch_videos(source: str) -> list[dict]:
    found = []
    now = _now()
    conn = _connect_db()
    try:
        rows = conn.execute(
            "SELECT id, channel, title, status, error, created_at, video_url FROM videos "
            "WHERE created_at >= ? ORDER BY id", (_iso(now - timedelta(days=14)),)).fetchall()
    finally:
        conn.close()
    for vid, channel, title, status, error, created, url in rows:
        age = now - (_parse(created) or now)
        if status == "quality_failed" and age <= timedelta(days=2):
            found.append(finding(f"videos:blocked:{vid}", channel, "videos", "info",
                                 f"#{vid} blocked: {title}", error or ""))
        elif status in {"rendered", "upload_failed", "daily_upload_pending"} and not url \
                and age > timedelta(days=WAITING_DAYS):
            done = ""
            if source == "ci" and not recall(f"retried:{vid}"):
                # One retry by itself, remembered, never a second.
                remember(f"retried:{vid}")
                try:
                    from .pending_uploads import upload_one

                    done = f"retried once: {upload_one(vid)}"
                except Exception as exc:
                    done = f"retried once: failed ({exc})"
            found.append(finding(f"videos:waiting:{vid}", channel, "videos", "warn",
                                 f"#{vid} waiting to upload for {age.days} days: {title}",
                                 error or status, done))
        elif status == "thumbnail_pending" and url and age > timedelta(days=WAITING_DAYS):
            found.append(finding(f"videos:nothumb:{vid}", channel, "videos", "warn",
                                 f"#{vid} private for {age.days} days, waiting for its thumbnail", url))
        elif status == "awaiting_approval" and age > timedelta(days=APPROVAL_DAYS):
            day = now.date().isoformat()
            done = ""
            if source == "ci" and not recall(f"remind:{vid}:{day}"):
                remember(f"remind:{vid}:{day}")
                _send(f"🟡 Reminder: #{vid} still waits for your approval\n{_e(title)}",
                      buttons=[[("✅ Approve", f"qa:approve:{vid}"), ("❌ Reject", f"qa:reject:{vid}")]])
                done = "reminded on Telegram"
            found.append(finding(f"videos:approval:{vid}", channel, "videos", "warn",
                                 f"#{vid} waits for approval for {age.days} day(s): {title}", "", done))
    return found


def watch_production(channels, now: datetime | None = None) -> list[dict]:
    """Is every channel still making videos? (prompt 21, from the Chronovanta bot)

    Per channel per UTC day: nothing made and 2+ builds failed -> "No video made
    today: N builds failed" with the last error; nothing made by 14:00 UTC ->
    "No video made today". The key holds the date, so the phone hears it once."""
    from .run_log import read

    now = now or _now()
    today = now.date().isoformat()
    entries = [e for e in read() if isinstance(e, dict) and str(e.get("at", ""))[:10] == today]
    conn = _connect_db()
    try:
        made = dict(conn.execute("SELECT channel, COUNT(*) FROM videos WHERE substr(created_at, 1, 10) = ? "
                                 "GROUP BY channel", (today,)).fetchall())
    finally:
        conn.close()
    found = []
    for ch in channels:
        mine = [e for e in entries if e.get("channel") == ch.id]
        if made.get(ch.id) or any(e.get("ok") for e in mine):
            continue
        failed = [e for e in mine if not e.get("ok")]
        if len(failed) >= 2:
            found.append(finding(f"production:{ch.id}:{today}", ch.id, "videos", "warn",
                                 f"{ch.name}: no video made today: {len(failed)} builds failed",
                                 str(failed[-1].get("detail") or "")[:300]))
        elif now.hour >= 14:
            found.append(finding(f"production:{ch.id}:{today}", ch.id, "videos", "warn",
                                 f"{ch.name}: no video made today",
                                 "No build ran or finished for this channel since midnight UTC."))
    return found


def watch_thumbnails(channels) -> list[dict]:
    from .thumbnail_audit import summary

    found = []
    for ch in channels:
        problems = summary(ch.id).get("problems") or []
        for p in problems[:5]:
            found.append(finding(f"thumbs:{ch.id}:{p['video_id']}", ch.id, "thumbnails", "warn",
                                 f"{ch.name}: thumbnail {p['state']} on '{str(p['title'])[:60]}'",
                                 p.get("note") or "", "the daily audit fixes up to 3 a channel"))
    return found


def watch_analytics(channels) -> list[dict]:
    """Snapshot today's views (videos.views, refreshed earlier in the run) and compare days."""
    found = []
    day = _now().date().isoformat()
    conn = _connect_db()
    try:
        rows = conn.execute("SELECT id, channel, title, COALESCE(views, 0) FROM videos "
                            "WHERE video_url IS NOT NULL AND video_url != ''").fetchall()
    finally:
        conn.close()
    g = _conn()
    try:
        totals: dict[str, int] = {}
        for vid, channel, _title, views in rows:
            totals[channel] = totals.get(channel, 0) + int(views or 0)
            g.execute("INSERT OR REPLACE INTO guardian_video_views VALUES (?, ?, ?)", (vid, day, int(views or 0)))
        for channel, total in totals.items():
            g.execute("INSERT OR REPLACE INTO guardian_views VALUES (?, ?, ?)", (channel, day, total))
        g.commit()
        names = {c.id: c for c in channels}
        for channel in totals:
            history = g.execute("SELECT day, total FROM guardian_views WHERE channel = ? ORDER BY day DESC LIMIT 15",
                                (channel,)).fetchall()
            if len(history) < 5:
                continue  # a baseline first
            gains = [a[1] - b[1] for a, b in zip(history, history[1:])]
            today, usual = gains[0], statistics.median(gains[1:8])
            name = getattr(names.get(channel), "name", channel)
            if today <= 0 and usual > 0:
                found.append(finding(f"analytics:zero:{channel}", channel, "analytics", "warn",
                                     f"{name}: no new views since yesterday", f"usual gain {usual:.0f} a day"))
            elif usual >= 20 and today < usual * 0.4:
                found.append(finding(f"analytics:low:{channel}", channel, "analytics", "warn",
                                     f"{name}: views fell to {today} (usual {usual:.0f})", ""))
            elif usual > 0 and today >= max(50, usual * 3):
                top = g.execute(
                    """SELECT t.video_id, t.views - COALESCE(y.views, 0) AS gain FROM guardian_video_views t
                       LEFT JOIN guardian_video_views y ON y.video_id = t.video_id AND y.day = ?
                       WHERE t.day = ? ORDER BY gain DESC LIMIT 40""", (history[1][0], day)).fetchall()
                hit = next(((v, gain) for v, gain in top if any(r[0] == v and r[1] == channel for r in rows)), None)
                title = next((r[2] for r in rows if hit and r[0] == hit[0]), "")
                found.append(finding(f"analytics:spike:{channel}:{day}", channel, "analytics", "info",
                                     f"{name}: views jumped to {today} (usual {usual:.0f})",
                                     f"top video: {title} (+{hit[1] if hit else '?'})"))
                if hit and names.get(channel) is not None and _topics_allowed(names[channel]):
                    _suggest_topic(names[channel], f"follow-up:{hit[0]}",
                                   f"A follow-up to our video that is taking off: \"{title}\"")
    finally:
        g.close()
    return found


def _topics_allowed(channel) -> bool:
    """Fact-checked channels take subjects from their lists, news from today's news."""
    from .verified_facts import is_verified_channel

    return not is_verified_channel(channel) and getattr(channel, "genre", "") != "trending"


def _suggest_topic(channel, key: str, reason: str) -> int | None:
    """An idea (title and first-line hook) for the owner to approve into the topic bank."""
    if recall(f"topic:{channel.id}:{key}"):
        return None
    remember(f"topic:{channel.id}:{key}")
    answer = _ai(
        f"You plan videos for the YouTube channel \"{channel.name}\" ({getattr(channel, 'genre', '')}). "
        f"{reason}. Suggest ONE new video idea in our own words (never copy a title), with a first spoken "
        "line that hooks in one sentence. Return ONLY JSON: {\"title\": str, \"hook\": str}.")
    title, hook = str(answer.get("title") or "").strip(), str(answer.get("hook") or "").strip()
    if not title:
        return None
    return propose(f"topic:{channel.id}:{key}", "add_topic", channel.id, f"{channel.name}: {title}",
                   {"title": title, "hook": hook, "reason": reason})


def _youtube_channel_id(youtube) -> str:
    items = youtube.channels().list(part="id", mine=True).execute().get("items") or []
    return items[0]["id"] if items else ""


def watch_comments(channels) -> list[dict]:
    found = []
    for ch in channels:
        if getattr(ch, "made_for_kids", False):
            continue  # comments are off on made-for-kids videos
        youtube = _service(ch)
        own = _youtube_channel_id(youtube)
        if not own:
            continue
        threads = youtube.commentThreads().list(
            part="snippet", allThreadsRelatedToChannelId=own, order="time", maxResults=50,
            textFormat="plainText").execute().get("items") or []
        comments = []
        for t in threads:
            top = (t.get("snippet") or {}).get("topLevelComment") or {}
            s = top.get("snippet") or {}
            if s.get("authorChannelId", {}).get("value") == own:
                continue  # our own comment
            comments.append({"id": top.get("id"), "thread": t.get("id"), "video": s.get("videoId"),
                             "author": s.get("authorDisplayName"), "text": s.get("textDisplay") or "",
                             "at": s.get("publishedAt") or ""})
        mark = f"comments:{ch.id}:since"
        since = recall(mark)
        newest = max((c["at"] for c in comments), default="")
        if since is None:
            # The first run only records where "new" starts: no old comments.
            remember(mark, newest or _iso())
            continue
        fresh = sorted((c for c in comments if c["at"] > since), key=lambda c: c["at"])[:MAX_COMMENTS]
        for c in fresh:
            kind, reply = _classify(ch, c)
            if kind in {"question", "praise"} and reply:
                propose(f"reply:{c['id']}", "reply_comment", ch.id, f"{ch.name}: reply to {c['author']}",
                        {**c, "kind": kind, "reply": reply})
            elif kind in {"spam", "abuse"}:
                propose(f"hold:{c['id']}", "hold_comment", ch.id, f"{ch.name}: hide {kind} from {c['author']}",
                        {**c, "kind": kind})
            found.append(finding(f"comment:{c['id']}", ch.id, "comments", "info",
                                 f"{ch.name}: {kind} from {c['author']}", c["text"][:300]))
        if fresh:
            remember(mark, fresh[-1]["at"])
    return found


def _classify(channel, comment: dict) -> tuple[str, str]:
    try:
        answer = _ai(
            f"A viewer commented on a video of the YouTube channel \"{channel.name}\":\n\"{comment['text'][:800]}\"\n"
            "Classify it as question, praise, spam, abuse or other. For a question or praise, write a short "
            "friendly reply (under 200 characters) that is true: no promises, no facts you are not sure of, no links. "
            "Return ONLY JSON: {\"kind\": str, \"reply\": str}.")
        kind = str(answer.get("kind") or "other").strip().lower()
        return (kind if kind in {"question", "praise", "spam", "abuse"} else "other"), \
            str(answer.get("reply") or "").strip()[:300]
    except Exception as exc:
        print(f"[guardian] comment not classified ({exc})")
        return "other", ""


def watch_competitors(channels) -> list[dict]:
    from .competitors import _conn as comp_conn, refresh

    # Read every channel's competitors (at most every 12 hours, refresh's own
    # limit): Crime and Kids rarely ask for a competitor topic, so their
    # "Trending abhi" went days old (2026-12-02).
    for ch in channels:
        if getattr(ch, "competitors", ()):
            try:
                refresh(ch)
            except Exception as exc:
                print(f"[guardian] {ch.id}: competitors not read ({exc})")
    found = []
    since = _iso(_now() - timedelta(days=3))
    conn = comp_conn()
    try:
        for ch in channels:
            rows = conn.execute(
                "SELECT video_id, title, ratio FROM competitor_videos WHERE channel = ? AND published_at >= ? "
                "AND ratio >= 5 ORDER BY ratio DESC LIMIT 3", (ch.id, since)).fetchall()
            for vid, title, ratio in rows:
                found.append(finding(f"competitor:{ch.id}:{vid}", ch.id, "competitors", "info",
                                     f"{ch.name}: a competitor video at {ratio:.0f}x their usual",
                                     f"{title} https://www.youtube.com/watch?v={vid}"))
    finally:
        conn.close()
    return found


def watch_topics(channels) -> list[dict]:
    """Weekly audit per channel; one topic idea a day for channels that may take one."""
    found = []
    now = _now()
    week = now.strftime("%G-W%V")
    conn = _connect_db()
    try:
        for ch in channels:
            # Seen on every run of the week, so it stays open until the
            # next week's audit replaces it.
            made = conn.execute("SELECT COUNT(*), SUM(status = 'quality_failed') FROM videos WHERE channel = ? "
                                "AND created_at >= ?", (ch.id, _iso(now - timedelta(days=7)))).fetchone()
            views = [r[0] for r in conn.execute(
                "SELECT COALESCE(views, 0) FROM videos WHERE channel = ? AND video_url IS NOT NULL "
                "AND created_at >= ? AND created_at < ?",
                (ch.id, _iso(now - timedelta(days=17)), _iso(now - timedelta(days=3)))).fetchall()]
            found.append(finding(f"audit:{ch.id}:{week}", ch.id, "topics", "info",
                                 f"{ch.name}: weekly audit",
                                 f"{made[0] or 0} videos made in 7 days, {made[1] or 0} blocked by QA; "
                                 f"median views (3-17 days old): {statistics.median(views) if views else 0:.0f}"))
            day = now.date().isoformat()
            if _topics_allowed(ch) and not recall(f"topicday:{ch.id}:{day}"):
                remember(f"topicday:{ch.id}:{day}")
                best = _best_source(ch)
                if best:
                    _suggest_topic(ch, f"day:{day}", best)
    finally:
        conn.close()
    return found


def _best_source(channel) -> str:
    """What today's idea grows from: a competitor hit, else our own best recent video."""
    try:
        from .competitors import _conn as comp_conn

        c = comp_conn()
        try:
            row = c.execute("SELECT title, ratio FROM competitor_videos WHERE channel = ? AND used_at IS NULL "
                            "ORDER BY ratio DESC LIMIT 1", (channel.id,)).fetchone()
        finally:
            c.close()
        if row and float(row[1] or 0) >= 2:
            return f"A competitor's video is doing {float(row[1]):.0f}x their usual: \"{row[0]}\" (take only the subject)"
    except Exception:
        pass
    conn = _connect_db()
    try:
        row = conn.execute("SELECT title, views FROM videos WHERE channel = ? AND video_url IS NOT NULL "
                           "AND created_at >= ? ORDER BY views DESC LIMIT 1",
                           (channel.id, _iso(_now() - timedelta(days=30)))).fetchone()
    finally:
        conn.close()
    return f"Our best video this month is \"{row[0]}\" ({row[1]} views)" if row and row[1] else ""


# ------------------------------------------------------------------ the run
def _e(text) -> str:
    import html

    return html.escape(str(text or ""))


def run(source: str = "ci") -> list[str]:
    """Every watcher once; new warn/critical findings go to the phone once."""
    if not enabled():
        return ["Guardian is off (GUARDIAN=off)"]
    channels = _channels()
    steps = [("health", lambda: watch_health(channels, source)),
             ("runs", lambda: watch_runs(source)),
             ("videos", lambda: watch_videos(source)),
             ("thumbnails", lambda: watch_thumbnails(channels))]
    if source == "ci":
        # These change state or spend quota once per day/comment: only the
        # scheduled run does them, so the PC never doubles them.
        steps += [("production", lambda: watch_production(channels)),
                  ("analytics", lambda: watch_analytics(channels)),
                  ("comments", lambda: watch_comments(channels)),
                  ("competitors", lambda: watch_competitors(channels)),
                  ("topics", lambda: watch_topics(channels))]
    lines: list[str] = []
    for name, step in steps:
        try:
            result = step()
        except Exception as exc:
            result = [finding(f"guardian:{name}", "", name, "info", f"the {name} watcher could not run",
                              f"{type(exc).__name__}: {exc}")]
            lines.append(f"{name}: could not run ({exc})")
            _store(name, result, close=False)
            continue
        if result is None:
            lines.append(f"{name}: not available here")
            continue
        _store(name, result, close=True)
        lines.append(f"{name}: {len(result)} finding(s)")
    if source == "ci":
        lines += _notify()
    return lines


def _store(watcher: str, found: list[dict], close: bool) -> None:
    conn = _conn()
    try:
        now = _iso()
        keys = {f["key"] for f in found}
        for f in found:
            row = conn.execute("SELECT key FROM guardian_findings WHERE key = ?", (f["key"],)).fetchone()
            if row:
                conn.execute("UPDATE guardian_findings SET severity = ?, title = ?, detail = ?, last_seen = ?, "
                             "resolved_at = NULL, done = CASE WHEN ? != '' THEN ? ELSE done END WHERE key = ?",
                             (f["severity"], f["title"], f["detail"], now, f["done"], f["done"], f["key"]))
            else:
                conn.execute("INSERT INTO guardian_findings (key, channel, watcher, severity, title, detail, done, "
                             "first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (f["key"], f["channel"], f["watcher"], f["severity"], f["title"], f["detail"],
                              f["done"], now, now))
        if close:
            # What this watcher no longer sees is fixed: it closes by itself.
            for (key,) in conn.execute("SELECT key FROM guardian_findings WHERE watcher = ? AND resolved_at IS NULL",
                                       (watcher,)).fetchall():
                if key not in keys:
                    conn.execute("UPDATE guardian_findings SET resolved_at = ? WHERE key = ?", (now, key))
        conn.commit()
    finally:
        conn.close()


def _notify() -> list[str]:
    """New warn/critical findings in one message, and each new action once, with buttons."""
    conn = _conn()
    try:
        new = conn.execute("SELECT key, severity, title, detail FROM guardian_findings WHERE resolved_at IS NULL "
                           "AND notified = 0 AND severity IN ('critical', 'warn') "
                           "ORDER BY severity = 'critical' DESC, first_seen").fetchall()
        actions = conn.execute("SELECT id, kind, title, payload FROM guardian_actions WHERE status = 'pending' "
                               "AND notified = 0 ORDER BY id").fetchall()
    finally:
        conn.close()
    sent: list[str] = []
    if new:
        lines = [f"🛡 <b>Guardian</b>: {len(new)} new problem(s)"]
        lines += [f"{'🔴' if s == 'critical' else '🟠'} {_e(t)}" + (f"\n   <i>{_e(d[:160])}</i>" if d else "")
                  for _k, s, t, d in new[:8]]
        if len(new) > 8:
            lines.append(f"... and {len(new) - 8} more on the dashboard (Guardian)")
        if _send("\n".join(lines)):
            _mark("guardian_findings", "key", [k for k, *_ in new])
            sent.append(f"phone: {len(new)} new problem(s)")
    done_ids = []
    for aid, kind, title, payload in actions[:10]:
        data = json.loads(payload or "{}")
        body = {"reply_comment": f"💬 {_e(title)}\n“{_e(data.get('text', '')[:300])}”\n\nDraft reply:\n{_e(data.get('reply'))}",
                "hold_comment": f"🚫 {_e(title)}\n“{_e(data.get('text', '')[:300])}”\n\nHide it (held for review)?",
                "add_topic": f"💡 {_e(title)}\nHook: {_e(data.get('hook'))}\n<i>{_e(data.get('reason'))}</i>\n\nAdd it to the topic bank?",
                }.get(kind, _e(title))
        if _send(body, buttons=[[("✅ Approve", f"g:approve:{aid}"), ("❌ Reject", f"g:reject:{aid}")]]):
            done_ids.append(aid)
    if done_ids:
        _mark("guardian_actions", "id", done_ids)
        sent.append(f"phone: {len(done_ids)} decision(s) asked")
    return sent


def _mark(table: str, column: str, values: list) -> None:
    conn = _conn()
    try:
        conn.executemany(f"UPDATE {table} SET notified = 1 WHERE {column} = ?", [(v,) for v in values])
        conn.commit()
    finally:
        conn.close()


# ------------------------------------------------------------------ decisions
def decide(action_id: int, approve: bool) -> str:
    """Approve (carried out now, once) or reject a pending action. Words for the reply."""
    conn = _conn()
    try:
        row = conn.execute("SELECT kind, channel, title, payload, status FROM guardian_actions WHERE id = ?",
                           (action_id,)).fetchone()
        if not row:
            return f"Action {action_id}: not found"
        kind, channel_id, title, payload, status = row
        # Claimed in one step: a second press finds it no longer pending.
        claimed = conn.execute("UPDATE guardian_actions SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
                               ("running" if approve else "rejected", _iso(), action_id)).rowcount
        conn.commit()
    finally:
        conn.close()
    if not claimed:
        return f"Action {action_id} was already {status}."
    if not approve:
        return f"❌ Rejected: {title}"
    try:
        result = _carry_out(kind, channel_id, json.loads(payload or "{}"))
        status = "done"
    except Exception as exc:
        result, status = f"failed: {exc}", "failed"
    conn = _conn()
    try:
        conn.execute("UPDATE guardian_actions SET status = ?, result = ? WHERE id = ?", (status, result[:500], action_id))
        conn.commit()
    finally:
        conn.close()
    return f"{'✅' if status == 'done' else '⚠️'} {title}: {result}"


def _carry_out(kind: str, channel_id: str, data: dict) -> str:
    from .channels import get_channel

    channel = get_channel(channel_id)
    if kind == "add_topic":
        from .genre_topics import generate_from_prompt

        prompt = f"{data['title']}. Open with this hook: {data.get('hook', '')}"
        key = generate_from_prompt(channel, prompt, scenes=8)
        return f"added to the topic bank ({key})"
    youtube = _service(channel)
    try:
        if kind == "reply_comment":
            youtube.comments().insert(part="snippet", body={"snippet": {
                "parentId": data["id"], "textOriginal": data["reply"]}}).execute()
            return "reply posted"
        if kind == "hold_comment":
            youtube.comments().setModerationStatus(id=data["id"], moderationStatus="heldForReview").execute()
            return "comment held for review"
    except Exception as exc:
        if "insufficient" in str(exc).lower() or "403" in str(exc):
            raise RuntimeError("this channel's login may not manage comments; reconnect it on the dashboard "
                               "(full YouTube access), then Send to GitHub") from None
        raise
    raise RuntimeError(f"unknown action {kind}")


# ------------------------------------------------------------------ views for the dashboard and the daily report
def overview(db_path=None) -> dict:
    """Waiting decisions, open findings, resolved ones (from this DB or a copy of the CI one)."""
    import sqlite3

    if db_path is not None:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    else:
        conn = _conn()
    try:
        conn.row_factory = sqlite3.Row
        try:
            actions = [dict(r) for r in conn.execute("SELECT * FROM guardian_actions ORDER BY status = 'pending' DESC, id DESC LIMIT 60")]
            open_ = [dict(r) for r in conn.execute(
                "SELECT * FROM guardian_findings WHERE resolved_at IS NULL "
                "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, last_seen DESC LIMIT 200")]
            closed = [dict(r) for r in conn.execute(
                "SELECT * FROM guardian_findings WHERE resolved_at IS NOT NULL ORDER BY resolved_at DESC LIMIT 60")]
        except sqlite3.OperationalError:
            return {"actions": [], "open": [], "closed": []}
    finally:
        conn.close()
    for a in actions:
        try:
            a["data"] = json.loads(a.get("payload") or "{}")
        except Exception:
            a["data"] = {}
    return {"actions": actions, "open": open_, "closed": closed}


def report_lines() -> list[str]:
    """For the daily Telegram summary."""
    view = overview()
    crit = sum(1 for f in view["open"] if f["severity"] == "critical")
    warn = sum(1 for f in view["open"] if f["severity"] == "warn")
    waiting = sum(1 for a in view["actions"] if a["status"] == "pending")
    comp = [f for f in view["open"] if f["watcher"] == "competitors"][:2]
    lines = [f"🛡 Guardian: {crit} critical, {warn} warnings open, {waiting} decision(s) waiting"]
    lines += [f"📈 {_e(f['title'])}" for f in comp]
    return lines
