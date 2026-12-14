"""Story Bot STUDIO — the upgraded multi-channel dashboard (Codex bot).

Runs on port 8000 (the old simple bot uses 5000 — don't confuse them).
Dark theme, one tab per channel, and the full power features: 1203-topic kids
bank, batch, daily, retry queue, asset coverage, per-video upload/delete, and
free-Gemini genre topics. Reuses the mature backend.

Run:  .venv\\Scripts\\python.exe web_dashboard.py   -> opens http://127.0.0.1:8000
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

os.chdir(os.path.dirname(os.path.abspath(__file__)))

from flask import Flask, request, redirect, url_for, send_file, render_template_string, flash, jsonify, abort

from src.config import dashboard_automation_on, set_dashboard_automation, settings
from src.channels import load_channels, get_channel
from src import channel_factory, github_identity, setup_guide, slots
from src.language import LANGUAGES
from src.daily_runner import (
    run_daily_batch, run_long_batch, run_long_video, run_offline_buffer,
    videos_generated_today_count, short_videos_generated_today_count, long_videos_generated_today_count,
)
from src.pipeline import run_pipeline
from src.lessons import load_lesson_for, load_topics_for
from src.genre_topics import generate_genre_topics
from src.pending_uploads import retry_pending_uploads, upload_one, uploads_today_count, upload_limit_for_channel
from src.image_assets import (asset_stats, generate_missing_assets, upgrade_low_quality_assets,
                              pollinations_key_configured, save_pollinations_api_key)
from src.db import active_upload_backoff, api_usage_today, approval_mode_enabled, cleanup_uploaded_videos, delete_video, set_approval_mode, set_drive_url, social_uploads_for_channel
from src import drive_storage, youtube_accounts, youtube_analytics, social_accounts, social_publish, upload_queue
from src.notifier import is_configured as notifications_configured, notify

app = Flask(__name__)
# A channel with no YouTube login must never open Google's desktop login from
# inside the dashboard: nobody sees that browser, so the page hangs. The
# Connect YouTube button is the way to log in here.
os.environ.setdefault("NO_INTERACTIVE_AUTH", "1")
app.secret_key = "story-bot-studio"


@app.template_filter("localdt")
def local_datetime(value):
    if not value:
        return "Unknown time"
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().strftime("%A, %d %b %Y, %I:%M %p")
    except (TypeError, ValueError):
        return str(value)


def _dashboard_port() -> int:
    try:
        return max(1, min(65535, int(os.getenv("DASHBOARD_PORT", "8000"))))
    except ValueError:
        return 8000


PORT = _dashboard_port()
JOBS = {}


def channel_rows(channel_id: str, content_type: str | None = None, view: str = "all",
                 account_id: str | None = None) -> list[sqlite3.Row]:
    if not settings.db_path.exists():
        return []
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        where = "channel = ? AND hidden_at IS NULL"
        params: list[object] = [channel_id]
        # With several YouTube channels connected, show one at a time.
        if account_id:
            where += " AND COALESCE(account, 'main') = ?"
            params.append(account_id)
        if content_type in {"short", "long"}:
            where += " AND COALESCE(content_type, 'short') = ?"
            params.append(content_type)
        if view == "unuploaded":
            where += " AND video_url IS NULL"
        return conn.execute(
            f"""
            SELECT id, job_id, topic, title, video_path, thumbnail_path,
                   video_url, status, error, created_at, drive_url, publish_at, upload_date,
                   COALESCE(content_type, 'short') AS content_type, quality_report,
                   COALESCE(upload_progress, 0) AS upload_progress,
                   COALESCE(account, 'main') AS account
            FROM videos WHERE {where} ORDER BY id DESC
            """,
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _dir_mb(path: Path) -> int:
    total = 0
    if path.exists():
        for f in path.rglob("*"):
            if f.is_file():
                try:
                    total += f.stat().st_size
                except OSError:
                    pass
    return round(total / (1024 * 1024))


def upcoming_schedule(channel_id: str, limit: int = 30) -> list[sqlite3.Row]:
    if not settings.db_path.exists():
        return []
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            """SELECT title, publish_at, status, COALESCE(content_type,'short') AS content_type
               FROM videos WHERE channel = ? AND publish_at IS NOT NULL
               ORDER BY publish_at ASC LIMIT ?""",
            (channel_id, limit),
        ).fetchall()
    finally:
        conn.close()


def storage_info() -> dict:
    return {
        "runs_mb": _dir_mb(settings.runs_dir),
        "assets_mb": _dir_mb(settings.root / "assets"),
        "drive": drive_storage.is_connected(),
    }


def youtube_project_status(channel) -> dict:
    try:
        fingerprint = hashlib.sha256(channel.client_secret_path.read_bytes()).hexdigest()[:12]
    except OSError:
        return {"fingerprint": "missing", "shared_with": [], "independent": False}
    shared = []
    for other in load_channels():
        try:
            other_fingerprint = hashlib.sha256(other.client_secret_path.read_bytes()).hexdigest()[:12]
        except OSError:
            continue
        if other_fingerprint == fingerprint:
            shared.append(other.name)
    return {"fingerprint": fingerprint, "shared_with": shared, "independent": len(shared) == 1}


def api_center(channel) -> dict:
    used = api_usage_today("openai", "image")
    return {
        "youtube_pause": active_upload_backoff(channel.id),
        "youtube_project": youtube_project_status(channel),
        "gemini": bool(settings.gemini_api_key),
        "openai": bool(settings.openai_api_key),
        "openai_images_used": used,
        "openai_images_limit": settings.openai_image_daily_limit,
        "pollinations": settings.enable_pollinations_images,
        "pollinations_key": pollinations_key_configured(),
        "openverse": True, "wikimedia": True,
        "notifications": notifications_configured(),
        "thumbnails_allowed": _thumbnails_allowed(channel.id),
        "pexels_key": _pexels_key_saved(),
    }


def _pexels_key_saved() -> bool:
    try:
        from src.thumbnails import pexels_key_configured

        return pexels_key_configured()
    except Exception:
        return False


def _thumbnails_allowed(channel_id: str) -> bool:
    try:
        from src.pending_uploads import thumbnail_upload_allowed

        return thumbnail_upload_allowed(channel_id)
    except Exception:
        return True


def current_channel():
    from flask import session

    cid = request.args.get("channel") or request.form.get("channel")
    channels = load_channels()
    if cid:
        for c in channels:
            if c.id == cid:
                # Remembered, so a refresh (or the Hub reopening "/") stays on it.
                if session.get("channel") != c.id:
                    session["channel"] = c.id
                return c
    remembered = session.get("channel")
    for c in channels:
        if c.id == remembered:
            return c
    if not channels:
        # Fresh install: nothing to show yet, so start on the New channel page.
        abort(redirect(url_for("channel_new")))
    return channels[0]


def _run_job(job_id, fn):
    JOBS[job_id]["status"] = "running"
    try:
        detail = fn() or "Completed"
        JOBS[job_id]["detail"] = detail
        # Batch helpers return per-topic status strings rather than raising.
        # Do not paint an all-failed batch green and make it look created.
        if "FAILED" in detail and "OK " not in detail:
            raise RuntimeError(detail)
        JOBS[job_id]["status"] = "done"
        notify(f"DONE: {JOBS[job_id]['label']}\n{JOBS[job_id]['detail']}")
    except Exception as e:
        JOBS[job_id]["status"] = "error"
        detail = str(e).strip() or f"{type(e).__name__}: no additional details were returned"
        lower = detail.lower()
        if "accessnotconfigured" in lower or ("youtube analytics api" in lower and "disabled" in lower):
            detail = ("YouTube Analytics API is not enabled yet. Click Enable YouTube Analytics API, "
                      "wait a few minutes, then Refresh Analytics.")
        elif "quotaexceeded" in lower or ("exceeded your" in lower and "quota" in lower):
            detail = "YouTube API daily quota is finished. Creation continues; upload retries after the quota resets."
        JOBS[job_id]["detail"] = detail
        notify(f"ERROR: {JOBS[job_id]['label']}\n{e}")


def start_job(label, fn):
    jid = f"job_{len(JOBS) + 1}"
    JOBS[jid] = {
        "label": label, "status": "queued", "detail": "",
        "created_at": datetime.now().astimezone().strftime("%A, %d %b %Y, %I:%M %p"),
    }
    threading.Thread(target=_run_job, args=(jid, fn), daemon=True).start()
    return jid


def _long_job_summary(results: list[tuple[str, str]]) -> str:
    summary = "; ".join(f"{key}:{status}" for key, status in results)
    if not results or not any(status.startswith("OK") for _key, status in results):

        raise RuntimeError(
            "No long video was created, so nothing new will appear in Videos. "
            "The script service was busy; please retry. Details: " + (summary or "no result")
        )
    return summary


def _schedule_history_cleanup() -> None:
    """Clean uploaded dashboard history now, then repeat every six hours."""
    try:
        removed = cleanup_uploaded_videos(days=7)
        if removed:
            print(f"[cleanup] removed {removed} uploaded dashboard record(s) older than 7 days")
    except Exception as exc:
        print(f"[cleanup] skipped: {exc}")
    timer = threading.Timer(6 * 60 * 60, _schedule_history_cleanup)
    timer.daemon = True
    timer.start()


def _schedule_auto_upload_queue() -> None:
    """Check every minute and upload at most one globally due video."""
    try:
        active = any(
            job.get("label") == "Auto YouTube upload queue"
            and job.get("status") in {"queued", "running"}
            for job in JOBS.values()
        )
        if dashboard_automation_on() and not active and upload_queue.due_video_id() is not None:
            start_job("Auto YouTube upload queue", upload_queue.process_next_upload)
    except Exception as exc:
        print(f"[upload-queue] check skipped: {exc}")
    timer = threading.Timer(60, _schedule_auto_upload_queue)
    timer.daemon = True
    timer.start()

def _safe_media(raw_path: str) -> Path:
    p = Path(raw_path).resolve()
    if settings.root.resolve() not in p.parents or not p.exists():
        abort(404)
    return p


# ---------- routes ----------

_NEW_API_KEYS: dict[str, dict] = {}


def _bot_api_view() -> dict:
    from src import bot_api

    base = request.host_url.rstrip("/")
    return {"key_list": bot_api.list_keys(), "bot_list": bot_api.list_bots(), "base_url": base + "/api/v1",
            # Shown once: popped, so a refresh or the back button cannot show it again.
            "new_key": _NEW_API_KEYS.pop(request.args.get("newkey", ""), None)}


@app.route("/")
def home():
    # Google returns here with ?code=…&state=… after a channel is picked.
    if request.args.get("state") and (request.args.get("code") or request.args.get("error")):
        return _finish_oauth()
    channels = load_channels()
    ch = current_channel()
    topics = load_topics_for(ch)
    selected_type = request.args.get("type", "all")
    if selected_type not in {"all", "short", "long"}:
        selected_type = "all"
    selected_view = request.args.get("view", "all")
    if selected_view not in {"all", "unuploaded"}:
        selected_view = "all"
    account_ids = [a.id for a in youtube_accounts.list_accounts(ch.id)]
    selected_account = request.args.get("account", "all")
    if selected_account not in account_ids:
        selected_account = "all"
    vids = channel_rows(
        ch.id, None if selected_type == "all" else selected_type, selected_view,
        None if selected_account == "all" else selected_account,
    )
    uploaded = sum(1 for v in vids if v["status"] in ("uploaded", "scheduled"))

    analytics = youtube_analytics.snapshot(ch)

    assets = None
    if ch.builtin:  # asset coverage only applies to the kids topic bank
        try:
            a = asset_stats()
            assets = {"total": a.total, "existing": a.existing, "missing": a.missing}
        except Exception:
            assets = None

    from src.thumbnail_check import check_thumbnail, thumbnail_required
    thumb_checks = {v['id']: check_thumbnail(v['thumbnail_path']) for v in vids}
    _socials = social_uploads_for_channel(ch.id)
    _social_cfg = social_accounts.public_status(ch.id)
    _pause = active_upload_backoff(ch.id)
    from src.platform_times import platform_timeline
    timelines = {v['id']: platform_timeline(v, _socials.get(v['id'], {}), _social_cfg, _pause) for v in vids}
    return render_template_string(
        PAGE, channels=channels, ch=ch,
        thumb_checks=thumb_checks, thumb_required=thumbnail_required(),
        timelines=timelines, thumb_audit=_thumb_audit_summary(ch.id), comp=_competitor_view(ch.id),
        idents=_identities(channels), kit=_brand_kit(ch),
        topics=[(k, v.get("title", k)) for k, v in topics.items()],
        videos=vids, jobs=JOBS, assets=assets, storage=storage_info(),
        connected=ch.token_path.exists(), upload_pause=active_upload_backoff(ch.id),
        selected_type=selected_type, selected_view=selected_view,
        selected_account=selected_account, analytics=analytics, approval_mode=approval_mode_enabled(ch.id),
        upload_queue=upload_queue.queue_snapshot(ch.id),
        accounts=[
            {
                "id": a.id, "name": a.label, "connected": a.connected,
                "email": youtube_accounts.account_email(ch.id, a.id),
                "project": youtube_accounts.project_id(ch.id, a.id),
                "project_email": youtube_accounts.project_email(youtube_accounts.project_id(ch.id, a.id)),
                "used_today": uploads_today_count(ch.id, a.id),
                "limit": upload_limit_for_channel(ch.id, a.id),
            }
            for a in youtube_accounts.list_accounts(ch.id)
        ],
        channel_uploads_today=uploads_today_count(ch.id), channel_upload_limit=upload_limit_for_channel(ch.id),
        api=api_center(ch), calendar=upcoming_schedule(ch.id),
        setup=channel_factory.setup_status(ch), factory=ch.created_by == "factory",
        timezones=slots.TIMEZONES, timezone_now=slots.display_timezone(),
        slot_now=slots.channel_slot(ch), slot_options=[
            (i, slots.label(i), len(members))
            for i, members in sorted(slots.load().items(), key=lambda item: slots.local_order(item[0]))
        ],
        quick_links=setup_guide.quick_links(channel_factory.setup_status(ch).get("project_id", "")),
        quick_steps=setup_guide.QUICK_STEPS,
        branding=setup_guide.BRANDING, languages=LANGUAGES, automation_on=dashboard_automation_on(),
        social=social_accounts.public_status(ch.id), social_uploads=social_uploads_for_channel(ch.id),
        github=github_identity.identity(),
        bot_api=_bot_api_view(),
        qa=_qa_view(),
        guardian=_guardian_view(),
        queue=_queue_view(ch),
        upcoming_all=_upcoming_all(),
        growth=_growth_view(),
        seo_log=_seo_activity(ch),
        phone=_phone_view(),
        studio=_studio_view(ch),
        stats={"topics": len(topics), "videos": len(vids), "uploaded": uploaded,
               "today": videos_generated_today_count(ch.id)},
    )


# ------------------------------------------------------------------ Bot API
# Other bots manage this one through /api/v1 (src/bot_api.py); the tab
# "Bot API" creates keys for them and connects to other bots' APIs.

# ------------------------------------------------------------------ Video QA
_QA_GITHUB_DB = settings.root / "runs" / "qa_github_state.sqlite3"


def _github_repo() -> str:
    import subprocess as _sp

    url = _sp.run(["git", "remote", "get-url", "origin"], cwd=settings.root,
                  capture_output=True, text=True).stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+/[^/.]+)", url)
    return match.group(1) if match else ""


def _qa_view() -> dict:
    from src import video_qa

    github = []
    fetched = ""
    if _QA_GITHUB_DB.exists():
        github = video_qa.recent(40, db_path=_QA_GITHUB_DB)
        fetched = datetime.fromtimestamp(_QA_GITHUB_DB.stat().st_mtime).strftime("%d %b %H:%M")
    return {"local": video_qa.recent(40), "github": github, "github_fetched": fetched, "repo": _github_repo()}


def _github_state_db():
    """The GitHub runs' database (downloaded copy), fetched again in the background
    when it is older than an hour, so the SEO log and the line show GitHub's work."""
    import threading
    import time

    stale = (not _QA_GITHUB_DB.exists()) or (time.time() - _QA_GITHUB_DB.stat().st_mtime > 3600)
    if stale and not getattr(_github_state_db, "busy", False):
        _github_state_db.busy = True

        def fetch():
            import urllib.request as _ur

            try:
                url = f"https://raw.githubusercontent.com/{_github_repo()}/bot-state/bot.sqlite3"
                with _ur.urlopen(_ur.Request(url, headers={"User-Agent": "story-bot"}), timeout=120) as r:
                    data = r.read()
                _QA_GITHUB_DB.parent.mkdir(parents=True, exist_ok=True)
                tmp = _QA_GITHUB_DB.with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(_QA_GITHUB_DB)
            except Exception as exc:
                print(f"[dashboard] GitHub state not refreshed: {exc}")
            finally:
                _github_state_db.busy = False

        threading.Thread(target=fetch, daemon=True).start()
    return _QA_GITHUB_DB if _QA_GITHUB_DB.exists() else None


def _queue_view(ch) -> dict:
    from src import topic_queue

    db = _github_state_db()
    try:
        rows = topic_queue.view(ch.id, db_path=db)
    except Exception:
        rows = []
    return {"rows": rows, "waiting": sum(1 for r in rows if r["state"] == "waiting"),
            "from_github": bool(db)}


def _upcoming_all() -> list[dict]:
    """Every channel's waiting topics (and its last three made) for the Upcoming Topics tab."""
    from src import topic_queue

    db = _github_state_db()
    out = []
    for c in load_channels():
        try:
            rows = topic_queue.view(c.id, db_path=db)
        except Exception:
            rows = []
        made = sorted((r for r in rows if r["state"] == "used"), key=lambda r: r.get("used_at", ""), reverse=True)
        out.append({"id": c.id, "name": c.name, "waiting": [r for r in rows if r["state"] == "waiting"],
                    "made": made[:3]})
    return out


def _growth_rows(db, sql: str, args=()) -> list[dict]:
    try:
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, args)]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def _growth_view() -> dict:
    """The Growth tab: what the GitHub runs' growth jobs did (database tables)."""
    import json as _json

    from src import monetization

    db = _github_state_db() or settings.db_path
    names = {c.id: c.name for c in load_channels()}
    money = []
    for r in _growth_rows(db, "SELECT * FROM monetization"):
        try:
            data = _json.loads(r["data"])
        except ValueError:
            continue
        money.append({**data, "channel": r["channel"], "name": names.get(r["channel"], r["channel"]),
                      "checked_at": r["checked_at"], "progress": monetization._progress(data)})
    community = []
    for r in _growth_rows(db, "SELECT * FROM community_drafts ORDER BY day DESC, channel LIMIT 8"):
        try:
            r["data"] = _json.loads(r["data"])
        except ValueError:
            continue
        r["name"] = names.get(r["channel"], r["channel"])
        community.append(r)
    lessons = []
    for r in _growth_rows(db, "SELECT channel, kind, created_at, rules_json FROM retention_lessons "
                              "WHERE id IN (SELECT MAX(id) FROM retention_lessons GROUP BY channel, kind)"):
        try:
            rules = [x.get("rule", "") for x in _json.loads(r["rules_json"] or "[]")]
        except ValueError:
            rules = []
        lessons.append({"name": names.get(r["channel"], r["channel"]), "kind": r["kind"],
                        "created_at": r["created_at"], "rules": rules})
    view = {
        "money": money, "community": community, "lessons": lessons,
        "winners": [r | {"name": names.get(r["channel"], r["channel"])} for r in _growth_rows(
            db, "SELECT * FROM winners ORDER BY found_at DESC LIMIT 12")],
        "series": [r | {"name": names.get(r["channel"], r["channel"])} for r in _growth_rows(
            db, "SELECT s.channel, s.name AS series, s.playlist_id, COUNT(i.video_id) AS videos FROM series s "
                "LEFT JOIN series_items i ON i.channel = s.channel AND i.series = s.name "
                "GROUP BY s.channel, s.name ORDER BY s.channel, videos DESC")],
        "breaking": [r | {"name": names.get(r["channel"], r["channel"])} for r in _growth_rows(
            db, "SELECT channel, title, from_title, added_at FROM topic_queue_auto WHERE source = 'breaking' "
                "ORDER BY added_at DESC LIMIT 8")],
    }
    policy = []
    for r in _growth_rows(db, "SELECT channel, created_at, score, result FROM policy_audits WHERE id IN "
                              "(SELECT MAX(id) FROM policy_audits GROUP BY channel) ORDER BY score"):
        try:
            res = _json.loads(r["result"] or "{}")
        except ValueError:
            res = {}
        policy.append({"name": names.get(r["channel"], r["channel"]), "score": r["score"],
                       "at": r["created_at"], "fixes": [str(f) for f in (res.get("fixes") or [])][:4]})
    view["policy"] = policy
    checks = []
    for r in _growth_rows(db, "SELECT created_at, channel_id, title, fact_verdict, fact_changes_json, "
                              "repetition_changes_json FROM script_checks ORDER BY id DESC LIMIT 8"):
        try:
            fixes = len(_json.loads(r["fact_changes_json"] or "[]")) + len(_json.loads(r["repetition_changes_json"] or "[]"))
        except ValueError:
            fixes = 0
        checks.append({"name": names.get(r["channel_id"], r["channel_id"]), "title": r["title"],
                       "verdict": r["fact_verdict"], "fixes": fixes, "at": r["created_at"]})
    view["script_checks"] = checks
    try:
        from src import learning

        view["learning"] = learning.summary(db_path=db)
    except Exception:
        view["learning"] = []
    view["weekly"] = [r | {"name": names.get(r["channel"], r["channel"])} for r in _growth_rows(
        db, "SELECT week, channel, text FROM weekly_reports WHERE week = (SELECT MAX(week) FROM weekly_reports)")]
    phase = {"waiting": "⏳ waiting for release", "running": "🔄 testing", "finishing": "🔄 deciding",
             "done": "✅ done", "aborted": "⛔ stopped"}
    view["ab"] = [{"channel": names.get(r["channel"], r["channel"]), "title": r["title"] or r["video_id"],
                   "state": phase.get(r["phase"], r["phase"]) + (f" ({r['result']})" if r["result"] else ""),
                   "winner": r["winner"]}
                  for r in _growth_rows(db, "SELECT t.video_id, t.channel, t.phase, t.winner, t.result, "
                                            "(SELECT v.title FROM videos v WHERE v.video_url LIKE '%' || t.video_id "
                                            "|| '%' LIMIT 1) AS title FROM ab_tests t "
                                            "ORDER BY COALESCE(t.started_at, t.created_at) DESC LIMIT 10")]
    try:
        from src import comment_replies

        view["comments"] = comment_replies.summary(db_path=db)
    except Exception:
        view["comments"] = []
    return view


_SEO_KIND = {"seo": ("✏️", "Changed title/tags/description"), "thumbnail": ("🖼", "Set a new thumbnail"),
             "cleanup": ("🧹", "Removed filler from description"), "topic": ("💡", "Added a new topic"),
             "audit": ("📋", "Channel audit"), "measure": ("📈", "Measured the result"),
             "thumb_fix": ("🛠", "Fixed a wrong thumbnail"), "thumb_check": ("🔍", "Checked thumbnails")}


def _seo_activity(ch) -> dict:
    """What the SEO Expert did on this channel, day by day, and how each change did.
    GitHub's runs do the daily work, so their database is read first."""
    import sqlite3 as _sq

    db = _github_state_db() or settings.db_path
    out = {"days": [], "results": [], "source": "GitHub" if db != settings.db_path else "this PC",
           "fetched": datetime.fromtimestamp(Path(db).stat().st_mtime).strftime("%d %b %H:%M") if Path(db).exists() else ""}
    try:
        conn = _sq.connect(db)
        conn.row_factory = _sq.Row
    except _sq.Error:
        return out
    try:
        try:
            logs = [dict(r) for r in conn.execute(
                "SELECT * FROM autopilot_log WHERE channel = ? ORDER BY id DESC LIMIT 120", (ch.id,))]
        except _sq.Error:
            logs = []
        try:
            changes = {r["video_id"] + r["applied_at"][:10]: dict(r) for r in conn.execute(
                "SELECT * FROM seo_changes WHERE channel = ? ORDER BY id DESC LIMIT 200", (ch.id,))}
            results = [dict(r) for r in conn.execute(
                "SELECT * FROM seo_changes WHERE channel = ? ORDER BY id DESC LIMIT 60", (ch.id,))]
        except _sq.Error:
            changes, results = {}, []
    finally:
        conn.close()
    days: dict[str, list] = {}
    for row in logs:
        icon, label = _SEO_KIND.get(row["kind"], ("•", row["kind"]))
        change = changes.get((row.get("video_id") or "") + (row.get("at") or "")[:10])
        days.setdefault(row["day"], []).append({**row, "icon": icon, "label": label, "change": change})
    out["days"] = [{"day": d, "items": items} for d, items in sorted(days.items(), reverse=True)[:10]]
    done = [r for r in results if r.get("result")]
    out["results"] = results
    out["better"] = sum(1 for r in done if r["result"] == "better")
    out["worse"] = sum(1 for r in done if r["result"] == "worse")
    out["same"] = sum(1 for r in done if r["result"] == "same")
    out["waiting"] = sum(1 for r in results if not r.get("result"))
    return out


@app.post("/queue/add")
def queue_add():
    from src import topic_queue

    ch = current_channel()
    anchor = request.form.get("anchor", "rivals")
    try:
        msg = topic_queue.add(ch.id, request.form.get("title") or request.form.get("topic") or "",
                              hook=request.form.get("hook", ""), kind=request.form.get("kind", "any"),
                              source=request.form.get("source", "owner"),
                              from_title=request.form.get("from_title", ""),
                              ratio=float(request.form.get("ratio") or 0))
        flash(msg, "ok")
    except Exception as exc:
        flash(f"Could not add to the line: {exc}", "error")
    return redirect(url_for("home", channel=ch.id, _anchor=anchor))


@app.post("/queue/remove")
def queue_remove():
    from src import topic_queue

    ch = current_channel()
    try:
        flash(topic_queue.remove(request.form.get("id", "")), "ok")
    except Exception as exc:
        flash(f"Could not remove: {exc}", "error")
    return redirect(url_for("home", channel=ch.id, _anchor="upcoming"))


@app.post("/queue/up")
def queue_up():
    from src import topic_queue

    ch = current_channel()
    try:
        flash(topic_queue.move_up(request.form.get("id", "")), "ok")
    except Exception as exc:
        flash(f"Could not move: {exc}", "error")
    return redirect(url_for("home", channel=ch.id, _anchor="upcoming"))


def _make_reference_video(ch, item: dict, kind: str) -> str:
    """Make one Link Studio video on this PC now and upload it."""
    from src import reference_video

    brief = reference_video.brief(item)
    if kind == "long":
        results = run_long_batch(ch, count=1, upload=True, scenes=20, queue=False,
                                 prompts=[f"Create a complete original {ch.genre} long video." + brief])
        return _long_job_summary(results)
    from src.genre_topics import generate_from_prompt

    key = generate_from_prompt(ch, f"An original {ch.genre} Short." + brief)
    lesson = load_lesson_for(ch, key)
    assets = run_pipeline(lesson, upload=True, channel=ch, content_type="short")
    return f"Made {lesson.title} ({assets.job_id})"


@app.post("/studio/from-link")
def studio_from_link():
    """Link Studio: a link to a video or a whole channel -> analysis -> our own better videos."""
    from src import ai_studio, reference_video

    ch = current_channel()
    url = (request.form.get("url") or "").strip()
    kind = request.form.get("kind", "")
    now = request.form.get("mode") == "now"
    new_channel = request.form.get("mode") == "newchannel"
    try:
        count = max(1, min(10, int(request.form.get("count") or 5)))
    except ValueError:
        count = 5
    if url.startswith("@"):
        url = "https://www.youtube.com/" + url
    if not url.startswith(("http://", "https://")):
        flash("Paste a full link (https://...) or a channel @handle.", "error")
        return _back(ch, "linkstudio")
    whole_channel = reference_video.is_channel_link(url)
    if new_channel and not whole_channel:
        flash("A new channel is made from a CHANNEL link (youtube.com/@name), not from one video.", "error")
        return _back(ch, "linkstudio")

    def job():
        if whole_channel:
            result = reference_video.analyse_channel(ch, url, count)
            ai_studio._save(ch.id, "channel_analysis", result, target=url, title=result.get("their_title", ""))
            if new_channel:
                new_id = reference_video.new_channel_from_analysis(result)
                return (f"New channel '{get_channel(new_id).name}' ({new_id}) made like {result.get('their_title')}: "
                        f"'{result.get('engine')}' animation, {len(result['our_videos'])} first topics. "
                        "Connect its YouTube on the dashboard, then Send to GitHub.")
            head = (f"{result.get('their_title')}: style -> our '{result.get('engine')}' engine; "
                    f"{len(result['our_videos'])} videos planned")
            if now:
                first, rest = result["our_videos"][0], dict(result, our_videos=result["our_videos"][1:])
                item = reference_video.plan_item(result, first)
                made = _make_reference_video(ch, item, item["kind"])
                queued = reference_video.queue_channel_plans(ch, rest) if rest["our_videos"] else ""
                return f"{head} | {made} | {queued}"
            return f"{head} | {reference_video.queue_channel_plans(ch, result)}"
        if not now:
            result, msg = reference_video.queue_from_link(ch, url, kind)
            return reference_video.short_summary(result) + " | " + msg
        result = reference_video.analyse(ch, url)
        ai_studio._save(ch.id, "reference_analysis", result, target=url, title=result["our_video"]["title"])
        item = {"title": result["our_video"]["title"], "hook": result["our_video"].get("hook", ""),
                "ref": reference_video._for_queue(result)}
        make = kind if kind in ("short", "long") else result.get("format", "short")
        return reference_video.short_summary(result) + " | " + _make_reference_video(ch, item, make)

    start_job(f"[{ch.id}] Link Studio: {url[:50]}", job)
    flash(("Analysing the whole channel (its best videos, look, hooks, weak points). " if whole_channel
           else "Analysing the video (hook, structure, weak points). ")
          + ("The first video is made on this PC right after; the rest go in the line." if now and whole_channel
             else "Our video is made on this PC right after." if now
             else "Our videos then go first in this channel's line; the daily runs make them.")
          + " Progress is under Jobs; the analysis shows here when done.", "ok")
    return _back(ch, "linkstudio")


@app.post("/studio/link-newchannel")
def studio_link_newchannel():
    """A new channel of ours like an analysed channel (Link Studio)."""
    from src import ai_studio, reference_video

    ch = current_channel()
    try:
        conn = ai_studio._conn()
        try:
            row = conn.execute("SELECT result FROM ai_studio WHERE id = ? AND channel = ? AND kind = 'channel_analysis'",
                               (int(request.form.get("id", 0)), ch.id)).fetchone()
        finally:
            conn.close()
        result = json.loads(row[0])
    except Exception:
        flash("That analysis is not there any more.", "error")
        return _back(ch, "linkstudio")

    def job():
        new_id = reference_video.new_channel_from_analysis(result)
        return (f"New channel '{get_channel(new_id).name}' ({new_id}) made. Connect its YouTube on the dashboard, "
                "then Send to GitHub.")

    start_job(f"[{ch.id}] New channel like {result.get('their_title', '')[:40]}", job)
    flash("Making a new channel in that niche and animation style (our own name, logo text and topics). "
          "It shows in the channel list when the job is done.", "ok")
    return _back(ch, "linkstudio")


@app.post("/studio/link-plan")
def studio_link_plan():
    """Make one planned video from a saved channel analysis now."""
    from src import ai_studio, reference_video

    ch = current_channel()
    try:
        row_id, index = int(request.form.get("id", 0)), int(request.form.get("i", 0))
        conn = ai_studio._conn()
        try:
            row = conn.execute("SELECT result FROM ai_studio WHERE id = ? AND channel = ?", (row_id, ch.id)).fetchone()
        finally:
            conn.close()
        result = json.loads(row[0])
        plan = result["our_videos"][index]
    except Exception:
        flash("That plan is not there any more.", "error")
        return _back(ch, "linkstudio")
    item = reference_video.plan_item(result, plan)
    start_job(f"[{ch.id}] Link Studio: {plan['title'][:50]}", lambda: _make_reference_video(ch, item, item["kind"]))
    flash(f"Making '{plan['title'][:60]}' on this PC now; it uploads when done.", "ok")
    return _back(ch, "linkstudio")


def link_studio_history(channel_id: str, limit: int = 6) -> list:
    try:
        from src.ai_studio import latest

        rows = latest(channel_id, "channel_analysis", limit) + latest(channel_id, "reference_analysis", limit)
        return sorted(rows, key=lambda r: r.get("id", 0), reverse=True)[:limit]
    except Exception:
        return []


def channels_with_visuals(engine: str) -> list:
    return [c for c in load_channels() if (c.visuals or "stock") == engine]


app.jinja_env.globals.update(link_studio_history=link_studio_history, channels_with_visuals=channels_with_visuals)


@app.post("/seo/profile-restore")
def seo_profile_restore():
    """Put back the channel page values the SEO Expert's last change replaced."""
    from src import ai_studio, channel_profile

    ch = current_channel()
    rows = [r for r in ai_studio.latest(ch.id, "channel_profile", 10)
            if (r.get("result") or {}).get("old") and not r["result"].get("restored")]
    if not rows:
        flash("There is no channel page change to undo.", "error")
        return _back(ch, "seo")
    try:
        fields = channel_profile.restore(ch, rows[0]["result"])
        flash(f"Channel page restored: {', '.join(fields)}.", "ok")
    except Exception as exc:
        flash(f"Could not restore the channel page: {exc}", "error")
    return _back(ch, "seo")


def _guardian_view() -> dict:
    """This PC's Guardian, and the GitHub runs' Guardian (from the loaded GitHub state)."""
    from src import guardian

    view = {"local_findings": [], "local_actions": [], "gh_findings": [], "gh_actions": []}
    try:
        view["local_findings"] = guardian.findings(40)
        view["local_actions"] = guardian.pending_actions(20)
    except Exception:
        pass
    if _QA_GITHUB_DB.exists():
        import sqlite3 as _sq

        conn = _sq.connect(_QA_GITHUB_DB)
        conn.row_factory = _sq.Row
        try:
            view["gh_findings"] = [dict(r) for r in conn.execute(
                """SELECT * FROM guardian_findings ORDER BY (status = 'open') DESC,
                   CASE severity WHEN 'critical' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, last_seen DESC LIMIT 40""")]
            view["gh_actions"] = [dict(r) for r in conn.execute(
                "SELECT * FROM guardian_actions ORDER BY (status = 'pending') DESC, id DESC LIMIT 20")]
        except _sq.OperationalError:
            pass
        finally:
            conn.close()
    return view


@app.post("/guardian/run")
def guardian_run_route():
    from src import guardian

    ch = current_channel()
    start_job("[all] Channel Guardian", lambda: " | ".join(guardian.run())[:900])
    flash("Guardian is looking at every channel; refresh this tab when the job is done.", "ok")
    return redirect(url_for("home", channel=ch.id, _anchor="guardian"))


@app.post("/guardian/decide")
def guardian_decide_route():
    from src import guardian

    ch = current_channel()
    action_id = request.form.get("id", "")
    decision = request.form.get("decision", "")
    if action_id.isdigit() and decision in ("approve", "reject"):
        flash(guardian.decide(int(action_id), decision, who="dashboard"), "ok")
    return redirect(url_for("home", channel=ch.id, _anchor="guardian"))


@app.post("/qa/refresh-github")
def qa_refresh_github():
    """Read the GitHub runs' QA reports from the public bot-state branch."""
    import urllib.request as _ur

    ch = current_channel()
    repo = _github_repo()
    try:
        url = f"https://raw.githubusercontent.com/{repo}/bot-state/bot.sqlite3"
        with _ur.urlopen(_ur.Request(url, headers={"User-Agent": "story-bot"}), timeout=60) as response:
            data = response.read()
        _QA_GITHUB_DB.parent.mkdir(parents=True, exist_ok=True)
        _QA_GITHUB_DB.write_bytes(data)
        flash("GitHub QA reports loaded.", "ok")
    except Exception as exc:
        flash(f"Could not read GitHub's reports: {exc}", "error")
    return redirect(url_for("home", channel=ch.id, _anchor="videoqa"))


@app.post("/qa/decide")
def qa_decide():
    from src import video_qa

    ch = current_channel()
    where = request.form.get("where", "local")
    qa_id = request.form.get("qa_id", "")
    decision = request.form.get("decision", "")
    note = (request.form.get("note") or "").strip()
    if decision not in ("approve", "reject") or not qa_id.isdigit():
        flash("Choose approve or reject.", "error")
        return redirect(url_for("home", channel=ch.id, _anchor="videoqa"))
    if where == "github":
        import subprocess as _sp

        result = _sp.run(["gh", "workflow", "run", "video-qa-review.yml", "-R", _github_repo(),
                          "-f", f"qa_id={qa_id}", "-f", f"decision={decision}", "-f", f"note={note}"],
                         capture_output=True, text=True)
        if result.returncode == 0:
            flash(f"Sent to GitHub: QA #{qa_id} {decision}. The next daily run uploads an approved video.", "ok")
        else:
            flash(f"GitHub did not take it: {(result.stderr or result.stdout).strip()[:300]}", "error")
    else:
        try:
            flash(video_qa.decide(int(qa_id), decision, who="dashboard", note=note), "ok")
        except ValueError as exc:
            flash(str(exc), "error")
    return redirect(url_for("home", channel=ch.id, _anchor="videoqa"))


# ------------------------------------------------------------------ AI Studio
# Three tabs: SEO Expert, Thumbnail Studio, Competitors (src/ai_studio.py).
_STUDIO_VIDEOS: dict[str, tuple[float, list]] = {}


def _studio_videos(ch, refresh: bool = False) -> list:
    import time as _time
    from src import ai_studio

    cached = _STUDIO_VIDEOS.get(ch.id)
    # Loaded by itself on the first view (and every 30 minutes): no Reload needed.
    if refresh or not cached or _time.time() - cached[0] > 1800:
        _STUDIO_VIDEOS[ch.id] = (_time.time(), ai_studio.our_videos(ch, 30))
    return (_STUDIO_VIDEOS.get(ch.id) or (0, []))[1]


def _studio_view(ch) -> dict:
    from src import ai_studio

    vid = request.args.get("vid", "")
    try:
        videos = _studio_videos(ch)
    except Exception as exc:
        videos, error = [], str(exc)[:200]
    else:
        error = ""
    selected = next((v for v in videos if v["id"] == vid), None)
    audit = ai_studio.latest(ch.id, "seo_audit")
    hooks = ai_studio.latest(ch.id, "competitor_hooks")
    seo_video = ai_studio.latest(ch.id, "seo_video", target=vid) if vid else []
    return {
        "videos": videos, "loaded": ch.id in _STUDIO_VIDEOS, "error": error, "vid": vid, "selected": selected,
        "audit": audit[0] if audit else None, "hooks": hooks[0] if hooks else None,
        "seo_video": seo_video[0] if seo_video else None,
        "variants": ai_studio.variants(ch.id, vid) if vid else [],
        "analytics_on": _analytics_on(ch), "changes": _seo_changes(ch.id),
        "rows": _video_rows(ch, videos), "health": _health_rows(ch.id),
        "cv_analysis": (ai_studio.latest(ch.id, "competitor_video", target=request.args.get("cv", "")) or [None])[0]
                       if request.args.get("cv") else None,
        "autopilot": _autopilot_view(ch),
        "editable": ai_studio.EDITABLE.get(str(getattr(ch, "thumbnail_style", "") or ""), []),
        "style": str(getattr(ch, "thumbnail_style", "") or ""),
    }


def _video_rows(ch, videos: list) -> list:
    """Our videos with what the SEO Expert thinks of each: weak / changed / measuring / fine."""
    import statistics as _st

    now = datetime.now(timezone.utc)
    changes = {}
    for c in _seo_changes(ch.id):
        changes.setdefault(c["video_id"], c)
    rows, paces = [], []
    for v in videos:
        try:
            age = max(1.0, (now - datetime.fromisoformat(v["published"].replace("Z", "+00:00"))).total_seconds() / 86400)
        except Exception:
            age = 1.0
        pace = v["views"] / age
        rows.append({**v, "pace": round(pace, 1), "age": int(age), "change": changes.get(v["id"])})
        if v["privacy"] == "public" and age >= 3:
            paces.append(pace)
    usual = _st.median(paces) if paces else 0
    for r in rows:
        c = r["change"]
        if c and c.get("result"):
            r["state"], r["state_label"] = c["result"], {"better": "⬆ Better after SEO", "worse": "⬇ Worse after SEO",
                                                         "same": "≈ Same after SEO"}.get(c["result"], c["result"])
        elif c:
            r["state"], r["state_label"] = "measuring", f"⏳ SEO changed {c['applied_at'][:10]}, result in 7 days"
        elif r["privacy"] != "public" or r["age"] < 3:
            r["state"], r["state_label"] = "new", "🆕 New, waiting"
        elif r["pace"] <= usual:
            r["state"], r["state_label"] = "weak", "🔻 Below usual"
        else:
            r["state"], r["state_label"] = "good", "✅ Doing fine"
    return rows


def _health_rows(channel_id: str) -> list:
    try:
        from src.ai_studio import thumbnail_health

        return thumbnail_health(channel_id)
    except Exception:
        return []


@app.post("/studio/seo-auto")
def studio_seo_auto():
    """Optimize one video and apply the best suggestion straight away."""
    from src import ai_studio

    ch = current_channel()
    vid = request.form.get("vid", "")

    def job():
        r = ai_studio.seo_for_video(ch, vid)
        if r.get("warnings") or not r.get("titles"):
            return f"not applied: the suggestion did not pass its checks {r.get('warnings')}"
        title = r["titles"][r.get("best", 0)]
        changed = ai_studio.apply_seo(ch, vid, title, r["description"], r["tags"])
        _STUDIO_VIDEOS.pop(ch.id, None)
        return f"applied {', '.join(changed)}: {title}"

    start_job(f"[{ch.id}] SEO + apply {vid}", job)
    flash("SEO Expert is writing and applying the new title, tags and description; refresh in a minute.", "ok")
    return _back(ch, "seo")


@app.post("/studio/thumbs-check")
def studio_thumbs_check():
    from src import ai_studio

    ch = current_channel()
    start_job(f"[{ch.id}] Thumbnail check", lambda: str(ai_studio.check_thumbnails(ch)))
    flash("Checking every video's thumbnail on YouTube; the list updates when the job is done.", "ok")
    return _back(ch, "thumbs")


@app.post("/studio/thumbs-fix")
def studio_thumbs_fix():
    from src import ai_studio

    ch = current_channel()
    vid = request.form.get("vid", "")
    if vid:
        start_job(f"[{ch.id}] Fix thumbnail {vid}", lambda: ai_studio.fix_thumbnail(ch, vid))
    else:
        start_job(f"[{ch.id}] Fix all thumbnails", lambda: " | ".join(ai_studio.fix_all_thumbnails(ch))[:900])
    flash("Fixing: the saved card goes back on, or the SEO Expert's title becomes a new card.", "ok")
    return _back(ch, "thumbs")


@app.post("/studio/competitor-analyse")
def studio_competitor_analyse():
    """Deep look at one competitor video (hook, title, thumbnail, SEO) and our better version."""
    from src import ai_studio

    ch = current_channel()
    video_id = request.form.get("video_id", "")
    try:
        r = ai_studio.analyse_competitor_video(ch, video_id)
        flash(f"Analysed: {r.get('verdict', '')[:160]}", "ok")
    except Exception as exc:
        flash(f"Could not analyse: {exc}", "error")
    return redirect(url_for("home", channel=ch.id, cv=video_id, _anchor="cv"))


@app.post("/studio/competitor-make")
def studio_competitor_make():
    """Make our own, better video on a topic that is working for a competitor."""
    from src import competitors

    ch = current_channel()
    video_id = request.form.get("video_id", "")
    kind = "long" if request.form.get("kind") == "long" else "short"
    conn = competitors._conn()
    try:
        row = conn.execute("SELECT * FROM competitor_videos WHERE channel = ? AND video_id = ?",
                           (ch.id, video_id)).fetchone()
        if row is None:
            flash("That competitor video is not in the list any more.", "error")
            return _back(ch, "rivals")
        conn.execute("UPDATE competitor_videos SET used_at = ? WHERE channel = ? AND video_id = ?",
                     (datetime.now(timezone.utc).isoformat(), ch.id, video_id))
        conn.commit()
        idea = dict(row)
    finally:
        conn.close()
    brief = competitors.inspiration_brief(idea)

    def job():
        if kind == "long":
            prompt = f"Create a complete original {ch.genre} long video." + brief
            results = run_long_batch(ch, count=1, upload=True, prompts=[prompt], scenes=20, queue=False)
            competitors.mark_written(ch.id, video_id, "(long video from the dashboard)")
            return _long_job_summary(results)
        from src.genre_topics import generate_from_prompt

        key = generate_from_prompt(ch, f"An original {ch.genre} Short." + brief)
        lesson = load_lesson_for(ch, key)
        competitors.mark_written(ch.id, video_id, lesson.title)
        assets = run_pipeline(lesson, upload=True, channel=ch, content_type="short")
        return f"Made {lesson.title} ({assets.job_id})"

    start_job(f"[{ch.id}] Better video on: {idea['title'][:40]}", job)
    flash(f"Making our own {kind} on the topic of '{idea['title'][:60]}' (their words are never copied).", "ok")
    return _back(ch, "rivals")


def _analytics_on(ch) -> bool:
    try:
        from src.seo_data import connected

        return connected(ch)
    except Exception:
        return False


def _seo_changes(channel_id: str) -> list:
    try:
        from src.seo_data import changes

        return changes(channel_id)
    except Exception:
        return []


def _autopilot_view(ch) -> dict:
    try:
        from src import autopilot

        return {"switch": autopilot.enabled(ch), "log": autopilot.recent_log(ch.id, 20),
                "seo_per_day": autopilot.SEO_PER_DAY, "thumbs_per_day": autopilot.THUMBS_PER_DAY}
    except Exception:
        return {"switch": {}, "log": []}


@app.post("/studio/autopilot-run")
def studio_autopilot_run():
    from src import autopilot

    ch = current_channel()
    start_job(f"[{ch.id}] Autopilot", lambda: " | ".join(autopilot.run_channel(ch))[:900])
    flash("Autopilot is working on this channel; see the log below when the job is done.", "ok")
    return _back(ch, "seo")


@app.post("/studio/seo-measure")
def studio_seo_measure():
    from src import ai_studio

    ch = current_channel()
    try:
        flash(f"{ai_studio.measure_changes(ch)} change(s) measured (each needs 7 days after it was applied).", "ok")
    except Exception as exc:
        flash(f"Could not measure: {exc}", "error")
    return _back(ch, "seo")


def _back(ch, anchor: str, vid: str = ""):
    return redirect(url_for("home", channel=ch.id, vid=vid or None, _anchor=anchor))


@app.post("/studio/load-videos")
def studio_load_videos():
    ch = current_channel()
    try:
        flash(f"{len(_studio_videos(ch, refresh=True))} videos loaded from YouTube.", "ok")
    except Exception as exc:
        flash(f"Could not read {ch.name}'s videos: {exc}", "error")
    return _back(ch, request.form.get("anchor", "seo"))


@app.post("/studio/seo-audit")
def studio_seo_audit():
    from src import ai_studio

    ch = current_channel()
    start_job(f"[{ch.id}] SEO audit", lambda: f"score {ai_studio.seo_audit(ch).get('score')}")
    flash("SEO expert is reviewing the channel; the report appears here when the job is done.", "ok")
    return _back(ch, "seo")


@app.post("/studio/seo-video")
def studio_seo_video():
    from src import ai_studio

    ch = current_channel()
    vid = request.form.get("vid", "")
    start_job(f"[{ch.id}] SEO for {vid}", lambda: "; ".join(ai_studio.seo_for_video(ch, vid)["titles"]))
    flash("Writing titles, description and tags; refresh this tab in a minute.", "ok")
    return _back(ch, "seo", vid)


@app.post("/studio/seo-apply")
def studio_seo_apply():
    from src import ai_studio

    ch = current_channel()
    vid = request.form.get("vid", "")
    parts = set(request.form.getlist("apply"))
    title = request.form.get("title") if "title" in parts else None
    description = request.form.get("description") if "description" in parts else None
    tags = [t.strip() for t in request.form.get("tags", "").split(",") if t.strip()] if "tags" in parts else None
    try:
        changed = ai_studio.apply_seo(ch, vid, title, description, tags)
        _STUDIO_VIDEOS.pop(ch.id, None)
        flash(f"Updated on YouTube: {', '.join(changed)}.", "ok")
    except Exception as exc:
        flash(f"Not updated: {exc}", "error")
    return _back(ch, "seo", vid)


@app.post("/studio/topic-add")
def studio_topic_add():
    from src.genre_topics import generate_from_prompt

    ch = current_channel()
    topic = (request.form.get("topic") or "").strip()[:300]
    hook = (request.form.get("hook") or "").strip()[:300]
    if topic:
        prompt = topic + (f". Open with this hook: {hook}" if hook else "")
        start_job(f"[{ch.id}] Topic from SEO: {topic[:40]}", lambda: f"script saved: {generate_from_prompt(ch, prompt)}")
        flash(f"Writing a script for '{topic[:60]}'; it joins this channel's topics.", "ok")
    return _back(ch, request.form.get("anchor", "seo"))


@app.post("/studio/thumb-design")
def studio_thumb_design():
    from src import ai_studio

    ch = current_channel()
    vid = request.form.get("vid", "")
    count = max(1, min(3, int(request.form.get("count", "2") or 2)))
    direction = (request.form.get("direction") or "").strip()[:200]
    start_job(f"[{ch.id}] Thumbnails for {vid}",
              lambda: f"{len(ai_studio.design_variants(ch, vid, count, direction))} card(s) designed")
    flash(f"Designing {count} card(s); they appear here when the job is done.", "ok")
    return _back(ch, "thumbs", vid)


@app.post("/studio/thumb-redraw")
def studio_thumb_redraw():
    from src import ai_studio

    ch = current_channel()
    vid = request.form.get("vid", "")
    try:
        ai_studio.redraw(ch, vid, request.form.get("file", ""), {k: request.form.get(k, "") for k in ai_studio.EDITABLE.get(str(ch.thumbnail_style), [])})
        flash("Card redrawn with your text.", "ok")
    except Exception as exc:
        flash(f"Could not redraw: {exc}", "error")
    return _back(ch, "thumbs", vid)


@app.post("/studio/thumb-set")
def studio_thumb_set():
    from src import ai_studio

    ch = current_channel()
    vid = request.form.get("vid", "")
    try:
        flash(ai_studio.set_on_youtube(ch, vid, request.form.get("file", "")), "ok")
    except Exception as exc:
        flash(f"Not set: {exc}", "error")
    return _back(ch, "thumbs", vid)


@app.get("/studio/thumb/<channel_id>/<vid>/<file>")
def studio_thumb_file(channel_id, vid, file):
    from src import ai_studio

    try:
        return send_file(ai_studio.studio_file(channel_id, vid, file))
    except ValueError:
        abort(404)


@app.post("/studio/competitor-hooks")
def studio_competitor_hooks():
    from src import ai_studio, competitors

    ch = current_channel()

    def job():
        notes = competitors.refresh(ch, force=False)
        result = ai_studio.competitor_hooks(ch)
        return f"{result.get('videos_seen')} competitor videos analysed; " + " ".join(notes)[:200]

    start_job(f"[{ch.id}] Competitor hooks", job)
    flash("Analysing the competitors' best videos; the report appears here when the job is done.", "ok")
    return _back(ch, "rivals")


# ------------------------------------------------------------------ phone notifications (Telegram)
def _set_env(values: dict[str, str]) -> None:
    """Write KEY=value lines into .env (replacing existing ones) and apply them now."""
    path = settings.root / ".env"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    done = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in values:
            lines[i] = f"{key}={values[key]}"
            done.add(key)
    lines += [f"{k}={v}" for k, v in values.items() if k not in done]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for key, value in values.items():
        os.environ[key] = value
        attr = key.lower()
        if hasattr(settings, attr):
            try:
                setattr(settings, attr, value)
            except Exception:
                object.__setattr__(settings, attr, value)


def _phone_view() -> dict:
    from src.notifier import is_configured

    return {"token": bool(settings.telegram_bot_token), "chat": bool(settings.telegram_chat_id),
            "ready": is_configured()}


@app.post("/phone/token")
def phone_token():
    from src.notifier import api

    ch = current_channel()
    token = (request.form.get("token") or "").strip()
    _set_env({"TELEGRAM_BOT_TOKEN": token})
    try:
        me = api("getMe", {}).get("result", {})
        flash(f"Bot found: @{me.get('username')}. Now open it in Telegram, press Start, then press Connect & test.", "ok")
    except Exception as exc:
        flash(f"That token did not work: {exc}", "error")
    return redirect(url_for("home", channel=ch.id, _anchor="system"))


@app.post("/phone/connect")
def phone_connect():
    from src.notifier import api, notify

    ch = current_channel()
    try:
        updates = api("getUpdates", {"timeout": 0}).get("result", [])
        chats = [u.get("message", {}).get("chat", {}) for u in updates if u.get("message")]
        chat = next((c for c in reversed(chats) if c.get("type") == "private"), None)
        if not chat:
            raise ValueError("no message from you yet: open your bot in Telegram and press Start (or send hi)")
        _set_env({"TELEGRAM_CHAT_ID": str(chat["id"])})
        ok = notify("✅ Story Bot is connected. Uploads, Video QA holds (with Approve / Reject) and "
                    "autopilot changes will come here. Send /status any time.")
        flash("Connected: a test message was sent to your phone." if ok else "Saved, but the test message failed.",
              "ok" if ok else "error")
    except Exception as exc:
        flash(f"Not connected: {exc}", "error")
    return redirect(url_for("home", channel=ch.id, _anchor="system"))


@app.post("/phone/to-github")
def phone_to_github():
    import subprocess as _sp
    import sys as _sys

    ch = current_channel()
    result = _sp.run([_sys.executable, "scripts/setup_github_actions.py"], cwd=settings.root,
                     capture_output=True, text=True, timeout=300)
    flash("GitHub runs will now send notifications and read your Approve / Reject presses." if result.returncode == 0
          else f"Could not update GitHub: {(result.stderr or result.stdout)[-300:]}", "ok" if result.returncode == 0 else "error")
    return redirect(url_for("home", channel=ch.id, _anchor="system"))


@app.post("/bot-api/key-create")
def bot_api_key_create():
    from src import bot_api

    ch = current_channel()
    scopes = request.form.getlist("scopes") or ["read"]
    picked = request.form.getlist("channels")
    try:
        key = bot_api.create_key(request.form.get("name", ""), scopes, picked)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("home", channel=ch.id, _anchor="botapi"))
    # The key is kept in memory for one page view only, never in the cookie.
    import secrets as _secrets

    token = _secrets.token_urlsafe(16)
    _NEW_API_KEYS[token] = {"name": request.form.get("name") or "unnamed", "key": key,
                            "where": "all channels" if bot_api.ALL_CHANNELS in picked else ", ".join(picked),
                            "scopes": ", ".join(scopes)}
    return redirect(url_for("home", channel=ch.id, newkey=token, _anchor="botapi"))


@app.post("/bot-api/key-channels")
def bot_api_key_channels():
    from src import bot_api

    ch = current_channel()
    try:
        if bot_api.set_key_channels(request.form.get("key_id", ""), request.form.getlist("channels")):
            flash("Key's channels saved; it works only on the ticked channels now.", "ok")
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("home", channel=ch.id, _anchor="botapi"))


@app.post("/bot-api/key-delete")
def bot_api_key_delete():
    from src import bot_api

    ch = current_channel()
    if bot_api.delete_key(request.form.get("key_id", "")):
        flash("API key deleted; any bot using it is cut off now.", "ok")
    return redirect(url_for("home", channel=ch.id, _anchor="botapi"))


@app.post("/bot-api/key-copy")
def bot_api_key_copy():
    """The full key for the Copy button, fetched only when it is pressed."""
    from src import bot_api

    # Only this dashboard's own page may ask (a page on another site cannot read it).
    if request.headers.get("X-Requested-With") != "storybot":
        abort(403)
    key = bot_api.key_text(request.form.get("key_id", ""))
    if not key:
        return jsonify(error="This key cannot be copied (made before copying existed, or revoked)."), 404
    return jsonify(key=key)


@app.post("/bot-api/key-revoke")
def bot_api_key_revoke():
    from src import bot_api

    ch = current_channel()
    if bot_api.revoke_key(request.form.get("key_id", "")):
        flash("API key revoked; any bot using it is cut off now.", "ok")
    return redirect(url_for("home", channel=ch.id, _anchor="botapi"))


@app.post("/bot-api/bot-add")
def bot_api_bot_add():
    from src import bot_api

    ch = current_channel()
    try:
        row = bot_api.add_bot(request.form.get("name", ""), request.form.get("base_url", ""),
                              request.form.get("api_key", ""))
        ok, result = bot_api.test_bot(row["name"])
        flash(("✅ " if ok else "⚠️ Saved, but the test failed: ") + result, "ok" if ok else "error")
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("home", channel=ch.id, _anchor="botapi"))


@app.post("/bot-api/bot-test")
def bot_api_bot_test():
    from src import bot_api

    ch = current_channel()
    ok, result = bot_api.test_bot(request.form.get("name", ""))
    flash(("✅ " if ok else "❌ ") + result, "ok" if ok else "error")
    return redirect(url_for("home", channel=ch.id, _anchor="botapi"))


@app.post("/bot-api/bot-remove")
def bot_api_bot_remove():
    from src import bot_api

    ch = current_channel()
    if bot_api.remove_bot(request.form.get("name", "")):
        flash("Bot removed.", "ok")
    return redirect(url_for("home", channel=ch.id, _anchor="botapi"))


@app.route("/approval-mode", methods=["POST"])
def approval_mode_route():
    ch = current_channel()
    enabled = request.form.get("enabled") == "on"
    set_approval_mode(ch.id, enabled)
    flash(f"Approval Mode {'enabled' if enabled else 'disabled'} for {ch.name}.", "ok")
    return redirect(url_for("home", channel=ch.id))


# The timed upload queue was removed: rendered videos upload straight away and
# YouTube holds each one private until its scheduled publish time. /queue-mode
# and /queue-one are gone with it.


@app.route("/regenerate-one", methods=["POST"])
def regenerate_one_route():
    ch = current_channel()
    video_id = int(request.form.get("id"))
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT topic, COALESCE(content_type, 'short') AS content_type FROM videos WHERE id = ? AND channel = ?",
            (video_id, ch.id),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        flash("Video record not found.", "error")
        return redirect(url_for("home", channel=ch.id))

    def job():
        topic = row["topic"]
        lesson = load_lesson_for(ch, topic)
        if row["content_type"] == "long" and not ch.builtin:
            from src.genre_topics import _looks_like_instruction_title, generate_from_prompt
            if _looks_like_instruction_title(lesson.title):
                topic = generate_from_prompt(ch, lesson.title, scenes=20, long_form=True)
                lesson = load_lesson_for(ch, topic)
        assets = run_pipeline(
            lesson, upload=False, channel=ch,
            content_type=row["content_type"],
        )
        return f"Regenerated as {assets.job_id}; review the new copy below"

    start_job(f"[{ch.id}] Regenerate video #{video_id}", job)
    flash("Regenerating a fresh copy for review...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/generate", methods=["POST"])
def generate():
    ch = current_channel()
    topic = request.form.get("topic")
    upload = request.form.get("upload") == "on"
    if not topic:
        flash("Pick a topic first.", "error")
        return redirect(url_for("home", channel=ch.id))

    def job():
        assets = run_pipeline(load_lesson_for(ch, topic), upload=upload, channel=ch)
        return f"Done: {assets.job_id}"

    start_job(f"[{ch.id}] Video: {topic}", job)
    flash(f"Rendering video for \"{topic}\"...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/custom", methods=["POST"])
def custom():
    ch = current_channel()
    prompt = (request.form.get("prompt") or "").strip()
    scenes = int(request.form.get("scenes", "6"))
    upload = request.form.get("upload") == "on"
    if not prompt:
        flash("Type your topic/prompt first.", "error")
        return redirect(url_for("home", channel=ch.id))

    def job():
        from src.genre_topics import generate_from_prompt
        key = generate_from_prompt(ch, prompt, scenes=scenes)
        assets = run_pipeline(load_lesson_for(ch, key), upload=upload, channel=ch)
        return f"Made video: {key} ({assets.job_id})"

    start_job(f"[{ch.id}] Custom prompt: {prompt[:30]}", job)
    flash(f"Writing a script + video for your prompt: \"{prompt[:40]}\"...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/batch", methods=["POST"])
def batch():
    ch = current_channel()
    count = int(request.form.get("count", "3"))
    upload = request.form.get("upload") == "on"

    def job():
        results = run_daily_batch(count=count, upload=upload, channel=ch)
        return "; ".join(f"{t}:{s}" for t, s in results)

    start_job(f"[{ch.id}] Batch of {count}", job)
    flash(f"Building {count} videos for {ch.name}...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/daily", methods=["POST"])
def daily():
    ch = current_channel()
    upload = request.form.get("upload") == "on"

    def job():
        results = run_daily_batch(count=3, upload=upload, channel=ch, queue=False)
        return "; ".join(f"{t}:{s}" for t, s in results)

    start_job(f"[{ch.id}] Daily (3 Shorts direct + scheduled)", job)
    flash("Building today's 3 Shorts; they will upload directly to YouTube scheduling.", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/long-auto", methods=["POST"])
def long_auto():
    ch = current_channel()
    upload = request.form.get("upload") == "on"

    def job():
        results = run_long_batch(ch, count=1, upload=upload, scenes=20, queue=False)
        return _long_job_summary(results)

    start_job(f"[{ch.id}] Auto 5-minute long video", job)
    flash(f"Auto-creating a ~5-minute long video for {ch.name}...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/long-custom", methods=["POST"])
def long_custom():
    ch = current_channel()
    prompt = (request.form.get("prompt") or "").strip()
    upload = request.form.get("upload") == "on"
    if not prompt:
        flash("Type a topic for the new long video.", "error")
        return redirect(url_for("home", channel=ch.id))

    def job():
        results = run_long_batch(
            ch, count=1, upload=upload, prompts=[prompt], scenes=20, queue=False,
        )
        return _long_job_summary(results)

    start_job(f"[{ch.id}] New long video: {prompt[:30]}", job)
    flash(f"Creating a new ~5-minute long video for {ch.name}...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/long-topic", methods=["POST"])
def long_topic():
    ch = current_channel()
    topic_key = (request.form.get("topic") or "").strip()
    upload = request.form.get("upload") == "on"
    topics = load_topics_for(ch)
    if topic_key not in topics:
        flash("Choose a valid topic for the long video.", "error")
        return redirect(url_for("home", channel=ch.id))
    title = topics[topic_key].get("title", topic_key)
    prompt = f"Create a complete original {ch.genre} long video inspired by: {title}."

    def job():
        results = run_long_batch(
            ch, count=1, upload=upload, prompts=[prompt], scenes=20, queue=False,
        )
        return _long_job_summary(results)

    start_job(f"[{ch.id}] Long topic: {title[:35]}", job)
    flash(f"Creating a ~5-minute long video from '{title}'...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/long-batch", methods=["POST"])
def long_batch():
    ch = current_channel()
    count = max(1, min(20, int(request.form.get("count", "2"))))
    upload = request.form.get("upload") == "on"

    def job():
        results = run_long_batch(ch, count=count, upload=upload, scenes=20, queue=False)
        return _long_job_summary(results)

    start_job(f"[{ch.id}] Long batch of {count}", job)
    flash(f"Creating {count} long videos for {ch.name}...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/gen-topics", methods=["POST"])
def gen_topics():
    ch = current_channel()
    count = int(request.form.get("count", "10"))
    scenes = int(request.form.get("scenes", "8"))

    from src.trending import generate_trending_topics, is_trending_channel

    trending = is_trending_channel(ch)

    def job():
        if trending:
            # This channel takes its topics from live world trends, not from an
            # invented list. Fall back to the generator only if every source is
            # unreachable, so the button never silently does nothing.
            keys = generate_trending_topics(ch, count=count, scenes=scenes)
            if keys:
                return f"Added {len(keys)} trending topics"
        keys = generate_genre_topics(ch, count=count, scenes=scenes)
        return f"Added {len(keys)} topics"

    start_job(f"[{ch.id}] Writing {count} topics", job)
    if trending:
        flash(f"Finding today's top {count} world trends and writing them...", "ok")
    else:
        flash(f"Writing {count} new {ch.genre} topics with free Gemini...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/offline-buffer", methods=["POST"])
def offline_buffer():
    ch = current_channel()
    active_label = f"[{ch.id}] Offline buffer:"
    if any(
        job.get("status") in {"queued", "running"}
        and str(job.get("label", "")).startswith(active_label)
        for job in JOBS.values()
    ):
        flash(f"An Offline Buffer job is already running for {ch.name}.", "error")
        return redirect(url_for("home", channel=ch.id))
    days = max(1, min(14, int(request.form.get("days", "3"))))
    guideline = (request.form.get("guideline") or "").strip()
    content_mode = request.form.get("content_mode", "both")
    if content_mode not in {"short", "long", "both"}:
        content_mode = "both"

    def job():
        results = run_offline_buffer(
            days=days, guideline=guideline, content_mode=content_mode, channel=ch,
        )
        return "; ".join(f"{channel_id}:{status}" for channel_id, status in results)

    start_job(f"[{ch.id}] Offline buffer: {days} day(s), {content_mode}", job)
    flash(
        f"Creating and scheduling a {days}-day {content_mode} buffer for {ch.name}. Keep this PC online until the job finishes.",
        "ok",
    )
    return redirect(url_for("home", channel=ch.id))


@app.route("/retry", methods=["POST"])
def retry():
    ch = current_channel()
    content_type = request.form.get("content_type")
    if content_type not in {"short", "long"}:
        content_type = None

    def job():
        return " | ".join(
            retry_pending_uploads(limit=20, channel_id=ch.id, content_type=content_type)
        ) or f"Nothing pending for {content_type or 'this channel'}"

    label = content_type.title() if content_type else "All"
    start_job(f"[{ch.id}] Retry {label} uploads", job)
    flash(f"Retrying pending {label.lower()} uploads...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/upload-now")
def upload_now_route():
    ch = current_channel()
    vid = int(request.form.get("id"))
    conn = sqlite3.connect(settings.db_path, timeout=30)
    row = conn.execute("SELECT id FROM videos WHERE id = ? AND channel = ? AND video_url IS NULL", (vid, ch.id)).fetchone()
    conn.close()
    if not row:
        flash("Video was not found or is already on YouTube.", "error")
        return redirect(url_for("home", channel=ch.id, type=request.form.get("type", "all")))

    def job():
        # Explicit action bypasses only the app safety cap; YouTube quota still applies.
        result = upload_one(vid, bypass_safety_cap=True)
        if ": failed " in result.lower() or "skipped" in result.lower():
            raise RuntimeError(result)
        return result

    start_job(f"[{ch.id}] Upload now video #{vid}", job)
    flash("Uploading this video to YouTube now. Its public release still follows the safe schedule.", "ok")
    return redirect(url_for("home", channel=ch.id, type=request.form.get("type", "all")))


@app.route("/upload-one", methods=["POST"])
def upload_one_route():
    ch = current_channel()
    vid = int(request.form.get("id"))
    # Only thumbnail repair reaches this route now; the video is already online.
    def job():
        return upload_one(vid)

    start_job(f"[{ch.id}] Upload video #{vid}", job)
    flash("Retrying the YouTube thumbnail...", "ok")
    return redirect(url_for("home", channel=ch.id))


def _thumb_audit_summary(channel_id: str) -> dict:
    try:
        from src.thumbnail_audit import summary

        return summary(channel_id)
    except Exception:
        return {"counts": {}, "last": None, "problems": []}


def _short_num(n) -> str:
    n = int(n or 0)
    for size, mark in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= size:
            return f"{n / size:.1f}".rstrip("0").rstrip(".") + mark
    return str(n)


def _identities(channels) -> dict:
    """Each channel's own YouTube picture and numbers (brand.youtube_identity, cached 12 h)."""
    from src import brand

    out = {}
    for c in channels:
        try:
            data = dict(brand.youtube_identity(c))
        except Exception:
            data = {}
        data.update(subs_text=_short_num(data.get("subs")), videos_text=_short_num(data.get("videos")),
                    views_text=_short_num(data.get("views")))
        out[c.id] = data
    return out


def _sample_row(path) -> dict:
    """A sample card plus its saved style check (<card>.style.json)."""
    import json as _json

    row = {"path": str(path), "name": path.stem, "score": None, "ok": True, "issues": [],
           "mtime": datetime.fromtimestamp(path.stat().st_mtime).isoformat()}
    try:
        check = _json.loads(path.with_suffix(".style.json").read_text(encoding="utf-8"))
        row.update(score=check.get("score"), ok=bool(check.get("ok", True)), issues=check.get("issues") or [])
    except Exception:
        pass
    return row


def _brand_kit(ch) -> dict:
    from src import brand

    rel = lambda path: str(path) if path else ""  # noqa: E731
    return {
        "style": str(getattr(ch, "thumbnail_style", "") or ""),
        "styles": brand.STYLE_NAMES,
        "guide": brand.style_text(ch.id),
        "palette": brand.palette(ch.id),
        "logo": rel(brand.logo(ch.id)),
        "logo_ref": rel(brand.logo_reference(ch.id)),
        "examples": [{"path": str(p), "name": p.name} for p in brand.examples(ch.id)],
        "samples": [_sample_row(p) for p in brand.samples(ch.id)],
        "fonts": (["Space Grotesk Bold — headline", "Anton — big year / number", "Sora ExtraBold — supporting line",
                   "IBM Plex Mono — scientific labels"] if getattr(ch, "thumbnail_style", "") == "future" else
                  ["Cinzel Black — headline and wordmark", "Crimson brush stroke — key word",
                   "Parchment scroll — mood label"] if getattr(ch, "thumbnail_style", "") == "mystery" else []),
    }


@app.post("/brand/style-select")
def brand_style_select_route():
    import json as _json

    ch = current_channel()
    from src import brand
    from src.channel_factory import CONFIG_FILE

    style = request.form.get("style", "")
    if style not in brand.STYLE_NAMES:
        abort(400)
    config = _json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    for row in config.get("channels", []):
        if row.get("id") == ch.id:
            row["thumbnail_style"] = style
    CONFIG_FILE.write_text(_json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    flash(f"Thumbnail style for {ch.name}: {brand.STYLE_NAMES[style]}. Press Send to GitHub so the daily run uses it.", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/brand/guide")
def brand_guide_route():
    ch = current_channel()
    from src import brand

    brand.save_style(ch.id, request.form.get("guide", ""))
    flash("Style guide saved. Every new thumbnail headline is written from it.", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/brand/upload")
def brand_upload_route():
    ch = current_channel()
    from src import brand

    kind = request.form.get("kind", "example")
    saved = 0
    try:
        for storage in request.files.getlist("files"):
            if storage and storage.filename:
                brand.save_upload(ch.id, storage, kind)
                saved += 1
        flash(f"Saved {saved} file(s) to {ch.name}'s brand kit." if saved else "Choose a file first.",
              "ok" if saved else "error")
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("home", channel=ch.id))


@app.post("/brand/example-delete")
def brand_example_delete_route():
    ch = current_channel()
    from src import brand

    brand.delete_example(ch.id, request.form.get("name", ""))
    flash("Example removed.", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/brand/samples")
def brand_samples_route():
    ch = current_channel()

    def job():
        from src import brand

        return "\n".join(brand.make_samples(ch))

    start_job(f"[{ch.id}] Make sample thumbnails", job)
    flash("Drawing a long and a Short sample with the current style (about a minute). See Jobs, then refresh.", "ok")
    return redirect(url_for("home", channel=ch.id))


def _competitor_view(channel_id: str) -> dict:
    try:
        from src.competitors import overview

        return overview(channel_id)
    except Exception:
        return {"channels": [], "videos": []}


@app.post("/competitors/save")
def competitors_save_route():
    """Save this channel's competitor list, then read them once."""
    ch = current_channel()
    from src import competitors

    urls = [line for line in request.form.get("urls", "").replace(",", "\n").splitlines() if line.strip()]
    saved = competitors.set_competitors(ch.id, urls)

    def job():
        from src.channels import get_channel

        return "\n".join(competitors.refresh(get_channel(ch.id), force=True)) or "No competitors saved"

    if saved:
        start_job(f"[{ch.id}] Read competitor channels", job)
    flash(f"Saved {len(saved)} competitor channel(s). Reading their recent videos now (see Jobs). "
          "Press Send to GitHub so the daily run follows them too.", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/competitors/refresh")
def competitors_refresh_route():
    ch = current_channel()

    def job():
        from src import competitors
        from src.channels import get_channel

        return "\n".join(competitors.refresh(get_channel(ch.id), force=True)) or "No competitors saved"

    start_job(f"[{ch.id}] Read competitor channels", job)
    flash("Reading the competitor channels' recent videos (see Jobs).", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/audit-thumbnails")
def audit_thumbnails_route():
    """Look at this channel's last week of videos on YouTube; set any missing thumbnail."""
    ch = current_channel()

    def job():
        from src.thumbnail_audit import audit

        return "\n".join(audit(days=7, fix=True, channel_id=ch.id)) or "Nothing to check"

    start_job(f"[{ch.id}] Check thumbnails on YouTube", job)
    flash("Checking every video of the last 7 days on YouTube; any missing thumbnail is set. See Jobs.", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/remake-thumbnail")
def remake_thumbnail_route():
    """Build a new thumbnail for one video, check it, and finish a held upload."""
    ch = current_channel()
    vid = int(request.form.get("id"))

    def job():
        from src.pending_uploads import _row_by_id, remake_thumbnail_file
        from src.thumbnail_check import check_thumbnail

        row = _row_by_id(vid)
        if row is None:
            raise RuntimeError(f"Video #{vid} not found")
        path = remake_thumbnail_file(row)
        result = check_thumbnail(path)
        if not result.ok:
            raise RuntimeError(f"New thumbnail still fails the check: {result.summary}")
        note = f"Thumbnail remade and verified ({result.summary})"
        if row["video_url"]:
            # Already on YouTube: put the new picture on it (and release it if it was held private).
            note += "; " + upload_one(vid, bypass_safety_cap=True)
        return note

    start_job(f"[{ch.id}] Remake thumbnail #{vid}", job)
    flash("Making a new thumbnail and checking it. The result shows in Jobs.", "ok")
    return redirect(url_for("home", channel=ch.id, type=request.form.get("type", "all")))


@app.post("/fix-thumbnails")
def fix_thumbnails_route():
    """Make a fresh AI thumbnail for this channel's already-published videos."""
    ch = current_channel()
    try:
        limit = max(1, min(50, int(request.form.get("limit") or 10)))
    except ValueError:
        limit = 10

    def job():
        from src.pending_uploads import refresh_thumbnails

        messages = refresh_thumbnails(limit=limit, channel_id=ch.id)
        return "\n".join(messages) or "No published videos to update."

    start_job(f"[{ch.id}] Fix thumbnails on YouTube ({limit})", job)
    flash(
        f"Building fresh thumbnails for up to {limit} published {ch.name} videos. "
        "The videos themselves are not re-uploaded.",
        "ok",
    )
    return redirect(url_for("home", channel=ch.id))


@app.post("/enable-thumbnails")
def enable_thumbnails_route():
    """Re-enable custom thumbnails after verifying the channel on YouTube."""
    ch = current_channel()
    from src.pending_uploads import enable_thumbnail_upload

    enable_thumbnail_upload(ch.id)
    flash(
        f"Custom thumbnails are switched back on for {ch.name}. If YouTube still "
        "refuses, verify that channel at youtube.com/verify first.",
        "ok",
    )
    return redirect(url_for("home", channel=ch.id))


@app.route("/delete-one", methods=["POST"])
def delete_one_route():
    ch = current_channel()
    vid = int(request.form.get("id"))
    delete_video(vid)
    flash(f"Deleted video #{vid}.", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/asset-missing", methods=["POST"])
def asset_missing():
    ch = current_channel()
    count = int(request.form.get("count", "10"))

    def job():
        created, msgs = generate_missing_assets(limit=count)
        return f"Created {created} images"

    start_job(f"[{ch.id}] Generate {count} missing images", job)
    flash(f"Generating up to {count} missing images...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/asset-upgrade", methods=["POST"])
def asset_upgrade():
    ch = current_channel()
    count = int(request.form.get("count", "30"))

    def job():
        upgraded, msgs = upgrade_low_quality_assets(limit=count)
        return f"Upgraded {upgraded} low-quality images"

    start_job(f"[{ch.id}] Upgrade {count} low-quality images", job)
    flash(f"Upgrading up to {count} low-quality images with fresh AI...", "ok")
    return redirect(url_for("home", channel=ch.id))



@app.route("/social-settings", methods=["POST"])
def social_settings_route():
    ch = current_channel()
    platform = (request.form.get("platform") or "").lower()
    if platform == "facebook":
        values = {
            "page_id": request.form.get("page_id", ""),
            "page_access_token": request.form.get("page_access_token", ""),
            "auto_upload": request.form.get("auto_upload") == "on",
            "language": request.form.get("fb_language", "same"),
            "daily_post": request.form.get("daily_post") == "on",
        }
        if request.form.get("fb_place"):
            social_accounts.set_facebook_place(request.form.get("fb_place"))
    elif platform == "tiktok":
        values = {
            "client_key": request.form.get("client_key", ""),
            "client_secret": request.form.get("client_secret", ""),
            "access_token": request.form.get("access_token", ""),
            "refresh_token": request.form.get("refresh_token", ""),
            "mode": request.form.get("mode", "draft"),
            "privacy": request.form.get("privacy", "SELF_ONLY"),
            "auto_upload": request.form.get("auto_upload") == "on",
            "zernio_api_key": request.form.get("zernio_api_key", ""),
            "zernio_username": request.form.get("zernio_username", ""),
        }
    else:
        flash("Unknown social platform.", "error")
        return redirect(url_for("home", channel=ch.id))
    social_accounts.save_account(ch.id, platform, values)
    label = "Facebook Page" if platform == "facebook" else "TikTok"
    saved = social_accounts.account(ch.id, platform)
    # Save & Connect: check the connection at once, so one button is enough.
    pasted = request.form.get("page_access_token", "").strip()
    if platform == "facebook" and pasted:
        # A Graph API Explorer token pasted here is a user token, not the Page's
        # own: find the Page and its token from it, as the one-box form does.
        try:
            if social_publish._user_pages(pasted):
                flash(social_publish.facebook_from_user_token(ch.id, pasted, request.form.get("page_id", "")), "ok")
                return redirect(url_for("home", channel=ch.id))
        except Exception:
            pass  # a real Page token, or a bad one: the checks below say which
    if platform == "facebook" and not (saved.get("page_id") and saved.get("page_access_token")):
        flash(f"Saved for {ch.name}. You still need both a Page ID and a Page Access Token, or paste a user token in 'Fast way' below.", "error")
        return redirect(url_for("home", channel=ch.id))
    if platform == "tiktok" and saved.get("mode") != "zernio" and not saved.get("access_token"):
        flash(f"Saved for {ch.name}. Now click 'Login with TikTok'.", "ok")
        return redirect(url_for("home", channel=ch.id))
    try:
        if platform == "facebook":
            name = social_publish.verify_facebook(ch.id)
        elif saved.get("mode") == "zernio":
            name = social_publish.verify_zernio(ch.id)
        else:
            name = social_publish.verify_tiktok(ch.id)
        social_accounts.mark_verified(ch.id, platform, name)
        welcome = ""
        if platform == "facebook":
            from src.page_posts import welcome_after_connect

            welcome = welcome_after_connect(ch.id)
        flash(f"✅ {label} connected: {name} ({ch.name}).{welcome} Now click Send to GitHub in Overview.", "ok")
    except Exception as exc:
        social_accounts.mark_verified(ch.id, platform, "")
        hint = ""
        if platform == "facebook" and ("does not exist" in str(exc) or "(#100)" in str(exc) or ": 100:" in str(exc)):
            hint = (" | This Page ID looks wrong: the 615... number in the page link is a profile ID, not a Page ID."
                    " Paste a Graph API Explorer user token in 'Fast way' below; the bot will find the right Page ID and token itself.")
        flash(f"Saved, but {label} is NOT connected yet: {str(exc)[:260]}{hint}", "error")
    return redirect(url_for("home", channel=ch.id))


@app.route("/social-verify", methods=["POST"])
def social_verify_route():
    ch = current_channel()
    platform = (request.form.get("platform") or "").lower()

    def job():
        if platform == "facebook":
            name = social_publish.verify_facebook(ch.id)
        elif platform == "tiktok" and social_accounts.account(ch.id, "tiktok").get("mode") == "zernio":
            name = social_publish.verify_zernio(ch.id)
        elif platform == "tiktok":
            name = social_publish.verify_tiktok(ch.id)
        else:
            raise RuntimeError("Unknown social platform.")
        return f"{platform.title()} connected to: {name}"

    start_job(f"[{ch.id}] Verify {platform.title()}", job)
    flash(f"Verifying {platform.title()} connection...", "ok")
    return redirect(url_for("home", channel=ch.id))


# TikTok sign-ins waiting for TikTok to send the person back: state -> (channel, verifier).
_TIKTOK_LOGINS: dict[str, tuple[str, str]] = {}
# Must match, character for character, the Redirect URI saved in the TikTok app
# (Login Kit -> Desktop).
TIKTOK_REDIRECT_URI = f"http://localhost:{PORT}/tiktok/callback/"
app.jinja_env.globals.update(tiktok_redirect_uri=TIKTOK_REDIRECT_URI, tiktok_site=setup_guide.SITE)


@app.route("/tiktok-login", methods=["POST"])
def tiktok_login_route():
    ch = current_channel()
    try:
        url, verifier, state = social_publish.tiktok_login_url(ch.id, TIKTOK_REDIRECT_URI)
    except Exception as exc:
        flash(f"TikTok: {exc}", "error")
        return redirect(url_for("home", channel=ch.id))
    _TIKTOK_LOGINS[state] = (ch.id, verifier)
    return redirect(url)


@app.route("/tiktok/callback/")
def tiktok_callback_route():
    pending = _TIKTOK_LOGINS.pop(request.args.get("state", ""), None)
    if pending is None:
        return _tiktok_done("", "TikTok login expired or did not start from this dashboard. Click Login with TikTok again.", False)
    channel_id, verifier = pending
    if request.args.get("error"):
        reason = request.args.get("error_description") or request.args.get("error")
        return _tiktok_done(channel_id, f"TikTok login cancelled: {reason}", False)
    try:
        name = social_publish.tiktok_finish_login(channel_id, request.args.get("code", ""), verifier, TIKTOK_REDIRECT_URI)
        social_accounts.mark_verified(channel_id, "tiktok", name)
        return _tiktok_done(channel_id, f"TikTok connected to: {name}", True)
    except Exception as exc:
        return _tiktok_done(channel_id, f"TikTok login failed: {exc}", False)


def _tiktok_done(channel_id: str, message: str, ok: bool):
    # TikTok returns to "localhost", but the dashboard (and its message cookie)
    # lives on 127.0.0.1, so hand the result over in the address instead.
    from urllib.parse import urlencode

    query = urlencode({"channel": channel_id, "msg": message, "ok": "1" if ok else ""})
    return redirect(f"http://127.0.0.1:{PORT}/tiktok/done?{query}")


@app.route("/tiktok/done")
def tiktok_done_route():
    flash(request.args.get("msg", "")[:500], "ok" if request.args.get("ok") else "error")
    channel_id = request.args.get("channel", "")
    return redirect(url_for("home", channel=channel_id) if channel_id else url_for("home"))


@app.route("/tiktok-recent")
def tiktok_recent_route():
    ch = current_channel()
    try:
        return jsonify({"ok": True, "posts": social_publish.recent_zernio_posts(ch.id)})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)[:300]})


@app.post("/facebook-user-token")
def facebook_user_token_route():
    ch = current_channel()
    try:
        if request.form.get("all_channels"):
            lines = social_publish.facebook_connect_all(request.form.get("user_token", ""))
            flash("Facebook: " + " | ".join(lines) + " — now click Send to GitHub.", "ok")
        else:
            flash(social_publish.facebook_from_user_token(
                ch.id, request.form.get("user_token", ""), request.form.get("page_id", ""),
            ) + " — now click Send to GitHub.", "ok")
    except Exception as exc:
        flash(f"Facebook: {exc}", "error")
    return redirect(url_for("home", channel=ch.id))


@app.get("/guide/app-icon.png")
def guide_app_icon():
    """A plain 1024x1024 icon for Meta's App settings, which require one."""
    import cv2
    import numpy as np

    size = 1024
    y, x = np.mgrid[0:size, 0:size].astype(np.float32) / size
    t = (x * 0.6 + y * 0.4)[..., None]
    img = ((1 - t) * np.array([140, 70, 20]) + t * np.array([230, 110, 120])).astype(np.uint8)
    cv2.circle(img, (size // 2, size // 2), 330, (255, 255, 255), 18, cv2.LINE_AA)
    cv2.fillPoly(img, [np.array([[440, 360], [440, 664], [690, 512]], np.int32)], (255, 255, 255), cv2.LINE_AA)
    ok, png = cv2.imencode(".png", img)
    return app.response_class(png.tobytes(), mimetype="image/png", headers={
        "Content-Disposition": 'attachment; filename="app-icon-1024.png"'})


@app.route("/social-upload", methods=["POST"])
def social_upload_route():
    ch = current_channel()
    platform = (request.form.get("platform") or "").lower()
    video_id = int(request.form.get("id", "0"))
    consent = request.form.get("consent") == "on"

    def job():
        return social_publish.publish_video(
            video_id, platform, ch.id, direct_consent=consent,
        )

    start_job(f"[{ch.id}] {platform.title()} video #{video_id}", job)
    flash(f"Sending video to {platform.title()}...", "ok")
    return redirect(url_for("home", channel=ch.id, type=request.form.get("type", "all")))

@app.route("/analytics-connect", methods=["POST"])
def analytics_connect():
    ch = current_channel()

    def job():
        name = youtube_analytics.connect_analytics(ch)
        youtube_analytics.refresh(ch, days=28)
        return f"Analytics permission connected for {name}. Now click Refresh Analytics."

    start_job(f"[{ch.id}] Connect Analytics", job)
    flash("Opening Google permission for read-only YouTube Analytics...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/analytics-refresh", methods=["POST"])
def analytics_refresh():
    ch = current_channel()

    def job():
        data = youtube_analytics.refresh(ch, days=28)
        return f"Analytics refreshed: {data['start_date']} to {data['end_date']}"

    start_job(f"[{ch.id}] Refresh Analytics", job)
    flash("Refreshing the latest 28-day YouTube Analytics report...", "ok")
    return redirect(url_for("home", channel=ch.id))


# Google sign-in runs in the browser you already have open. The old button
# started a background thread that tried to pop up a second browser window;
# when that silently failed nothing at all appeared to happen. Now the click
# navigates straight to Google and Google sends you back here.
_PENDING_OAUTH: dict[str, dict] = {}
_EMAIL_SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email"]


def _signin_email(credentials) -> str:
    """The Gmail of a fresh sign-in, from the ID token Google sent back."""
    import base64

    token = getattr(credentials, "id_token", None) or ""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return str(json.loads(base64.urlsafe_b64decode(payload)).get("email") or "")
    except Exception:
        return ""


def _oauth_flow(target, redirect_uri: str):
    from google_auth_oauthlib.flow import InstalledAppFlow

    from src.youtube_upload import CONNECT_SCOPES as SCOPES

    # The email scopes are asked for here only, so the dashboard can show which
    # Gmail a channel is signed in with. Uploads keep refreshing with SCOPES,
    # a subset of what is granted, which Google allows; older logins without
    # the email scopes keep working. Google may list the granted scopes in
    # another order or form; that is not an error.
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    flow = InstalledAppFlow.from_client_secrets_file(
        str(target.client_secret_path), [*SCOPES, *_EMAIL_SCOPES],
    )
    flow.redirect_uri = redirect_uri
    return flow


@app.route("/connect", methods=["POST"])
def connect():
    ch = current_channel()
    return connect_account(ch.id, request.form.get("account", "main"))


def _finish_oauth():
    """Complete a Google sign-in that came back to the dashboard's own URL.

    A Desktop OAuth client only accepts loopback redirects whose path is "/",
    which is why Google returns here rather than to a dedicated callback route.
    """
    state = request.args.get("state", "")
    pending = _PENDING_OAUTH.pop(state, None)
    if not pending:
        flash("That Google sign-in link expired. Press Connect again.", "error")
        return redirect(url_for("home"))
    channel_id, account_id = pending["channel"], pending["account"]
    if request.args.get("error"):
        flash(f"Google sign-in cancelled: {request.args['error']}", "error")
        return redirect(url_for("home", channel=channel_id))
    try:
        target = youtube_accounts.channel_for_account(channel_id, account_id)
        flow = _oauth_flow(target, pending["redirect_uri"])
        flow.code_verifier = pending.get("code_verifier")
        # oauthlib refuses to finish OAuth over plain http, and a loopback
        # redirect is always http. google-auth-oauthlib solves this the same
        # way in run_local_server: present the callback URL as https. Only this
        # local string changes — the token request to Google is real HTTPS.
        flow.fetch_token(
            authorization_response=request.url.replace("http://", "https://", 1),
        )
        target.token_path.write_text(flow.credentials.to_json(), encoding="utf-8")
        email = _signin_email(flow.credentials)
        youtube_accounts.set_account_email(channel_id, account_id, email)
    except Exception as exc:
        flash(f"Google sign-in failed: {exc}", "error")
        return redirect(url_for("home", channel=channel_id))
    via = f" (Google account: {email})" if email else ""

    # Say which YouTube channel this actually linked to, so a wrong pick is
    # obvious immediately instead of after videos land in the wrong place.
    try:
        from src.youtube_upload import _youtube

        service = _youtube(target.client_secret_path, target.token_path)
        items = service.channels().list(part="snippet", mine=True).execute().get("items", [])
        name = items[0]["snippet"]["title"] if items else "(no channel on this account)"
        # Show the real YouTube channel name in the row, so nobody has to type one.
        youtube_accounts.set_account_name(channel_id, account_id, name)
        flash(f"Connected '{account_id}' to YouTube channel: {name}{via}", "ok")
    except Exception as exc:
        flash(f"Connected{via}, but could not read the channel name: {exc}", "ok")
    return redirect(url_for("home", channel=channel_id))


@app.route("/disconnect", methods=["POST"])
def disconnect():
    ch = current_channel()
    account_id = request.form.get("account", "main")
    target = youtube_accounts.channel_for_account(ch.id, account_id)
    tok = target.token_path
    if tok.exists():
        tok.rename(tok.with_suffix(tok.suffix + ".bak"))
        flash(f"Disconnected {target.name}. Connect again to link a channel.", "ok")
    else:
        flash("This account was not connected.", "error")
    return redirect(url_for("home", channel=ch.id))


@app.post("/account-add")
def account_add():
    """One button: make room for another YouTube channel and sign in to it.

    The account id is generated and the display name is filled in from the
    YouTube channel itself once the sign-in finishes, so the only thing to do
    is pick the right channel in the Google window.
    """
    ch = current_channel()
    try:
        account = youtube_accounts.add_account(
            ch.id,
            request.form.get("account", "").strip() or youtube_accounts.next_account_id(ch.id),
            request.form.get("name", ""),
            request.form.get("client_secret", ""),
        )
    except Exception as exc:
        flash(str(exc), "error")
        return redirect(url_for("home", channel=ch.id))
    # Go straight to Google instead of making them find the Connect button.
    return connect_account(ch.id, account.id)


def connect_account(channel_id: str, account_id: str):
    """Send the browser to Google's channel picker for one account."""
    try:
        target = youtube_accounts.channel_for_account(channel_id, account_id)
    except Exception as exc:
        flash(str(exc), "error")
        return redirect(url_for("home", channel=channel_id))
    if not target.client_secret_path.is_file():
        flash(f"Missing OAuth JSON file: {target.client_secret}", "error")
        return redirect(url_for("home", channel=channel_id))
    try:
        redirect_uri = url_for("home", _external=True)
        flow = _oauth_flow(target, redirect_uri)
        # No include_granted_scopes: if this Google account already granted
        # extra scopes elsewhere, Google would hand back a wider scope set than
        # was asked for and the exchange fails with "Scope has changed".
        auth_url, state = flow.authorization_url(
            access_type="offline", prompt="consent",
        )
    except Exception as exc:
        flash(f"Could not start Google sign-in: {exc}", "error")
        return redirect(url_for("home", channel=channel_id))
    _PENDING_OAUTH[state] = {
        "channel": channel_id, "account": account_id, "redirect_uri": redirect_uri,
        # PKCE: authorization_url() generated this verifier and Google saw only
        # its hash. The callback builds a fresh Flow, so the verifier has to be
        # carried across or the exchange fails with "Missing code verifier".
        "code_verifier": flow.code_verifier,
    }
    return redirect(auth_url)


@app.post("/account-remove")
def account_remove():
    ch = current_channel()
    account_id = request.form.get("account", "")
    try:
        youtube_accounts.remove_account(ch.id, account_id)
        flash(f"Removed '{account_id}' from {ch.name}.", "ok")
    except Exception as exc:
        flash(str(exc), "error")
    return redirect(url_for("home", channel=ch.id))


@app.post("/project-email")
def project_email_save():
    ch = current_channel()
    project = request.form.get("project", "").strip()
    if project:
        youtube_accounts.set_project_email(project, request.form.get("email", ""))
        flash(f"Saved the Gmail for Google project {project}.", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/youtube-project", methods=["POST"])
def youtube_project():
    ch = current_channel()
    uploaded = request.files.get("client_secret_file")
    if not uploaded or not uploaded.filename:
        flash("Select the Google OAuth client JSON file first.", "error")
        return redirect(url_for("home", channel=ch.id))
    raw = uploaded.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        flash("OAuth JSON file is too large.", "error")
        return redirect(url_for("home", channel=ch.id))
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
        client = payload.get("installed") or payload.get("web")
        if not isinstance(client, dict) or not client.get("client_id") or not client.get("client_secret"):
            raise ValueError("Missing client_id/client_secret")
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        flash(f"Invalid Google OAuth JSON: {exc}", "error")
        return redirect(url_for("home", channel=ch.id))

    filename = f"client_secret_{ch.id}.json"
    target = settings.root / filename
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    config_path = settings.root / "channels.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    for row in config.get("channels", []):
        if row.get("id") == ch.id:
            row["client_secret"] = filename
            break
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")

    if ch.token_path.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        ch.token_path.rename(ch.token_path.with_suffix(ch.token_path.suffix + f".{stamp}.bak"))
    flash(f"Separate Google project saved for {ch.name}. Now click Connect & verify.", "ok")
    return redirect(url_for("home", channel=ch.id))


# ---------- new channel from a topic ----------

def _page_style() -> str:
    """The main dashboard's stylesheet, so the extra pages look the same."""
    import re

    match = re.search(r"<style>.*?</style>", PAGE, re.S)
    return match.group(0) if match else ""


@app.get("/channel-new")
def channel_new():
    return render_template_string(
        NEW_CHANNEL_PAGE, style=_page_style(), spec=None, channels=load_channels(),
        voices=channel_factory.VOICES, categories=channel_factory.CATEGORIES,
        visuals=channel_factory.VISUALS, languages=LANGUAGES,
    )


@app.post("/channel-new/design")
def channel_new_design():
    topic = request.form.get("topic", "")
    try:
        spec = channel_factory.design_channel(topic)
    except Exception as exc:
        flash(f"Could not plan the channel: {exc}", "error")
        return redirect(url_for("channel_new"))
    return render_template_string(
        NEW_CHANNEL_PAGE, style=_page_style(), spec=spec, channels=load_channels(),
        voices=channel_factory.VOICES, categories=channel_factory.CATEGORIES,
        visuals=channel_factory.VISUALS, languages=LANGUAGES,
    )


@app.post("/channel-new/create")
def channel_new_create():
    form = request.form
    spec = {
        "topic": form.get("topic", ""), "name": form.get("name", ""),
        "genre": form.get("genre", ""), "tone": form.get("tone", ""),
        "image_style": form.get("image_style", ""), "seo_suffix": form.get("seo_suffix", ""),
        "voice": form.get("voice", ""), "category_id": form.get("category_id", ""),
        "made_for_kids": form.get("made_for_kids") == "on", "visuals": form.get("visuals", ""),
        "keywords": form.get("keywords", ""), "first_topics": form.get("first_topics", ""),
        "language": form.get("language", "en"),
    }
    try:
        channel_id = channel_factory.create_channel(spec)
    except Exception as exc:
        flash(f"Could not create the channel: {exc}", "error")
        return redirect(url_for("channel_new"))
    flash("Channel created. Finish the three setup steps below and it runs every day by itself.", "ok")
    return redirect(url_for("home", channel=channel_id))


@app.post("/channel-delete")
def channel_delete():
    ch = current_channel()
    try:
        channel_factory.delete_channel(ch.id)
    except Exception as exc:
        flash(str(exc), "error")
        return redirect(url_for("home", channel=ch.id))
    flash(f"Deleted {ch.name}. Its login and topic files were kept as .bak copies. "
          "Press 'Send to GitHub' on any channel so the daily run drops it too.", "ok")
    return redirect(url_for("home"))


@app.get("/guide")
def guide():
    ch = current_channel()
    status = channel_factory.setup_status(ch)
    project_id = status.get("project_id", "")
    full = request.args.get("mode") == "full"
    return render_template_string(
        GUIDE_PAGE, style=_page_style(), ch=ch, channels=load_channels(), full=full,
        steps=setup_guide.steps_for(project_id) if full else setup_guide.quick_steps_for(project_id),
        who=setup_guide.WHO, project_id=project_id,
    )


@app.post("/guide/shot/<step_id>")
def guide_shot_save(step_id):
    uploaded = request.files.get("shot")
    try:
        if not uploaded:
            raise ValueError("No screenshot received.")
        setup_guide.save_shot(step_id, uploaded.read(6 * 1024 * 1024 + 1))
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@app.post("/guide/shot/<step_id>/delete")
def guide_shot_delete(step_id):
    try:
        setup_guide.delete_shot(step_id)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@app.get("/guide/shot/<step_id>")
def guide_shot(step_id):
    path = setup_guide.shot_path(step_id)
    if not path:
        abort(404)
    response = send_file(path)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/guide/client")
def guide_client():
    page = setup_guide.client_guide_html(request.args.get("email", ""))
    return app.response_class(
        page, mimetype="text/html",
        headers={"Content-Disposition": 'attachment; filename="connect-your-youtube-channel.html"'},
    )


@app.post("/channel-slot")
def channel_slot_change():
    ch = current_channel()
    try:
        channel_factory.set_slot(ch.id, int(request.form.get("slot", "0")))
        flash(f"{ch.name} now builds at {slots.label(int(request.form.get('slot', '0')))}. "
              "Press 'Send to GitHub' so the daily runs use the new time.", "ok")
    except Exception as exc:
        flash(f"Could not change the build time: {exc}", "error")
    return redirect(url_for("home", channel=ch.id))


# Ownership-check files (TikTok "URL properties", Google, Meta) published at the
# root of the GitHub Pages site through site_extra/ (scripts/build_status_page.py).
_SITE_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(txt|html)$")
# Pages the site builds itself; an upload must never replace one of them.
_SITE_OWN_FILES = {"index.html", "privacy.html", "terms.html", "404.html"}


def site_extra_files() -> list[str]:
    folder = settings.root / "site_extra"
    return sorted(p.name for p in folder.glob("*") if p.is_file() and p.name != "README.md") if folder.is_dir() else []


app.jinja_env.globals.update(site_extra_files=site_extra_files)


@app.post("/site-file")
def site_file_upload():
    """Put a verification file on the website: save, commit, push, rebuild Pages."""
    import subprocess

    ch = current_channel()
    uploaded = request.files.get("site_file")
    name = Path(getattr(uploaded, "filename", "") or "").name
    if not uploaded or not _SITE_FILE_NAME.match(name) or name.lower() in _SITE_OWN_FILES:
        flash("Only a verification file works: .txt or .html, with only English letters/numbers in the name "
              "(like tiktokAbC123.txt).", "error")
        return redirect(url_for("home", channel=ch.id))
    data = uploaded.read(65_537)
    if not data or len(data) > 65_536:
        flash("The file is empty or too big (over 64 KB). A verification file is small.", "error")
        return redirect(url_for("home", channel=ch.id))
    folder = settings.root / "site_extra"
    folder.mkdir(exist_ok=True)
    (folder / name).write_bytes(data)
    site = setup_guide.SITE

    def job():
        def run(*command):
            done = subprocess.run(command, cwd=settings.root, capture_output=True, text=True)
            if done.returncode != 0:
                raise RuntimeError(f"{' '.join(command[:3])} failed: {(done.stderr or done.stdout).strip()[:300]}")
            return done.stdout

        if not (settings.root / ".git").exists():
            raise RuntimeError("This PC has no git repo for the bot; the file was saved in site_extra, "
                               "but to send it to the website, do this from the PC that has the repo.")
        run("git", "add", "--", f"site_extra/{name}")
        staged = subprocess.run(["git", "diff", "--cached", "--quiet", "--", f"site_extra/{name}"],
                                cwd=settings.root).returncode
        if staged:
            # Only this file is committed, whatever else is changed on this PC.
            run("git", "commit", "-m", f"site_extra: add {name} (ownership check)", "--", f"site_extra/{name}")
        run("git", "push", "origin", "HEAD")
        run("gh", "workflow", "run", "status-page.yml")
        url = f"{site}{name}"
        import time
        import urllib.request

        for _ in range(40):                     # GitHub Pages takes 2-4 minutes
            time.sleep(10)
            try:
                with urllib.request.urlopen(url + f"?check={int(time.time())}", timeout=20) as response:
                    if response.status == 200 and response.read().strip() == data.strip():
                        return f"Live: {url} : now click Verify in TikTok/Google."
            except Exception:
                continue
        return f"Sent, but not live yet: {url} . Open the link in 2-3 minutes to check, then Verify."

    start_job(f"Verification file to website: {name}", job)
    flash(f"Sending {name} to the website (2-4 minutes). When 'Live' shows in Jobs below, click Verify.", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/display-timezone")
def display_timezone_change():
    ch = current_channel()
    try:
        slots.set_display_timezone(request.form.get("tz", ""))
        flash(f"Times now shown in {slots.TIMEZONES[slots.display_timezone()]}.", "ok")
    except Exception as exc:
        flash(f"Could not change the time zone: {exc}", "error")
    return redirect(url_for("home", channel=ch.id))


@app.post("/channel-language")
def channel_language_change():
    ch = current_channel()
    language = request.form.get("language", "en")
    try:
        channel_factory.set_language(ch.id, language)
        words = "Urdu (Roman Urdu on screen, Urdu voice)" if language == "ur" else "English"
        flash(f"{ch.name}: new videos will be in {words}. Videos already made stay as they are. "
              "Press 'Send to GitHub' so the daily runs use it too.", "ok")
    except Exception as exc:
        flash(f"Could not change the language: {exc}", "error")
    return redirect(url_for("home", channel=ch.id))


@app.post("/automation")
def automation_toggle():
    ch = current_channel()
    on = request.form.get("on") == "1"
    set_dashboard_automation(on)
    flash("This PC now makes and uploads missing daily videos by itself." if on else
          "This PC's automation is off: only GitHub makes the daily videos; buttons still work.", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/github-identity/refresh")
def github_identity_refresh():
    ch = current_channel()
    info = github_identity.identity(refresh=True)
    if info.get("error"):
        flash(info["error"], "error")
    else:
        flash(f"GitHub account: {info.get('login')} ({info.get('email') or 'no public email'})", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/github-sync")
def github_sync():
    ch = current_channel()
    try:
        flash(channel_factory.sync_to_github(), "ok")
    except Exception as exc:
        flash(f"GitHub update failed: {exc}", "error")
    return redirect(url_for("home", channel=ch.id))


@app.route("/drive-connect", methods=["POST"])
def drive_connect():
    ch = current_channel()

    def job():
        return f"Google Drive connected: {drive_storage.connect()}"

    start_job("Connect Google Drive", job)
    flash("Opening Google Drive sign-in...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.route("/drive-backup", methods=["POST"])
def drive_backup():
    ch = current_channel()

    def job():
        conn = sqlite3.connect(settings.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT id, video_path, drive_url FROM videos").fetchall()
        conn.close()
        moved = 0
        for r in rows:
            vp = Path(r["video_path"]) if r["video_path"] else None
            if r["drive_url"] or not vp or not vp.exists():
                continue
            try:
                link = drive_storage.upload_file(vp)
                set_drive_url(int(r["id"]), link)
                vp.unlink(missing_ok=True)
                moved += 1
            except Exception as e:
                return f"Stopped after {moved}: {e}"
        # also clear leftover intermediate files in every run folder
        for run in settings.runs_dir.glob("*"):
            if run.is_dir():
                for f in run.iterdir():
                    if f.is_file() and f.name not in {"thumbnail.jpg", "subtitles.srt"}:
                        f.unlink(missing_ok=True)
        return f"Backed up {moved} videos to Drive and freed local space."

    start_job("Backup videos to Drive & free space", job)
    flash("Uploading local videos to Google Drive...", "ok")
    return redirect(url_for("home", channel=ch.id))


@app.post("/pollinations-key")
def pollinations_key_save():
    ch = current_channel()
    try:
        save_pollinations_api_key(request.form.get("api_key", ""))
        flash("Free Pollinations image key saved. New image jobs will use it immediately.", "ok")
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("home", channel=ch.id))


@app.post("/pexels-key")
def pexels_key_save():
    ch = current_channel()
    from src.thumbnails import save_pexels_api_key

    try:
        save_pexels_api_key(request.form.get("api_key", ""))
        flash("Free Pexels key saved. New thumbnails will use free stock photos.", "ok")
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("home", channel=ch.id))


@app.route("/status")
def status():
    return jsonify(JOBS)


@app.get("/video-progress")
def video_progress():
    ch = current_channel()
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT id, status, COALESCE(upload_progress, 0) AS progress
               FROM videos WHERE channel = ? AND hidden_at IS NULL""",
            (ch.id,),
        ).fetchall()
        return jsonify({str(row["id"]): {"status": row["status"], "progress": int(row["progress"] or 0)} for row in rows})
    finally:
        conn.close()


@app.route("/media")
def media():
    return send_file(_safe_media(request.args.get("path", "")))


NEW_CHANNEL_PAGE = r"""
<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>New channel · Story Bot STUDIO</title>
{{ style|safe }}
<style>
  .newch{max-width:860px}
  .newch label.field textarea{background:#12162a;border:1px solid var(--line);color:var(--text);padding:10px 12px;border-radius:10px;font:inherit;min-height:70px;resize:vertical}
  .newch .grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px;margin-top:14px}
  .newch select{max-width:none;min-width:0}
</style></head><body>
<header><div class="logo">🎬</div><div><h1>New channel</h1>
  <div class="sub">Describe a topic. AI plans the channel; you check it and create it.</div></div></header>
<div class="wrap newch">
  <div class="tabs">{% for c in channels %}<a class="tab" href="/?channel={{c.id}}">{{c.name}}</a>{% endfor %}<a class="tab active" href="/channel-new">➕ New channel</a></div>
  {% with msgs = get_flashed_messages(with_categories=true) %}{% for cat,msg in msgs %}<div class="flash {{cat}}">{{msg}}</div>{% endfor %}{% endwith %}

  <div class="card" style="margin-bottom:18px">
    <form method="post" action="/channel-new/design" class="row" style="align-items:flex-end;gap:12px" onsubmit="this.querySelector('button').disabled=true;this.querySelector('button').textContent='Planning… (about 20 seconds)'">
      <label class="field">What is the channel about?
        <input type="text" name="topic" required minlength="3" maxlength="200" placeholder="e.g. cooking for beginners, space facts, cat stories" value="{{spec.topic if spec else ''}}">
      </label>
      <button class="green" type="submit">✨ {{'Plan again' if spec else 'Plan this channel'}}</button>
    </form>
  </div>

  {% if spec %}
  <form method="post" action="/channel-new/create" class="card">
    <strong>Check the plan</strong>
    <div class="hint">Change anything you like. Nothing is created until you press the button at the bottom.</div>
    <input type="hidden" name="topic" value="{{spec.topic}}">
    <div class="grid2">
      <label class="field">Channel name<input type="text" name="name" value="{{spec.name}}" required maxlength="40"></label>
      <label class="field">Niche (one or two words)<input type="text" name="genre" value="{{spec.genre}}" required maxlength="30"></label>
      <label class="field">Voice<select name="voice">{% for v,label in voices.items() %}<option value="{{v}}" {{'selected' if v==spec.voice else ''}}>{{label}}</option>{% endfor %}</select></label>
      <label class="field">Pictures<select name="visuals">{% for v,label in visuals.items() %}<option value="{{v}}" {{'selected' if v==spec.visuals else ''}}>{{label}}</option>{% endfor %}</select></label>
      <label class="field">YouTube category<select name="category_id">{% for v,label in categories.items() %}<option value="{{v}}" {{'selected' if v==spec.category_id else ''}}>{{label}}</option>{% endfor %}</select></label>
      <label class="field">Title ending<input type="text" name="seo_suffix" value="{{spec.seo_suffix}}" maxlength="40"></label>
      <label class="field">Video language<select name="language">{% for v,label in languages.items() %}<option value="{{v}}" {{'selected' if v==spec.language else ''}}>{{label}}</option>{% endfor %}</select></label>
    </div>
    <div class="grid2">
      <label class="field">How the scripts should sound<textarea name="tone" maxlength="300">{{spec.tone}}</textarea></label>
      <label class="field">Picture style<textarea name="image_style" maxlength="200">{{spec.image_style}}</textarea></label>
      <label class="field">Search keywords (comma separated)<textarea name="keywords">{{spec.keywords|join(', ')}}</textarea></label>
      <label class="field">First video ideas (one per line, one a day)<textarea name="first_topics" rows="5">{{spec.first_topics|join('\n')}}</textarea></label>
    </div>
    <label class="chk" style="margin-top:14px;display:block"><input type="checkbox" name="made_for_kids" {{'checked' if spec.made_for_kids else ''}}> Made for kids <span class="hint">(YouTube rule: tick only if the audience is young children)</span></label>
    <div class="row" style="margin-top:16px;gap:12px;align-items:center">
      <button class="green" type="submit">Create channel</button>
      <span class="hint">Next: give it its own Google Cloud project, connect YouTube, and send it to GitHub.</span>
    </div>
  </form>
  {% endif %}
</div></body></html>
"""


GUIDE_PAGE = r"""
<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Setup guide · Story Bot STUDIO</title>
{{ style|safe }}
<style>
  .gd{max-width:900px}
  .gd h3{margin:26px 0 4px;font-size:18px}
  .step{display:grid;grid-template-columns:42px 1fr;gap:12px;padding:16px;border:1px solid var(--line);border-radius:14px;background:var(--panel);margin-bottom:12px}
  .num{width:34px;height:34px;border-radius:50%;display:grid;place-items:center;font-weight:700;background:linear-gradient(135deg,var(--accent),var(--accent2))}
  .step h4{margin:4px 0 6px;font-size:16px}
  .step p{margin:4px 0;line-height:1.55}
  .step .tip{color:var(--muted);font-size:13px}
  .step .go{display:inline-block;margin:8px 0 2px;padding:8px 12px;border-radius:10px;background:rgba(108,140,255,.15);border:1px solid rgba(108,140,255,.4);font-weight:600;font-size:14px}
  .shot{margin-top:10px;border:2px dashed var(--line);border-radius:12px;padding:14px;text-align:center;color:var(--muted);font-size:13px;cursor:pointer;outline:none}
  .shot:focus{border-color:var(--accent);color:var(--text)}
  .shot img{display:block;max-width:100%;height:auto;border-radius:8px;margin:0 auto}
  .shot.has{border-style:solid;padding:6px}
  .shot-tools{display:flex;gap:8px;justify-content:flex-end;margin-top:6px}
  .client-box{border:1px solid rgba(61,220,151,.45);background:rgba(61,220,151,.07);border-radius:14px;padding:16px;margin:18px 0}
  .client-box textarea{width:100%;margin-top:8px;background:#12162a;border:1px solid var(--line);color:var(--text);border-radius:10px;padding:10px;font:inherit;font-size:13px}
</style></head><body>
<header><div class="logo">📘</div><div><h1>Google Cloud setup guide</h1>
  <div class="sub">For: {{ch.name}}{% if project_id %} · project <b>{{project_id}}</b> (links open on it){% endif %}</div></div></header>
<div class="wrap gd">
  <div class="tabs"><a class="tab" href="/?channel={{ch.id}}">← Back to {{ch.name}}</a>
    <a class="tab {{'' if full else 'active'}}" href="/guide?channel={{ch.id}}">⚡ Quick: I do everything</a>
    <a class="tab {{'active' if full else ''}}" href="/guide?channel={{ch.id}}&mode=full">Full: client does part 1</a></div>

  <div class="card">
    <strong>Screenshots: add them once, use them for every client</strong>
    <div class="hint">While you do one real setup, take a screenshot at each step (<b>Win + Shift + S</b>), click that step's dashed box below and press <b>Ctrl + V</b>. Or click the box to pick an image file. Screenshots are saved on this PC only, in <code>data/guide/</code>. Before sending them to a client, make sure they do not show anything private.</div>
  </div>

  {% if full %}
  <div class="client-box" id="client">
    <strong>📤 Send the client their part</strong>
    <div class="hint">The client only does Part 1 (4 steps). Type your Gmail once; it goes into the guide and the message.</div>
    <div class="row" style="margin-top:8px;align-items:flex-end;gap:10px">
      <label class="field" style="flex:0 1 280px">Your Gmail<input type="text" id="guide-email" placeholder="you@gmail.com"></label>
      <a class="btn-link green" id="client-download" href="/guide/client">⬇ Download client guide (one file, with screenshots)</a>
      <button type="button" class="ghost sm" id="guide-copy">📋 Copy WhatsApp message</button>
    </div>
    <textarea id="guide-message" readonly rows="7"></textarea>
    <div class="hint">Send the downloaded file with the message. It opens in any browser, on a phone too.</div>
  </div>
  {% endif %}

  {% set ns = namespace(part='', n=0) %}
  {% for step in steps %}
    {% if step.who != ns.part %}{% set ns.part = step.who %}
      <h3>{{ who[step.who] }}</h3>
    {% endif %}
    {% set ns.n = ns.n + 1 %}
    <div class="step">
      <div class="num">{{ns.n}}</div>
      <div>
        <h4>{{step.title}}</h4>
        <p>{{step.do|safe}}</p>
        {% if step.link %}<a class="go" href="{{step.link}}" target="_blank" rel="noopener">{{step.link_label}} ↗</a>{% endif %}
        {% if step.tip %}<p class="tip">💡 {{step.tip|safe}}</p>{% endif %}
        <div class="shot {{'has' if step.has_shot else ''}}" tabindex="0" data-step="{{step.id}}">
          {% if step.has_shot %}<img src="/guide/shot/{{step.id}}" alt="Screenshot of step {{ns.n}}">
          {% else %}📷 No screenshot yet. Click here, then press <b>Ctrl + V</b> (or click again to choose a file).{% endif %}
        </div>
        {% if step.has_shot %}<div class="shot-tools"><button type="button" class="ghost sm" data-delete="{{step.id}}">Remove screenshot</button></div>{% endif %}
      </div>
    </div>
  {% endfor %}
  <input type="file" id="shot-file" accept="image/png,image/jpeg" hidden>
</div>
<script>
(function () {
  var email = document.getElementById('guide-email'), box = document.getElementById('guide-message'),
      copy = document.getElementById('guide-copy'), dl = document.getElementById('client-download');
  if (email) {
  try { email.value = localStorage.getItem('guide-email') || ''; } catch (e) {}
  function render() {
    var who = email.value.trim() || '[my Gmail]';
    dl.href = '/guide/client?email=' + encodeURIComponent(email.value.trim());
    box.value = "Hello! Connecting your YouTube channel to the bot takes 2 minutes on a computer. " +
      "Open the attached file (connect-your-youtube-channel.html). It has 4 steps with screenshots.\n\n" +
      "Short version:\n" +
      "1. Open https://console.cloud.google.com/projectcreate, name it \"My YouTube Bot\", click Create.\n" +
      "2. Open https://console.cloud.google.com/iam-admin/iam, click \"Grant access\".\n" +
      "3. Enter " + who + ", role \"Basic > Editor\", Save.\n" +
      "4. Copy the \"Project ID\" and send it to me.\n\n" +
      "This does not give me your password or Gmail. Thank you!";
  }
  email.addEventListener('input', function () { try { localStorage.setItem('guide-email', email.value.trim()); } catch (e) {} render(); });
  copy.addEventListener('click', function () {
    box.select();
    var done = function () { copy.textContent = '✅ Copied'; setTimeout(function () { copy.textContent = '📋 Copy WhatsApp message'; }, 1500); };
    if (navigator.clipboard) { navigator.clipboard.writeText(box.value).then(done, function () { document.execCommand('copy'); done(); }); }
    else { document.execCommand('copy'); done(); }
  });
  render();
  }

  if (!window.__cpBound) {
    window.__cpBound = true;
    document.addEventListener('click', function (e) {
      var c = e.target.closest ? e.target.closest('code.cp') : null;
      if (!c) return;
      if (!c.dataset.copy) c.dataset.copy = c.textContent.trim();
      var v = c.dataset.copy;
      var shown = function () {
        c.textContent = '✅ copied';
        clearTimeout(c.__cpTimer);
        c.__cpTimer = setTimeout(function () { c.textContent = v; }, 1200);
      };
      var fallback = function () {
        var box = document.createElement('textarea');
        box.value = v; box.setAttribute('readonly', ''); box.style.position = 'fixed'; box.style.opacity = '0';
        document.body.appendChild(box); box.select();
        try { document.execCommand('copy'); shown(); } catch (err) { window.prompt('Copy this:', v); }
        document.body.removeChild(box);
      };
      if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(v).then(shown, fallback);
      else fallback();
    });
  }

  // Screenshots: paste into the focused box, or click a focused box to pick a file.
  var picker = document.getElementById('shot-file'), target = null;
  function upload(step, file) {
    var fd = new FormData(); fd.append('shot', file);
    var el = document.querySelector('.shot[data-step="' + step + '"]');
    if (el) el.textContent = 'Saving…';
    fetch('/guide/shot/' + step, { method: 'POST', body: fd }).then(function (r) { return r.json(); }).then(function (j) {
      if (!j.ok) { alert(j.error || 'Could not save'); }
      location.hash = ''; location.reload();
    });
  }
  document.querySelectorAll('.shot').forEach(function (el) {
    el.addEventListener('click', function () {
      if (document.activeElement === el && el.dataset.armed) { target = el.dataset.step; picker.click(); }
      el.dataset.armed = '1'; el.focus();
    });
    el.addEventListener('blur', function () { delete el.dataset.armed; });
  });
  picker.addEventListener('change', function () { if (picker.files[0] && target) upload(target, picker.files[0]); });
  document.addEventListener('paste', function (e) {
    var el = document.activeElement;
    if (!el || !el.classList || !el.classList.contains('shot')) return;
    var items = (e.clipboardData || {}).items || [];
    for (var i = 0; i < items.length; i++) {
      if (items[i].type.indexOf('image') === 0) { e.preventDefault(); upload(el.dataset.step, items[i].getAsFile()); return; }
    }
  });
  document.querySelectorAll('[data-delete]').forEach(function (b) {
    b.addEventListener('click', function () {
      fetch('/guide/shot/' + b.dataset.delete + '/delete', { method: 'POST' }).then(function () { location.reload(); });
    });
  });
})();
</script>
</body></html>
"""


PAGE = r"""
<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Story Bot STUDIO</title>
<style>
  :root{--bg:#0f1220;--panel:#191d33;--panel2:#20263f;--line:#2b3251;--text:#e8ebf5;
    --muted:#98a0c0;--accent:#6c8cff;--accent2:#ff6ea9;--ok:#3ddc97;--warn:#ffcf5c;--err:#ff6b6b}
  *{box-sizing:border-box}
  body{margin:0;font-family:'Segoe UI',system-ui,Arial,sans-serif;color:var(--text);min-height:100vh;
    background:radial-gradient(1200px 600px at 80% -10%, #262c4d 0%, transparent 60%), var(--bg)}
  a{color:var(--accent);text-decoration:none}
  header{padding:20px 32px;display:flex;align-items:center;gap:16px;border-bottom:1px solid var(--line);
    background:rgba(15,18,32,.6);backdrop-filter:blur(6px);position:sticky;top:0;z-index:10}
  .logo{width:44px;height:44px;border-radius:12px;display:grid;place-items:center;
    background:linear-gradient(135deg,var(--accent),var(--accent2));font-size:24px}
  header h1{font-size:20px;margin:0}.sub{color:var(--muted);font-size:13px;margin-top:2px}
  .pro{margin-left:auto;font-size:12px;color:var(--ok);border:1px solid #1f6b45;background:#12301f;padding:5px 12px;border-radius:999px;font-weight:700}
  .wrap{max-width:1200px;margin:0 auto;padding:22px 24px 80px}
  .tabs{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:18px}
  .tab{padding:9px 16px;border-radius:999px;border:1px solid var(--line);background:#161a2e;color:var(--muted);font-weight:600;font-size:14px}
  .tab.active{background:linear-gradient(135deg,var(--accent),#4d6dff);color:#fff;border-color:transparent}
  .grid{display:grid;gap:16px}.stats{grid-template-columns:repeat(4,1fr);margin-bottom:18px}
  .card{background:linear-gradient(180deg,var(--panel),var(--panel2));border:1px solid var(--line);border-radius:16px;padding:18px}
  .stat .n{font-size:30px;font-weight:700}.stat .l{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.5px}
  h2{font-size:15px;margin:22px 0 12px;color:#cdd4f0}
  .row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
  select,input[type=number]{background:#12162a;border:1px solid var(--line);color:var(--text);padding:10px 12px;border-radius:10px;outline:none;font:inherit}
  select{flex:1;min-width:240px;max-width:560px}
  label.chk{display:flex;align-items:center;gap:7px;color:var(--muted);font-size:14px}
  button{cursor:pointer;border:none;border-radius:10px;padding:10px 15px;font-weight:600;color:#fff;font:inherit;background:linear-gradient(135deg,var(--accent),#4d6dff)}
  button.ghost{background:#232a45;color:var(--text);border:1px solid var(--line)}
  button.pink{background:linear-gradient(135deg,var(--accent2),#ff4f97)}
  button.green{background:linear-gradient(135deg,#2fbf71,#20a35c)}
  button.red{background:linear-gradient(135deg,#ff6b6b,#e03131)}
  button.sm{padding:7px 11px;font-size:13px}button:hover{filter:brightness(1.08)}button:disabled{opacity:.62;cursor:not-allowed;filter:none}
  .chip{display:inline-block;padding:2px 9px;border-radius:6px;background:#2a3152;color:#c7cff0;font-size:12px;margin-left:6px}
  .flash{padding:12px 16px;border-radius:12px;margin-bottom:14px;border:1px solid}
  .flash.ok{background:#12301f;border-color:#1f6b45;color:#a9f0cd}.flash.error{background:#331617;border-color:#7a2b2f;color:#ffb9bd}
  .jobs-box .job{display:flex;justify-content:space-between;gap:12px;align-items:center;padding:10px 14px;border:1px solid var(--line);border-radius:10px;margin-bottom:8px;background:#161a2e}
  .badge{font-size:12px;padding:3px 10px;border-radius:999px;font-weight:600}
  .badge.queued{background:#2a2f4d;color:#b9c1e6}.badge.running{background:#3a2f12;color:var(--warn)}
  .badge.done{background:#123122;color:var(--ok)}.badge.error{background:#331617;color:var(--err)}
  .vids{grid-template-columns:repeat(auto-fill,minmax(280px,1fr))}
  .vid video{width:100%;max-height:360px;border-radius:12px;background:#000;display:block}
  .vid .t{font-weight:600;margin:8px 0 4px;font-size:14px}
  .st{font-size:12px;font-weight:600;padding:2px 8px;border-radius:6px}
  .st.uploaded{background:#123122;color:var(--ok)}.st.rendered{background:#2a2f4d;color:#b9c1e6}
  .st.scheduled,.st.facebook_only{background:#1a2b4d;color:#8fb4ff}
  .chtab{display:inline-flex;align-items:center;gap:8px;padding:6px 14px 6px 6px}
  .chtab img,.chtab-dot{width:28px;height:28px;border-radius:50%;object-fit:cover;display:inline-grid;place-items:center;background:#2a3152;color:#fff;font-size:13px}
  .chtab small{font-size:11px;opacity:.8;font-weight:600;padding:1px 7px;border-radius:99px;background:rgba(0,0,0,.25)}
  .ch-hero{position:relative;border:1px solid var(--line);border-radius:16px;overflow:hidden;margin-bottom:18px;
    background:linear-gradient(90deg,rgba(15,18,32,.97) 30%,rgba(15,18,32,.75)),var(--banner,linear-gradient(135deg,#1e2544,#141831));background-size:cover;background-position:center}
  .ch-hero-in{display:flex;gap:16px;align-items:center;padding:16px 18px;flex-wrap:wrap}
  .ch-av{width:72px;height:72px;border-radius:50%;object-fit:cover;border:3px solid rgba(255,255,255,.12);display:grid;place-items:center;background:#2a3152;font-size:28px;font-weight:800;flex:none}
  .ch-info{flex:1;min-width:220px}.ch-name{font-size:22px;font-weight:800}.ch-name a{font-size:13px;font-weight:600;margin-left:6px}
  .ch-stats{display:flex;gap:14px;flex-wrap:wrap;font-size:13px;color:var(--muted);margin-top:2px}.ch-stats b{color:var(--text)}
  .ch-pal{display:flex;gap:5px}.ch-pal i{width:22px;height:22px;border-radius:6px;border:1px solid rgba(255,255,255,.15)}
  .bk-row{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px;margin-top:12px}
  .bk-box{border:1px solid var(--line);border-radius:12px;padding:12px;background:var(--panel2)}
  .bk-label{font-size:12px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;color:var(--muted);margin-bottom:6px}
  .bk-logo{max-width:100%;max-height:90px;border-radius:8px;background:#0b0d14;padding:6px}
  .bk-pal{display:grid;gap:5px}.bk-pal div{display:flex;align-items:center;gap:8px;font-size:12.5px}.bk-pal i{width:26px;height:20px;border-radius:5px;border:1px solid rgba(255,255,255,.15)}.bk-pal span{color:var(--muted)}
  .bk-gallery{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}
  .bk-img{position:relative;display:block;height:150px;border-radius:10px;overflow:hidden;border:1px solid var(--line);background:#0b0d14}
  .bk-img img{height:150px;width:auto;display:block}
  .bk-img span{position:absolute;left:0;right:0;bottom:0;font-size:11px;padding:3px 7px;background:rgba(0,0,0,.65);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .bk-img form{position:absolute;top:4px;right:4px}.bk-img form button{width:22px;height:22px;border-radius:50%;border:0;background:rgba(0,0,0,.7);color:#fff;cursor:pointer}
  .bk-compare{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:14px;margin-top:14px}
  .bk-col{border:1px solid var(--line);border-radius:12px;padding:12px;background:var(--panel2);min-width:0}
  .bk-col-head{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap}
  .bk-pick{display:inline-flex;align-items:center;cursor:pointer;border:1px solid var(--line);border-radius:8px;padding:5px 11px;font-size:13px}
  .bk-pick:hover{border-color:var(--accent)}
  .bk-score{position:absolute;top:6px;right:6px;font-size:11px;padding:2px 8px;border-radius:99px;background:rgba(0,0,0,.72)}
  .bk-score.ok{color:#4dffa8}.bk-score.bad{color:#ffd56b}
  .bk-add{display:flex;flex-direction:column;gap:6px;justify-content:center;height:150px;padding:10px;border:1px dashed var(--line);border-radius:10px}
  .comp-head{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;flex-wrap:wrap}
  .comp-ta{width:100%;background:#12162a;border:1px solid var(--line);color:var(--text);padding:8px 10px;border-radius:10px;font:inherit;resize:vertical}
  .comp-chans{display:grid;grid-template-columns:repeat(auto-fill,minmax(205px,1fr));gap:10px;padding:12px 0 6px}
  .comp-chan{position:relative;display:flex;align-items:center;gap:10px;min-width:0;padding:10px 30px 10px 10px;border-radius:14px;border:1px solid var(--line);background:var(--panel2);color:var(--text);cursor:pointer;text-align:left;font:inherit;transition:border-color .15s,transform .15s}
  .comp-chan:hover{border-color:#3e4775;transform:translateY(-1px)}
  .comp-chan.active{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent) inset;background:#252d4d}
  .comp-chan.bad{border-color:#6b2a30}
  .comp-av{width:42px;height:42px;border-radius:50%;object-fit:cover;flex:none;display:grid;place-items:center;background:#2a3152;font-weight:700;color:#fff}
  .comp-av.all{background:linear-gradient(135deg,var(--accent),var(--accent2))}
  .comp-meta{display:flex;flex-direction:column;min-width:0}.comp-meta b{font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .comp-meta small{font-size:11.5px;color:var(--muted)}
  .comp-open{position:absolute;top:6px;right:9px;font-size:13px;color:var(--muted)}.comp-open:hover{color:var(--accent)}
  i.x{font-style:normal;font-weight:700;color:var(--warn)}i.x.hot{color:var(--ok)}
  .comp-bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:8px 0 12px}
  .seg{display:inline-flex;background:#141830;border:1px solid var(--line);border-radius:10px;padding:3px}
  .seg button{background:none;border:0;color:var(--muted);font:inherit;font-size:12.5px;padding:5px 11px;border-radius:7px;cursor:pointer}
  .seg button.active{background:var(--panel2);color:var(--text);box-shadow:0 0 0 1px var(--line) inset}
  .comp-pager{display:flex;gap:6px;align-items:center;justify-content:center;flex-wrap:wrap;margin-top:14px}
  .comp-pager button{min-width:36px;height:34px;padding:0 10px;border-radius:9px;border:1px solid var(--line);background:var(--panel2);color:var(--text);font:inherit;font-size:13px;cursor:pointer}
  .comp-pager button.active{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:700}
  .comp-pager button:disabled{opacity:.4;cursor:default}
  .comp-pager .hint{margin-left:8px}
  .comp-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px}
  .comp-vid{border:1px solid var(--line);border-radius:12px;overflow:hidden;background:var(--panel2);display:flex;flex-direction:column}
  .comp-thumb{position:relative;display:block;aspect-ratio:16/9;background:#11152a}
  .comp-thumb img{width:100%;height:100%;object-fit:cover;display:block}
  .x-badge{position:absolute;top:7px;left:7px;font-size:11.5px;font-weight:700;padding:3px 8px;border-radius:99px;background:rgba(0,0,0,.72);backdrop-filter:blur(4px)}
  .x-badge.hot{color:#4dffa8}.x-badge.warm{color:#ffd56b}.x-badge.cold{color:#b9bfd8}
  .kind-badge{position:absolute;bottom:7px;right:7px;font-size:10.5px;font-weight:800;letter-spacing:.5px;padding:2px 7px;border-radius:5px;background:#ff3d57;color:#fff}
  .comp-body{padding:9px 11px 11px;display:grid;gap:5px}
  .comp-title{color:var(--text);font-weight:600;font-size:13.5px;line-height:1.3;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
  .comp-title:hover{color:var(--accent)}
  .comp-by{display:flex;align-items:center;gap:6px;font-size:12px;color:#c7cff0}.comp-by img{width:18px;height:18px;border-radius:50%}
  .ours{font-size:12px;padding:5px 8px;border-radius:8px;background:#151a32;color:var(--muted)}
  .ours.made{background:#123326;color:#7ee2a8}.ours.making{background:#33290f;color:var(--warn)}.ours.next{background:#1b2347;color:#a9bbff}
  .ptimes{display:grid;gap:6px;margin:8px 0}.pt{border:1px solid var(--line);border-radius:9px;padding:7px 9px}
  .pt-name{font-weight:600;font-size:13px;margin-bottom:3px}.pt-ic{display:inline-block;width:18px;opacity:.8}
  .pt-step{font-size:12px;color:var(--muted,#9aa3b8);display:flex;gap:6px;align-items:baseline;flex-wrap:wrap}
  .pt-step b{color:var(--text)}.pt-step .dot{width:7px;height:7px;border-radius:50%;flex:none;transform:translateY(-1px)}
  .pt-step.done .dot{background:#3ecf7a}.pt-step.wait .dot{background:#e8b339}.pt-step.fail .dot{background:var(--err)}
  .thumb-check{border:1px solid var(--line);border-radius:10px;padding:8px;margin:8px 0;display:grid;gap:6px}
  .thumb-check img{width:100%;aspect-ratio:16/9;object-fit:cover;border-radius:7px;display:block}
  .thumb-check.ok .thumb-verdict{color:#7ee2a8;font-size:12px}.thumb-check.bad{border-color:#7a2a2c}
  .thumb-check.bad .thumb-verdict{color:var(--err);font-size:12px}
  .st.thumbnail_pending{background:#3a2f12;color:var(--warn)}.st.upload_failed,.st.quality_failed,.st.duplicate_blocked{background:#331617;color:var(--err)}
  .st.daily_upload_pending{background:#2d2754;color:#c9b7ff}.st.awaiting_approval{background:#3a2f12;color:var(--warn)}
  .muted{color:var(--muted);font-size:13px}.err{color:var(--err);font-size:11px;margin-top:6px;max-height:48px;overflow:auto}
  .hint{font-size:12px;color:var(--muted);margin-top:8px}
  .bar{height:8px;background:#12162a;border-radius:999px;overflow:hidden;margin:8px 0}
  .bar>i{display:block;height:100%;background:linear-gradient(90deg,var(--accent),var(--ok))}
  .channel-banner{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:18px;padding:14px 16px;
    border:1px solid #40538d;border-radius:14px;background:linear-gradient(135deg,#1a2342,#20294a)}
  .channel-banner .name{font-size:18px;font-weight:750}.channel-banner .only{margin-left:auto;color:#a9f0cd;
    background:#12301f;border:1px solid #1f6b45;padding:5px 10px;border-radius:999px;font-size:12px;font-weight:700}
  .workspace-title{margin:22px 0 12px;font-size:13px;color:#98a0c0;text-transform:uppercase;letter-spacing:.9px;font-weight:700}
  .action-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;align-items:start}
  .action-card{height:100%;border-top:3px solid var(--accent)}
  .action-card.long{border-top-color:var(--accent2)}.action-card.buffer{border-top-color:var(--ok)}
  .action-card.custom{border-top-color:var(--warn)}.action-card.full{grid-column:1/-1}
  .action-head{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:14px}
  .action-head h2{font-size:17px;margin:0;color:#edf0ff}.scope{font-size:11px;color:#b9c1e6;background:#252d4b;
    border:1px solid #354064;border-radius:999px;padding:4px 9px;white-space:nowrap}
  .field{display:flex;flex-direction:column;gap:6px;color:var(--muted);font-size:12px;font-weight:600;flex:1}
  .setup-steps{margin:12px 0 0;padding:0;list-style:none;display:grid;gap:10px}
  .setup-steps li{display:flex;flex-direction:column;gap:3px;padding:10px 12px;border:1px solid var(--line);border-radius:10px}
  .setup-steps li.done{border-color:rgba(61,220,151,.4)}
  .fb-steps{line-height:1.7;font-size:14px;padding-left:22px}
  .fb-steps li{margin-bottom:10px}
  .fb-steps ul{margin:4px 0;padding-left:18px}
  .slot-row{margin-top:10px;gap:10px;align-items:center;font-size:14px}
  .slot-row select{min-width:0;max-width:280px;flex:0 1 auto}
  .email{font-family:ui-monospace,Consolas,monospace;font-size:13px;color:#cfe0ff}
  code.cp{cursor:pointer;background:#12162a;border:1px solid var(--line);border-radius:6px;padding:1px 6px;font-size:12.5px;color:#cfe0ff;word-break:break-all}
  code.cp:hover{border-color:var(--accent)}
  .setup-links{display:flex;flex-wrap:wrap;gap:10px;margin-top:12px}
  .quick-bar{margin-top:12px;padding:12px;border:1px solid var(--line);border-radius:10px;background:var(--panel2)}
  .quick-links{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px;align-items:center}
  .quick-links a{padding:7px 11px;border-radius:9px;background:rgba(108,140,255,.14);border:1px solid rgba(108,140,255,.35);font-size:13px;color:var(--text)}
  .quick-links a b{color:var(--accent);margin-right:4px}
  .quick-steps{margin:10px 0;padding-left:0;list-style:none;display:grid;gap:6px}
  .quick-steps li{display:flex;flex-wrap:wrap;gap:8px;align-items:baseline}
  .quick-steps a{padding:5px 10px;border-radius:9px;background:rgba(108,140,255,.14);border:1px solid rgba(108,140,255,.35);font-size:13px;color:var(--text);white-space:nowrap}
  .quick-steps a b{color:var(--accent);margin-right:4px}
  .btn-link{display:inline-block;padding:9px 14px;border-radius:10px;font-weight:600;font-size:14px;border:1px solid var(--line)}
  .btn-link.green{background:rgba(61,220,151,.15);border-color:rgba(61,220,151,.45);color:var(--ok)}
  .btn-link.ghost{color:var(--text)}
  input[type=text],input[type=password]{background:#12162a;border:1px solid var(--line);color:var(--text);padding:10px 12px;border-radius:10px;outline:none;font:inherit}
  .action-note{margin-top:12px;padding:10px 12px;border-radius:10px;background:#14192d;color:var(--muted);font-size:12px;line-height:1.45}
  .analytics-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;margin:14px 0}
  .metric{padding:14px;background:#14192d;border:1px solid var(--line);border-radius:12px}.metric .n{font-size:23px;font-weight:750}.metric .l{font-size:11px;color:var(--muted);margin-top:3px}
  .analytics-table{width:100%;border-collapse:collapse;font-size:13px}.analytics-table th,.analytics-table td{padding:9px 8px;border-bottom:1px solid var(--line);text-align:left}.analytics-table th{color:var(--muted);font-size:11px;text-transform:uppercase}
  .section-nav{position:sticky;top:85px;z-index:8;display:flex;gap:8px;overflow-x:auto;margin:0 0 18px;padding:10px;
    border:1px solid var(--line);border-radius:14px;background:rgba(15,18,32,.94);backdrop-filter:blur(10px)}
  .section-nav button{white-space:nowrap;background:transparent;color:var(--muted);border:1px solid transparent;padding:9px 14px}
  .section-nav button.active{color:#fff;border-color:#5268a5;background:linear-gradient(135deg,#283455,#202945)}
  .dash-section{display:none}.dash-section.active{display:block;animation:sectionIn .16s ease-out}
  .section-head{display:flex;justify-content:space-between;align-items:center;gap:12px;margin:4px 0 14px}
  .section-head h2{font-size:19px;color:#f1f3ff;margin:0}.section-head .muted{max-width:620px;text-align:right}
  details.advanced-card{height:auto}details.advanced-card>summary{cursor:pointer;list-style:none;font-size:16px;font-weight:700;color:#edf0ff}
  details.advanced-card>summary::-webkit-details-marker{display:none}details.advanced-card>summary:after{content:'+';float:right;color:var(--muted);font-size:20px}
  details.advanced-card[open]>summary:after{content:'−'}details.advanced-card .advanced-body{padding-top:16px;margin-top:14px;border-top:1px solid var(--line)}
  .platform-tabs{display:flex;gap:8px;margin:12px 0 16px;padding:6px;background:#12162a;border:1px solid var(--line);border-radius:12px}
  .platform-tabs button{flex:1;background:transparent;color:var(--muted);border:1px solid transparent}
  .platform-tabs button.active{background:#283455;color:#fff;border-color:#5268a5}
  .platform-panel{display:none}.platform-panel.active{display:block}.platform-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
  .guide-box{margin-top:14px;padding:12px 14px;border-radius:12px;background:#14192d;border:1px solid var(--line)}
  .conn-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px;margin:0 0 18px}.conn-card{border:1px solid var(--line);border-left:4px solid #59607a;border-radius:12px;padding:12px 14px;background:#161b2e;display:flex;flex-direction:column;gap:6px}.conn-card.ok{border-left-color:var(--ok)}.conn-card.warn{border-left-color:var(--warn)}.conn-card.bad{border-left-color:#ff6b6b}.conn-top{display:flex;justify-content:space-between;align-items:center;gap:8px}.conn-name{font-weight:700;font-size:15px}.conn-pill{font-size:12px;padding:2px 9px;border-radius:999px;background:#262d45;color:var(--muted)}.conn-card.ok .conn-pill{background:rgba(61,220,151,.16);color:var(--ok)}.conn-card.warn .conn-pill{background:rgba(245,197,107,.16);color:var(--warn)}.conn-card.bad .conn-pill{background:rgba(255,107,107,.16);color:#ff8a8a}.conn-who{font-size:13px;word-break:break-all}.conn-auto{font-size:12px;color:var(--muted);flex:1}.conn-card button{align-self:flex-start}.mode-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px;margin:12px 0}.mode-card{display:flex;gap:10px;align-items:flex-start;border:1px solid var(--line);border-radius:12px;padding:10px 12px;cursor:pointer;background:#161b2e}.mode-card:has(input:checked){border-color:#5b7cff;background:#1d2440}.mode-card input{margin-top:3px}.mode-card b{display:block}.mode-card small{color:var(--muted)}.tt-group{border:1px dashed var(--line);border-radius:12px;padding:12px;margin-top:10px}.tt-group h4{margin:0 0 8px}.targets{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 16px;padding:10px 12px;border:1px solid var(--line);border-radius:12px;background:#161b2e;font-size:13px}.tgt{padding:3px 10px;border-radius:999px;background:#262d45}.tgt.on{background:rgba(61,220,151,.14);color:var(--ok)}.tgt.off{color:var(--muted)}.guide-box summary{cursor:pointer;font-weight:700}.guide-box h4{margin:16px 0 2px;font-size:14px;color:var(--text,#e8ebff)}.guide-box code.copy{display:block;margin:4px 0 6px;padding:6px 8px;border-radius:8px;background:#0b0f1e;border:1px solid var(--line);white-space:pre-wrap;word-break:break-all;user-select:all}.guide-box kbd{padding:0 5px;border:1px solid var(--line);border-radius:4px;font-size:12px}.guide-box ol{margin:10px 0 4px;padding-left:20px;color:var(--muted);font-size:13px;line-height:1.55}
  .social-state{display:flex;gap:6px;flex-wrap:wrap;margin:7px 0}.social-state .chip.failed{color:var(--err)}.social-state .chip.submitted{color:var(--ok)}  @keyframes sectionIn{from{opacity:.45;transform:translateY(3px)}to{opacity:1;transform:none}}  @media(max-width:800px){.action-grid,.stats,.analytics-grid{grid-template-columns:1fr}.action-card.full{grid-column:auto}.channel-banner .only{margin-left:0}}
  .ch-details{margin-top:10px;display:flex;flex-direction:column;gap:5px;font-size:12.5px}
  .ch-acc{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;background:rgba(10,12,22,.55);
    border:1px solid var(--line);border-radius:10px;padding:6px 10px;width:fit-content;max-width:100%}
  .ch-dot{width:8px;height:8px;border-radius:50%;display:inline-block}.ch-dot.on{background:var(--ok)}.ch-dot.off{background:var(--err,#e55)}
  /* Wide screens: tabs in a fixed left sidebar, content uses the full width. */
  @media(min-width:901px){
    .wrap{max-width:none;padding:22px 32px 80px 276px}
    .section-nav{position:fixed;left:0;top:85px;bottom:0;width:244px;flex-direction:column;gap:4px;
      overflow-y:auto;overflow-x:hidden;margin:0;padding:18px 12px;border-width:0 1px 0 0;border-radius:0;
      background:rgba(12,15,27,.97)}
    .section-nav::before{content:"MENU";font-size:11px;letter-spacing:.12em;color:var(--muted);padding:0 14px 8px}
    .section-nav button{width:100%;text-align:left;padding:11px 14px;border-radius:10px;font-size:14.5px}
    .section-nav button:hover{background:#1a2036;color:#e8ebff}
    .section-nav .nav-sep{height:1px;background:var(--line);margin:8px 6px}
  }
  @media(max-width:900px){.section-nav .nav-sep{display:none}}
</style></head><body>
<header><div class="logo">🎬</div><div>
  <h1>Story Bot STUDIO</h1>
  <div class="sub">Multi-channel • 1203 kids topics • daily batch • retry queue • free Gemini genre topics</div>
</div><div class="pro">PRO • port 8000</div></header>
<div class="wrap">

  <div class="tabs">
    {% for c in channels %}{% set idt = idents.get(c.id, {}) %}<a class="tab chtab {{'active' if c.id==ch.id else ''}}" href="/?channel={{c.id}}">{% if idt.avatar %}<img src="{{idt.avatar}}" alt="" referrerpolicy="no-referrer">{% else %}<span class="chtab-dot">{{c.name[:1]}}</span>{% endif %}{{c.name}}{% if idt.subs is defined %}<small>{{idt.subs_text}}</small>{% endif %}</a>{% endfor %}
    <a class="tab" href="/channel-new" style="border-style:dashed">➕ New channel</a>
  </div>

  {% with msgs = get_flashed_messages(with_categories=true) %}
    {% for cat,msg in msgs %}<div class="flash {{cat}}">{{msg}}</div>{% endfor %}
  {% endwith %}

  {% set me = idents.get(ch.id, {}) %}
  <div class="ch-hero"{% if me.banner %} style="--banner:url('{{me.banner}}=w1600')"{% endif %}>
    <div class="ch-hero-in">
      {% if me.avatar %}<img class="ch-av" src="{{me.avatar}}" alt="" referrerpolicy="no-referrer">{% elif kit.logo_ref %}<img class="ch-av" src="/media?path={{kit.logo_ref|urlencode}}" alt="">{% else %}<span class="ch-av">{{ch.name[:1]}}</span>{% endif %}
      <div class="ch-info">
        <div class="muted" style="font-size:12px">Active channel</div>
        <div class="ch-name">{{me.title or ch.name}}{% if me.handle %} <a href="https://www.youtube.com/{{me.handle}}" target="_blank">{{me.handle}} ↗</a>{% endif %}</div>
        <div class="ch-stats">
          {% if me.subs is defined %}<span><b>{{me.subs_text}}</b> subscribers</span><span><b>{{me.videos_text}}</b> videos</span><span><b>{{me.views_text}}</b> views</span>{% else %}<span class="muted">Connect YouTube to show its picture and numbers</span>{% endif %}
        </div>
        <div style="margin-top:6px"><span class="chip" style="margin-left:0">{{ch.genre}}</span><span class="chip">{{'made-for-kids' if ch.made_for_kids else 'general'}}</span><span class="chip">{{ch.privacy}}</span><span class="chip">🎨 {{kit.styles.get(kit.style, kit.style)}}</span></div>
        {# Who this channel is: its Gmail, the quota project, today's uploads and the other platforms. #}
        <div class="ch-details">
          {% for a in accounts %}
          <div class="ch-acc">
            <span class="ch-dot {{ 'on' if a.connected else 'off' }}"></span>
            <b>{{a.name}}</b>{% if accounts|length > 1 %} <span class="muted">({{a.id}})</span>{% endif %}
            <span title="YouTube channel Gmail">📧 {{a.email or 'Gmail not saved'}}</span>
            <span title="Google Cloud project that pays the upload quota">☁️ {{a.project or 'no project'}}{% if a.project_email and a.project_email != a.email %} · {{a.project_email}}{% endif %}</span>
            <span title="Uploads today / daily limit">⬆️ {{a.used_today}} / {{a.limit}} today</span>
            <span>{{ 'Connected' if a.connected else 'Not connected' }}</span>
          </div>
          {% else %}<div class="ch-acc"><span class="ch-dot off"></span> No YouTube account connected</div>{% endfor %}
          <div class="ch-acc">
            <span title="Facebook Page">📘 {{ social.facebook.verified_name if social.facebook.configured and social.facebook.verified_name else 'Facebook: not connected' }}{% if social.facebook.configured and social.facebook.auto_upload %} · auto{% endif %}</span>
            <span title="TikTok">🎵 {{ ('TikTok: ' ~ (social.tiktok.verified_name or social.tiktok.zernio_username or social.tiktok.mode)) if social.tiktok.configured else 'TikTok: not connected' }}</span>
            <span title="YouTube Analytics for the SEO Expert">📈 Analytics: {{ 'connected' if studio.analytics_on else 'not connected' }}</span>
          </div>
        </div>
      </div>
      {% if kit.palette %}<div class="ch-pal">{% for hex, name in kit.palette %}<i style="background:{{hex}}" title="{{hex}} {{name}}"></i>{% endfor %}</div>{% endif %}
      <span class="only">All buttons: {{ch.name}} only</span>
    </div>
  </div>

  <div class="hint" style="margin:-8px 0 16px">Uploaded/scheduled videos automatically disappear from this dashboard after 7 days. Your YouTube videos are not deleted.</div>


  {% macro connection_cards() %}
  <div class="conn-grid">
    {# YouTube #}
    <div class="conn-card {{ 'ok' if setup.youtube else 'bad' }}">
      <div class="conn-top"><span class="conn-name">YouTube</span><span class="conn-pill">{{ '✅ Connected' if setup.youtube else '❌ Setup required' }}</span></div>
      <div class="conn-who">{% if setup.youtube %}{% set live = accounts|selectattr('connected')|list %}{{ live|length }} channel{{ '' if live|length == 1 else 's' }}: {{ live|map(attribute='name')|join(', ') }}{% else %}No YouTube channel connected{% endif %}</div>
      <div class="conn-auto">Google OAuth: {{ '✅ own project' if setup.project else '⚠️ project shared/missing' }} &middot; {% if setup.youtube %}every new video uploads automatically{% else %}uploads off{% endif %}</div>
      {% set yt_me = idents.get(ch.id, {}) if idents is defined and ch is defined else {} %}
      {% if setup.youtube and yt_me.handle %}<div class="conn-link" style="margin:4px 0 8px;font-size:13px"><a href="https://www.youtube.com/{{ yt_me.handle }}" target="_blank" rel="noopener">youtube.com/{{ yt_me.handle }} &#8599;</a></div>{% endif %}
      {% if setup.youtube and setup.project %}<button type="button" class="ghost sm" onclick="openPlatform('youtube')">Details</button>{% else %}<button type="button" class="green sm" onclick="openSetup()">Setup required →</button>{% endif %}
    </div>
    {# Facebook #}
    {% set fb_ok = social.facebook.configured and social.facebook.verified_name %}
    <div class="conn-card {{ 'ok' if fb_ok else ('warn' if social.facebook.configured else 'off') }}">
      <div class="conn-top"><span class="conn-name">Facebook Page</span><span class="conn-pill">{{ '✅ Connected' if fb_ok else ('⚠️ Needs verify' if social.facebook.configured else '❌ Not connected') }}</span></div>
      <div class="conn-who">{{ social.facebook.verified_name if fb_ok else ('Page ID saved, not verified yet' if social.facebook.configured else 'Optional') }}</div>
      {{ fb_owner_line() }}
      <div class="conn-auto">{% if fb_ok and social.facebook.auto_upload %}Auto post ON &middot; posts to: {{ social.facebook_places.get(social.facebook_place, social.facebook_place) }}{% elif fb_ok %}Auto post OFF (button only){% else %}Nothing gets posted{% endif %}</div>
      {% if social.facebook.page_id %}<div class="conn-link" style="margin:4px 0 8px;font-size:13px"><a href="https://www.facebook.com/{{ social.facebook.page_id }}" target="_blank" rel="noopener">facebook.com/{{ social.facebook.page_id }} &#8599;</a></div>{% endif %}
      <button type="button" class="{{ 'ghost' if fb_ok else 'green' }} sm" onclick="openPlatform('facebook')">{{ 'Settings' if fb_ok else 'Setup required →' }}</button>
    </div>
    {# TikTok #}
    {% set tt = social.tiktok %}
    {% set tt_ok = tt.configured and tt.verified_name %}
    <div class="conn-card {{ 'ok' if tt_ok else ('warn' if tt.configured else 'off') }}">
      <div class="conn-top"><span class="conn-name">TikTok</span><span class="conn-pill">{{ '✅ Connected' if tt_ok else ('⚠️ Needs verify' if tt.configured else '❌ Not connected') }}</span></div>
      <div class="conn-who">{{ tt.verified_name if tt_ok else ('Saved, not verified yet' if tt.configured else 'Optional') }}</div>
      <div class="conn-auto">{% if not tt_ok %}Nothing gets posted{% elif not tt.auto_upload %}Auto post OFF (button only){% elif tt.mode == 'zernio' %}Auto PUBLIC post ON (Zernio){% elif tt.mode == 'private' %}Auto: private post (you make it public){% else %}Auto: to TikTok drafts{% endif %}</div>
      {% set tt_user = (tt.zernio_username or (tt.verified_name.split(' (')[0] if tt_ok and tt.mode == 'zernio' else ''))|replace('@', '')|trim %}
      {% if tt_user %}<div class="conn-link" style="margin:4px 0 8px;font-size:13px"><a href="https://www.tiktok.com/@{{ tt_user }}" target="_blank" rel="noopener">tiktok.com/@{{ tt_user }} &#8599;</a></div>{% endif %}
      <button type="button" class="{{ 'ghost' if tt_ok else 'green' }} sm" onclick="openPlatform('tiktok')">{{ 'Settings' if tt_ok else 'Setup required →' }}</button>
    </div>
    {# GitHub #}
    {% set gh_ok = github.login and not github.warning %}
    <div class="conn-card {{ 'ok' if gh_ok else ('warn' if github.login else 'bad') }}">
      <div class="conn-top"><span class="conn-name">GitHub</span><span class="conn-pill">{{ '✅ Connected' if gh_ok else ('⚠️ Check it' if github.login else '❌ Not signed in') }}</span></div>
      {% if github.login %}
      <div class="conn-who" style="display:flex;gap:8px;align-items:center">{% if github.avatar %}<img src="{{github.avatar}}" alt="" width="28" height="28" style="border-radius:50%">{% endif %}<span><a href="{{github.url}}" target="_blank"><b>{{github.login}}</b></a>{% if github.name %} &middot; {{github.name}}{% endif %}<br><span class="email">{{ github.email or 'email not public (GitHub → Settings → Public email)' }}</span></span></div>
      {% else %}<div class="conn-who">{{ github.error or 'GitHub CLI not signed in' }}</div>{% endif %}
      <div class="conn-auto">{% if github.repo %}Repo: <a href="{{github.repo_url}}" target="_blank">{{github.repo}}</a>{% endif %}{% if github.warning %}<br><span style="color:var(--warn)">{{github.warning}}</span>{% endif %}</div>
      <form method="post" action="/github-identity/refresh"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">↻ Refresh</button></form>
    </div>
  </div>
  {% endmacro %}

  {% macro fb_owner_line() %}
    {% set fb = social.facebook %}
    {% if fb.owner_id or fb.app_name %}
    <div class="conn-auto" style="flex:0">
      {% if fb.owner_id %}👤 Facebook account: <b>{{ fb.owner_name if fb.owner_name and fb.owner_name != '-' else 'name unknown' }}</b> &middot; ID <code>{{fb.owner_id}}</code>{% endif %}
      {% if fb.app_name %}<br>🧩 Meta app: <b>{{fb.app_name}}</b>{% if fb.app_id %} &middot; ID <code>{{fb.app_id}}</code>{% endif %}{% endif %}
    </div>
    {% endif %}
  {% endmacro %}

  {% macro post_targets() %}
  {% set fb_on = social.facebook.configured and social.facebook.verified_name and social.facebook.auto_upload %}
  {% set tt_on = social.tiktok.configured and social.tiktok.verified_name and social.tiktok.auto_upload %}
  <div class="targets"><b>When "Upload &amp; post" is ticked, a new video goes here:</b>
    <span class="tgt {{ 'on' if setup.youtube else 'off' }}">{{ '✅' if setup.youtube else '❌' }} YouTube{% if setup.youtube %} ({{ (accounts|selectattr('connected')|first).name if accounts|selectattr('connected')|list else '' }}){% endif %}</span>
    <span class="tgt {{ 'on' if fb_on else 'off' }}">{{ '✅' if fb_on else '❌' }} Facebook{% if fb_on %} ({{ social.facebook.verified_name }}){% endif %}</span>
    <span class="tgt {{ 'on' if tt_on else 'off' }}">{{ '✅' if tt_on else '❌' }} TikTok{% if tt_on %} ({{ 'public' if social.tiktok.mode == 'zernio' else ('private' if social.tiktok.mode == 'private' else 'drafts') }}){% endif %}</span>
    <a href="#" onclick="showSection('connections');return false" class="hint">change</a>
  </div>
  {% endmacro %}
  <nav class="section-nav" aria-label="Dashboard sections">
    <button type="button" data-section="overview" class="active">🏠 Overview</button>
    <button type="button" data-section="connections">🔗 Connections</button>
    <button type="button" data-section="create">🎬 Create Videos</button>
    <button type="button" data-section="analytics">📊 Analytics &amp; Queue</button>
    <button type="button" data-section="library">🗂 Video Library</button>
    <button type="button" data-section="system">⚙️ System</button>
    <div class="nav-sep"></div>
    <button type="button" data-section="seo">🔎 SEO Expert</button>
    <button type="button" data-section="upcoming">📋 Upcoming Topics</button>
    <button type="button" data-section="growth">🚀 Growth</button>
    <button type="button" data-section="thumbs">🖼 Thumbnail Studio</button>
    <button type="button" data-section="rivals">🥊 Competitors</button>
    <button type="button" data-section="linkstudio">🔗 Link Studio</button>
    <div class="nav-sep"></div>
    <button type="button" data-section="guardian">🛡 Guardian</button>
    <button type="button" data-section="videoqa">✅ Video QA</button>
    <button type="button" data-section="botapi">🔑 Bot API</button>
  </nav>

  <section class="dash-section active" id="section-overview">
  <div class="section-head"><h2>{{ch.name}} Overview</h2><div class="muted">Connection, automation mode and today&rsquo;s progress</div></div>
  <div class="card brandkit" style="margin-bottom:18px">
    <div class="comp-head">
      <div><strong>Brand &amp; thumbnail style</strong>
        <div class="hint">Saved for {{ch.name}} in <code>data/brand/{{ch.id}}/</code>. The bot draws every thumbnail in this style and writes its headline from the style guide below; your examples are the look it aims for.</div></div>
      <form method="post" action="/brand/style-select" class="row" style="gap:8px">
        <input type="hidden" name="channel" value="{{ch.id}}">
        <select name="style" onchange="this.form.submit()">{% for key, label in kit.styles.items() %}<option value="{{key}}" {{'selected' if key==kit.style else ''}}>{{label}}</option>{% endfor %}</select>
      </form>
    </div>

    <div class="bk-row">
      <div class="bk-box">
        <div class="bk-label">Logo</div>
        {% if kit.logo %}<img class="bk-logo" src="/media?path={{kit.logo|urlencode}}" alt="logo"><div class="hint">✓ Drawn on every thumbnail</div>
        {% elif kit.logo_ref %}<img class="bk-logo" src="/media?path={{kit.logo_ref|urlencode}}" alt="logo"><div class="hint">Reference only. For the real logo on thumbnails upload a <b>transparent PNG</b>; until then a drawn monogram is used.</div>
        {% else %}<div class="hint">No logo yet; a drawn monogram is used.</div>{% endif %}
        <form method="post" action="/brand/upload" enctype="multipart/form-data" class="row" style="gap:6px;margin-top:6px">
          <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="kind" value="logo">
          <input type="file" name="files" accept="image/png" style="max-width:190px;font-size:12px">
          <button class="ghost sm" type="submit">Upload PNG logo</button>
        </form>
      </div>
      <div class="bk-box">
        <div class="bk-label">Colours</div>
        <div class="bk-pal">{% for hex, name in kit.palette %}<div><i style="background:{{hex}}"></i><b>{{hex}}</b><span>{{name}}</span></div>{% else %}<span class="hint">Write hex colours (#FF6A00) in the style guide.</span>{% endfor %}</div>
        {% if kit.fonts %}<div class="bk-label" style="margin-top:10px">Fonts</div>{% for f in kit.fonts %}<div class="hint">{{f}}</div>{% endfor %}{% endif %}
      </div>
    </div>

    <div class="bk-compare">
      <div class="bk-col">
        <div class="bk-col-head">
          <div class="bk-label" style="margin:0">Bot's latest samples {% if kit.samples %}<span class="hint" style="text-transform:none;letter-spacing:0">· {{kit.samples[0].mtime|localdt}}</span>{% endif %}</div>
          <form method="post" action="/brand/samples"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">↻ Make new samples</button></form>
        </div>
        <div class="bk-gallery">
          {% for s in kit.samples %}<a href="/media?path={{s.path|urlencode}}" target="_blank" class="bk-img"><img src="/media?path={{s.path|urlencode}}&v={{s.mtime}}" alt="">
            {% if s.score is not none %}<b class="bk-score {{'ok' if s.ok else 'bad'}}" title="{{ s.issues|join('; ') if s.issues else 'Matches your examples' }}">Style {{s.score}} {{'✓' if s.ok else '!'}}</b>{% endif %}
            <span>{{'Short 9:16' if s.name=='short' else 'Long 16:9'}}</span></a>{% else %}<div class="hint">No sample yet.</div>{% endfor %}
        </div>
        {% for s in kit.samples %}{% if s.issues %}<div class="hint" style="margin-top:4px;color:var(--warn)">{{'Short' if s.name=='short' else 'Long'}}: {{s.issues|join('; ')}}</div>{% endif %}{% endfor %}
      </div>
      <div class="bk-col">
        <div class="bk-col-head">
          <div class="bk-label" style="margin:0">Your examples ({{kit.examples|length}})</div>
          <form method="post" action="/brand/upload" enctype="multipart/form-data" class="row" style="gap:6px">
            <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="kind" value="example">
            <label class="ghost sm bk-pick">＋ Add examples<input type="file" name="files" accept="image/*" multiple hidden onchange="this.form.submit()"></label>
          </form>
        </div>
        <div class="bk-gallery">
          {% for e in kit.examples %}<div class="bk-img"><a href="/media?path={{e.path|urlencode}}" target="_blank"><img src="/media?path={{e.path|urlencode}}" alt=""></a>
            <form method="post" action="/brand/example-delete" onsubmit="return confirm('Remove this example?')"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="name" value="{{e.name}}"><button type="submit" title="Remove">×</button></form>
            <span>{{e.name}}</span></div>{% else %}<div class="hint">Add a few thumbnails you made by hand: the bot measures its own against them.</div>{% endfor %}
        </div>
      </div>
    </div>

    <details style="margin-top:14px"{{' open' if not kit.guide else ''}}>
      <summary class="bk-label" style="cursor:pointer">Style guide (the bot reads this for every thumbnail)</summary>
      <form method="post" action="/brand/guide" style="margin-top:8px">
        <input type="hidden" name="channel" value="{{ch.id}}">
        <textarea name="guide" rows="14" class="comp-ta" style="font-family:Consolas,monospace;font-size:12.5px">{{kit.guide}}</textarea>
        <button class="green sm" type="submit" style="margin-top:8px">Save style guide</button>
      </form>
    </details>
  </div>

  <h3 style="margin:0 0 8px">Where videos get posted</h3>
  {{ connection_cards() }}

  <div class="card" style="margin-bottom:18px">
    <form method="post" action="/approval-mode" class="row" style="justify-content:space-between">
      <input type="hidden" name="channel" value="{{ch.id}}">
      <div><strong>Preview &amp; Approval Mode</strong><div class="hint">When ON, requested uploads wait for your approval after the quality check.</div></div>
      <label class="chk"><input type="checkbox" name="enabled" {{'checked' if approval_mode else ''}} onchange="this.form.submit()"> {{'ON: review before upload' if approval_mode else 'OFF: automatic upload'}}</label>
    </form>
  </div>

  <div class="card" style="margin-bottom:18px">
    <div class="row" style="justify-content:space-between;align-items:flex-start">
      <div><strong>Thumbnail check</strong>
        <div class="hint">{% if thumb_required %}ON: no Short or long video uploads without a verified thumbnail (long 1280×720 16:9, Short 1080×1920 9:16 or 16:9, under 2 MB, not blank). Each video goes up private, gets its thumbnail, then goes public.{% else %}OFF: set REQUIRE_THUMBNAIL=true in .env to turn it on.{% endif %}</div>
        <div class="hint" style="margin-top:6px">
          {% set held = namespace(n=0, ok=0) %}{% for v in videos %}{% set tc=thumb_checks.get(v['id']) %}{% if tc and tc.ok %}{% set held.ok = held.ok + 1 %}{% elif not v['video_url'] %}{% set held.n = held.n + 1 %}{% endif %}{% endfor %}
          {% if videos %}<b>{{held.ok}}</b> verified · <b style="color:{{'var(--err)' if held.n else 'inherit'}}">{{held.n}}</b> on hold for a thumbnail. See each video's thumbnail in <a href="#" onclick="document.querySelector('[data-section=library]').click();return false">Video Library</a>.{% else %}No videos yet. Each new video will show its thumbnail, its check result and a "Remake thumbnail" button in the <b>Video Library</b> tab.{% endif %}
        </div>
      </div>
      <span class="chip">{{'ON' if thumb_required else 'OFF'}}</span>
    </div>
    <div class="row" style="justify-content:space-between;align-items:flex-start;margin-top:12px;border-top:1px solid var(--line);padding-top:10px">
      <div><strong>Daily YouTube thumbnail audit</strong>
        <div class="hint">Every GitHub run looks at each connected channel's videos of the last 7 days on YouTube (Shorts and long, also ones uploaded by hand). A video showing a YouTube frame instead of a custom thumbnail gets one set automatically.</div>
        {% set ac = thumb_audit.counts %}
        <div class="hint" style="margin-top:6px">{% if thumb_audit.last %}Last check {{thumb_audit.last|localdt}}: <b>{{ac.get('custom',0)}}</b> with thumbnail · <b>{{ac.get('fixed',0)}}</b> fixed · <b>{{ac.get('fix_waiting',0)}}</b> fixed, waiting for YouTube to show it · <b style="color:{{'var(--err)' if ac.get('missing',0) or ac.get('fix_failed',0) else 'inherit'}}">{{ac.get('missing',0) + ac.get('fix_failed',0)}}</b> still missing · {{ac.get('unknown',0)}} not public yet{% else %}Not checked yet; the next GitHub run checks it, or press the button.{% endif %}</div>
        {% for pb in thumb_audit.problems %}<div class="hint" style="color:{{'var(--err)' if pb.state in ('missing','fix_failed') else 'inherit'}}">• <a href="https://www.youtube.com/watch?v={{pb.video_id}}" target="_blank">{{pb.title[:60]}}</a>: {{pb.state.replace('_',' ')}}{% if pb.note %} ({{pb.note[:90]}}){% endif %}</div>{% endfor %}
      </div>
      <form method="post" action="/audit-thumbnails" onsubmit="this.querySelector('button').disabled=true"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">Check YouTube now</button></form>
    </div>
  </div>

  <div class="card comp" style="margin-bottom:18px">
    <div class="comp-head">
      <div><strong>Competitors</strong>
        <div class="hint">Their topics that are working right now become our next videos, written as our own: own script, pictures, thumbnail and a clearly different title. Nothing of theirs is copied.</div></div>
      <div class="row" style="gap:8px">
        {% if ch.competitors %}<form method="post" action="/competitors/refresh"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">↻ Read them now</button></form>{% endif %}
        <button class="ghost sm" type="button" onclick="document.getElementById('comp-edit').toggleAttribute('open')">✎ Edit list</button>
      </div>
    </div>

    <details id="comp-edit" {{'' if ch.competitors else 'open'}}>
      <summary class="hint" style="cursor:pointer;margin-top:8px">Competitor channels ({{ (ch.competitors or [])|length }})</summary>
      <form method="post" action="/competitors/save" style="margin-top:8px">
        <input type="hidden" name="channel" value="{{ch.id}}">
        <textarea name="urls" rows="4" class="comp-ta" placeholder="One per line: https://www.youtube.com/@channelname  or  @channelname">{{ (ch.competitors or [])|join('\n') }}</textarea>
        <button class="green sm" type="submit" style="margin-top:8px">Save competitors</button>
      </form>
    </details>

    {% if comp.channels %}
    <div class="comp-chans">
      <button type="button" class="comp-chan active" data-comp-tab="all">
        <span class="comp-av all">★</span>
        <span class="comp-meta"><b>All channels</b><small>{{comp.videos|length}} top videos</small></span>
      </button>
      {% for c in comp.channels %}
      <button type="button" class="comp-chan{{' bad' if c.error else ''}}" data-comp-tab="{{c.competitor_id or c.url}}" title="{{c.error or c.name}}">
        {% if c.avatar %}<img class="comp-av" src="{{c.avatar}}" alt="" loading="lazy" referrerpolicy="no-referrer">{% else %}<span class="comp-av">{{ (c.name or c.url)[:1]|upper }}</span>{% endif %}
        <span class="comp-meta"><b>{{c.name or c.url}}</b>
          {% if c.error %}<small style="color:var(--err)">could not read</small>
          {% else %}<small>{{c.subs_text}} subscribers</small><small>{{c.n}} videos in 30 days{% if c.best %} · best <i class="x {{'hot' if c.best >= 2 else ''}}">{{'%.1f'|format(c.best)}}×</i>{% endif %}</small>{% endif %}
        </span>
        {% if not c.error %}<a class="comp-open" href="{{c.link}}" target="_blank" title="Open on YouTube" onclick="event.stopPropagation()">↗</a>{% endif %}
      </button>
      {% endfor %}
    </div>

    <div class="comp-bar">
      <div class="seg" role="tablist">
        <button type="button" class="active" data-comp-kind="all">All</button>
        <button type="button" data-comp-kind="short">Shorts</button>
        <button type="button" data-comp-kind="long">Long</button>
      </div>
      <div class="seg">
        <button type="button" class="active" data-comp-state="all">Every video</button>
        <button type="button" data-comp-state="next">Next in line</button>
        <button type="button" data-comp-state="made">Ours made</button>
      </div>
      <span class="hint">Read {{ comp.channels[0].fetched_at|localdt if comp.channels[0].fetched_at else '—' }}</span>
    </div>

    <div class="comp-grid">
      {% for v in comp.videos %}
      <div class="comp-vid" data-comp="{{v.competitor_id}}" data-kind="{{'short' if v.short else 'long'}}" data-state="{{v.state}}">
        <a class="comp-thumb" href="https://www.youtube.com/watch?v={{v.video_id}}" target="_blank">
          <img src="{{v.thumb}}" alt="" loading="lazy" referrerpolicy="no-referrer">
          <span class="x-badge {{'hot' if v.ratio >= 2 else ('warm' if v.ratio >= 1 else 'cold')}}">{{'%.1f'|format(v.ratio)}}× usual</span>
          {% if v.short %}<span class="kind-badge">SHORT</span>{% endif %}
        </a>
        <div class="comp-body">
          <a class="comp-title" href="https://www.youtube.com/watch?v={{v.video_id}}" target="_blank">{{v.title}}</a>
          <div class="comp-by">{% if v.avatar %}<img src="{{v.avatar}}" alt="" referrerpolicy="no-referrer">{% endif %}{{v.competitor_name}}</div>
          <div class="hint">{{v.views_text}} views · {{v.age}}</div>
          <div class="ours {{v.state}}">
            {% if v.state == 'made' %}✓ Ours: {{v.our_title}}
            {% elif v.state == 'making' %}⏳ Our video on this is being made
            {% elif v.state == 'next' %}➜ Next in line for our video
            {% else %}— Below their usual, skipped{% endif %}
          </div>
        </div>
      </div>
      {% endfor %}
      <div class="comp-empty hint" style="display:none">No videos match this filter.</div>
    </div>
    <div class="comp-pager" aria-label="Pages"></div>
    {% elif ch.competitors %}
    <div class="hint" style="margin-top:10px">Not read yet. Press <b>Read them now</b>.</div>
    {% endif %}
  </div>
  <script>
  (function () {
    var root = document.querySelector('.card.comp'); if (!root) return;
    var f = {comp: 'all', kind: 'all', state: 'all'}, page = 1, PER = 8;
    function apply() {
      var match = [];
      root.querySelectorAll('.comp-vid').forEach(function (el) {
        var ok = (f.comp === 'all' || el.dataset.comp === f.comp) &&
                 (f.kind === 'all' || el.dataset.kind === f.kind) &&
                 (f.state === 'all' || el.dataset.state === f.state || (f.state === 'next' && el.dataset.state === 'making'));
        el.style.display = 'none'; if (ok) match.push(el);
      });
      var pages = Math.max(1, Math.ceil(match.length / PER));
      if (page > pages) page = pages;
      match.slice((page - 1) * PER, page * PER).forEach(function (el) { el.style.display = ''; });
      var empty = root.querySelector('.comp-empty'); if (empty) empty.style.display = match.length ? 'none' : '';
      var pager = root.querySelector('.comp-pager'), html = '';
      if (pages > 1) {
        html += '<button type="button" data-page="' + (page - 1) + '"' + (page === 1 ? ' disabled' : '') + '>‹ Prev</button>';
        for (var i = 1; i <= pages; i++) html += '<button type="button" data-page="' + i + '" class="' + (i === page ? 'active' : '') + '">' + i + '</button>';
        html += '<button type="button" data-page="' + (page + 1) + '"' + (page === pages ? ' disabled' : '') + '>Next ›</button>';
        html += '<span class="hint">' + ((page - 1) * PER + 1) + '–' + Math.min(page * PER, match.length) + ' of ' + match.length + '</span>';
      }
      pager.innerHTML = html;
      pager.querySelectorAll('[data-page]').forEach(function (b) {
        b.addEventListener('click', function () { page = +b.dataset.page; apply(); root.querySelector('.comp-bar').scrollIntoView({behavior: 'smooth', block: 'start'}); });
      });
    }
    function bind(attr, key) {
      root.querySelectorAll('[' + attr + ']').forEach(function (b) {
        b.addEventListener('click', function () {
          root.querySelectorAll('[' + attr + ']').forEach(function (x) { x.classList.remove('active'); });
          b.classList.add('active'); f[key] = b.getAttribute(attr); page = 1; apply();
        });
      });
    }
    bind('data-comp-tab', 'comp'); bind('data-comp-kind', 'kind'); bind('data-comp-state', 'state');
    apply();
  })();
  </script>

  {% if upload_pause %}
  <div class="flash error"><strong>YouTube uploads are temporarily paused.</strong> Video creation still continues and finished videos appear below; YouTube upload/retry will wait until <strong>{{upload_pause[1]|localdt}}</strong>. Reason: {{upload_pause[0]}}</div>
  {% endif %}


  <div class="card" style="margin-bottom:18px">
    <div>
      <strong>YouTube channels for {{ch.name}}</strong>
      <div class="hint">{{ch.name}} can publish to as many YouTube channels as you like. Each one gets its <b>own topics</b> — the same video is never sent to two of them, so YouTube never sees reused content.</div>
      {% if api.youtube_project.independent %}
        <div class="hint" style="color:var(--ok)"><strong>Independent YouTube API project active</strong> for {{ch.name}}.</div>
      {% else %}
        <div class="hint" style="color:#ffd27a"><strong>Google quota is shared with:</strong> {{api.youtube_project.shared_with|join(', ')}}. Give an account its own OAuth JSON below for a truly separate quota.</div>
      {% endif %}
    </div>
    <table style="width:100%;margin-top:12px;border-collapse:collapse">
      <tr style="text-align:left;color:var(--muted);font-size:13px">
        <th style="padding:6px 8px">Account</th><th style="padding:6px 8px">YouTube channel</th>
        <th style="padding:6px 8px">Channel Gmail <span class="hint">(YouTube channel)</span></th>
        <th style="padding:6px 8px">Quota Gmail <span class="hint">(Google Cloud project)</span></th>
        <th style="padding:6px 8px">Today</th><th style="padding:6px 8px">Status</th><th></th>
      </tr>
      {% for a in accounts %}
      <tr style="border-top:1px solid var(--line)">
        <td style="padding:8px"><span class="chip">{{a.id}}</span></td>
        <td style="padding:8px">{{a.name}}</td>
        <td style="padding:8px">{% if a.email %}<span class="email">{{a.email}}</span>{% elif a.connected %}<span class="hint">not saved — press Reconnect once to show it</span>{% else %}<span class="hint">—</span>{% endif %}</td>
        <td style="padding:8px">{% if a.project %}<form method="post" action="/project-email" class="row" style="gap:6px;align-items:center;flex-wrap:nowrap"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="project" value="{{a.project}}"><input name="email" type="email" value="{{a.project_email}}" placeholder="project owner's Gmail" style="width:210px;padding:4px 8px;font-size:13px"><button class="ghost sm" type="submit">Save</button></form><div class="hint" style="margin-top:3px">project: {{a.project}}</div>{% else %}<span class="hint">no OAuth JSON found</span>{% endif %}</td>
        <td style="padding:8px">{{a.used_today}} / {{a.limit}}</td>
        <td style="padding:8px">{% if a.connected %}<span style="color:var(--ok)">● Connected</span>{% else %}<span style="color:var(--warn)">● Not connected</span>{% endif %}</td>
        <td style="padding:8px"><div class="row" style="justify-content:flex-end">
          <form method="post" action="/connect"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="account" value="{{a.id}}"><button class="{{'ghost' if a.connected else 'green'}} sm" type="submit">🔗 {{'Reconnect' if a.connected else 'Connect & verify'}}</button></form>
          {% if a.connected %}<form method="post" action="/disconnect" onsubmit="return confirm('Disconnect {{a.name}}?')"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="account" value="{{a.id}}"><button class="ghost sm" type="submit">Disconnect</button></form>{% endif %}
          {% if a.id != 'main' %}<form method="post" action="/account-remove" onsubmit="return confirm('Remove {{a.id}} from {{ch.name}}?')"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="account" value="{{a.id}}"><button class="red sm" type="submit">Remove</button></form>{% endif %}
        </div></td>
      </tr>
      {% endfor %}
    </table>
    <div style="margin-top:14px;padding-top:14px;border-top:1px solid var(--line)">
      <form method="post" action="/account-add" class="row" style="align-items:center;gap:12px">
        <input type="hidden" name="channel" value="{{ch.id}}">
        <button class="green" type="submit">➕ Connect another YouTube channel</button>
        <span class="hint">One click — Google opens, you pick the channel, and it appears in the list above. No names or ids to fill in.</span>
      </form>
      <details style="margin-top:10px">
        <summary class="hint" style="cursor:pointer">Advanced: give this new channel its own upload quota</summary>
        <form method="post" action="/account-add" class="row" style="margin-top:10px;align-items:flex-end;gap:10px">
          <input type="hidden" name="channel" value="{{ch.id}}">
          <label style="flex:0 0 150px">Account id <span class="hint">(optional)</span><input name="account" placeholder="auto" pattern="[a-z0-9][a-z0-9_-]*"></label>
          <label style="flex:1 1 260px">Own OAuth JSON file <span class="hint">(from a separate Cloud project)</span><input name="client_secret" placeholder="client_secret_{{ch.id}}_ch2.json"></label>
          <button type="submit">Add &amp; connect</button>
        </form>
        <div class="hint" style="margin-top:8px">Accounts sharing one OAuth JSON also share its daily upload quota. Put the JSON file in the app folder first, then type its filename here.</div>
      </details>
    </div>
  </div>

  <div class="card" style="margin-bottom:18px">
    <form method="post" action="/youtube-project" enctype="multipart/form-data" class="row" id="own-project">
      <input type="hidden" name="channel" value="{{ch.id}}">
      <label class="field">Separate Google OAuth JSON for {{ch.name}}
        <input type="file" name="client_secret_file" accept=".json,application/json" required>
      </label>
      <button class="ghost sm" type="submit">Save Separate Project</button>
      <a href="https://console.cloud.google.com/apis/credentials" target="_blank" class="hint">Open Google Cloud credentials guide ↗</a>
    </form>
  </div>

  <div class="grid stats">
    <div class="card stat"><div class="n">{{stats.topics}}</div><div class="l">Topics</div></div>
    <div class="card stat"><div class="n">{{stats.videos}}</div><div class="l">Videos</div></div>
    <div class="card stat"><div class="n">{{stats.uploaded}}</div><div class="l">Uploaded</div></div>
    <div class="card stat"><div class="n">{{stats.today}}</div><div class="l">Today</div></div>
  </div>

  </section>
  <section class="dash-section" id="section-connections">
  <div class="section-head"><h2>Connections</h2><div class="muted">{{ch.name}}: which accounts are linked and what posts automatically</div></div>
  {{ connection_cards() }}
  <div class="hint" style="margin:-6px 0 14px">Changed a setting or login? Click <b>Send to GitHub</b> in Connections &rarr; YouTube, or the daily GitHub run will keep using the old settings.</div>
  <div class="card">
    <div class="row" style="justify-content:space-between"><div><strong>Platform settings</strong><div class="hint">Pick a platform above. These settings are for {{ch.name}} only. Keys and tokens stay on this PC and are not shown again.</div></div><span class="scope">{{ch.name}} only</span></div>
    <div class="platform-tabs">
      <button type="button" data-platform="youtube" class="active">YouTube</button>
      <button type="button" data-platform="facebook">Facebook Page</button>
      <button type="button" data-platform="tiktok">TikTok</button>
    </div>

    <div class="platform-panel active" id="platform-youtube">
      <div><strong>YouTube</strong> {% if setup.youtube %}<span class="chip" style="background:rgba(61,220,151,.18);color:var(--ok)">✅ Connected</span>{% else %}<span class="chip" style="color:#ff8a8a">❌ Setup required</span>{% endif %}</div>
      <div class="tt-group">
        <h4>Google OAuth (Cloud project)</h4>
        {% if setup.project %}<div style="color:var(--ok)">✅ {{ch.name}} has its own Google project, so its own upload quota.</div>
        {% elif api.youtube_project.shared_with %}<div style="color:var(--warn)">⚠️ Project is shared with: {{ api.youtube_project.shared_with|join(', ') }}. The quota is shared too.</div>
        {% else %}<div style="color:#ff8a8a">❌ Google OAuth JSON not added yet.</div>{% endif %}
      </div>
      <div class="tt-group">
        <h4>YouTube channels that get the videos</h4>
        {% for a in accounts %}
        <div class="row" style="justify-content:space-between;padding:6px 0;border-top:1px solid var(--line)">
          <span>{{ '✅' if a.connected else '❌' }} <b>{{a.name}}</b> <span class="chip">{{a.id}}</span></span>
          <span class="hint">{{ a.email or '' }} &middot; today {{a.used_today}} / {{a.limit}}</span>
        </div>
        {% else %}<div class="hint">No channels.</div>{% endfor %}
      </div>
      <div class="row" style="margin-top:12px">
        <a href="{{social.guides.youtube}}" target="_blank"><button class="ghost sm" type="button">YouTube API guide</button></a>
      </div>
      <div style="margin-top:14px">
  <div class="card setup-card" id="yt-setup" style="margin:0">
    <strong>Setup for {{ch.name}}</strong>
    <div class="hint">Three steps. When all three are green, GitHub makes and uploads this channel's videos every day, even with this PC off.</div>
    <form method="post" action="/channel-slot" class="row slot-row">
      <input type="hidden" name="channel" value="{{ch.id}}">
      <span>🕒 Daily video is made at</span>
      <select name="slot" onchange="this.form.submit()">
        {% for i, when, count in slot_options %}<option value="{{i}}" {{'selected' if i == slot_now else ''}}>{{when}} · {{count}} channel{{'' if count == 1 else 's'}}</option>{% endfor %}
      </select>
      <span class="hint">Up to about 7 channels fit in one time slot.</span>
    </form>
    <form method="post" action="/display-timezone" class="row slot-row">
      <input type="hidden" name="channel" value="{{ch.id}}">
      <span>🌍 Time zone</span>
      <select name="tz" onchange="this.form.submit()">
        {% for value, name in timezones.items() %}<option value="{{value}}" {{'selected' if value == timezone_now else ''}}>{{name}}</option>{% endfor %}
      </select>
      <span class="hint">Display only: all times are shown in this zone. Pick each channel's time above.</span>
    </form>
    <form method="post" action="/channel-language" class="row slot-row">
      <input type="hidden" name="channel" value="{{ch.id}}">
      <span>🗣 Video language</span>
      <select name="language" onchange="this.form.submit()">
        {% for code, name in languages.items() %}<option value="{{code}}" {{'selected' if code == (ch.language or 'en') else ''}}>{{name}}</option>{% endfor %}
      </select>
      <span class="hint">Urdu: captions and title in Roman Urdu, spoken by a Pakistani Urdu voice.</span>
    </form>
    <ol class="setup-steps">
      <li class="{{'done' if setup.project else ''}}">
        <b>{{'✅' if setup.project else '1️⃣'}} Own Google Cloud project</b>
        <span class="hint">{% if setup.project %}This channel has its own upload quota.{% elif setup.project_file %}Shares a project (and its ~6 uploads a day) with: {{api.youtube_project.shared_with|join(', ')}}. Upload the channel owner's OAuth JSON in the box below.{% else %}No OAuth JSON yet. Upload the channel owner's file in the box below.{% endif %}</span>
      </li>
      <li class="{{'done' if setup.youtube else ''}}">
        <b>{{'✅' if setup.youtube else '2️⃣'}} YouTube connected</b>
        <span class="hint">{% if setup.youtube %}Signed in{% if accounts and accounts[0].email %} with <b class="email">{{accounts[0].email}}</b>. Uploads go to the channel named in the table below.{% else %}. <span style="color:var(--warn)">Which Gmail is not known yet: this login is older than the email feature. Press <b>🔗 Reconnect</b> in the table below once (same Gmail), then <b>Send to GitHub</b>.</span>{% endif %}{% else %}Press "Connect &amp; verify" below and sign in with the Google account that owns the YouTube channel.{% endif %}</span>
      </li>
      <li class="{{'done' if setup.github else ''}}">
        <b>{{'✅' if setup.github else '3️⃣'}} Sent to GitHub</b>
        <span class="hint">{% if github.login %}Account: <b>{{github.login}}</b>{% if github.email %} (<b class="email">{{github.email}}</b>){% endif %}{% if github.repo %} &middot; repo {{github.repo}}{% endif %}.<br>{% endif %}{% if setup.github %}GitHub has every channel and login from this PC.{% else %}Something changed on this PC (a channel, login or key) that the daily run does not have yet.{% endif %}</span>
        {% if not setup.github %}<form method="post" action="/github-sync" style="margin-top:6px"><input type="hidden" name="channel" value="{{ch.id}}"><button class="green sm" type="submit">⬆ Send to GitHub</button></form>{% endif %}
      </li>
    </ol>
    <div class="quick-bar">
      <span class="hint"><b>Quick links</b> (open them in the Incognito window where the channel owner's Gmail is signed in):</span>
      <div class="row" style="margin-top:8px;gap:8px;align-items:center">
        <label class="field" style="flex:0 1 330px">Project ID of this channel's Cloud project
          <input type="text" id="project-id" placeholder="e.g. my-project-123456" value="{{setup.project_id}}" autocomplete="off" spellcheck="false"></label>
        <span class="hint" id="project-hint">{% if setup.project_id %}Read from the uploaded JSON.{% else %}Paste it after step 1 — every link below then opens straight on that project, no project picking.{% endif %}</span>
      </div>
      <ol class="quick-steps">
        {% for label, url in quick_links %}<li><a href="{{url}}" target="_blank" rel="noopener" data-url="{{url}}" data-base="{{url.split('?')[0]}}" data-first="{{'1' if loop.first else ''}}"><b>{{loop.index}}</b> {{label}} ↗</a> <span class="hint">{{quick_steps[loop.index0][2]}}</span></li>{% endfor %}
        <li><a href="#own-project"><b>{{quick_links|length + 1}}</b> Upload JSON ↓</a> <span class="hint">Choose the downloaded file → Save Separate Project → Connect &amp; verify → ⬆ Send to GitHub.</span></li>
      </ol>
      <button type="button" class="ghost sm" id="copy-links">📋 Copy all links</button>
      <div class="hint" style="margin-top:10px"><b>For “Branding links”</b> (click to copy): {% for name, value in branding %}{{name}} <code class="cp" title="Click to copy">{{value}}</code>{{ ' · ' if not loop.last else '' }}{% endfor %}</div>
    </div>
    <div class="setup-links">
      <a class="btn-link green" href="/guide?channel={{ch.id}}">📘 Quick guide with screenshots</a>
      <a class="btn-link ghost" href="/guide?channel={{ch.id}}&mode=full">Full guide (client does part 1)</a>
    </div>
    <script>
    (function () {
      // Project ID box: rewrites links 2+ to open on that project, remembered per channel.
      var box = document.getElementById('project-id'), key = 'project-id:{{ch.id}}';
      if (box) {
        try { if (!box.value) box.value = localStorage.getItem(key) || ''; } catch (e) {}
        var apply = function () {
          var id = box.value.trim().replace(/[^a-z0-9-]/gi, '');
          document.querySelectorAll('.quick-steps a[data-base]').forEach(function (a) {
            var url = a.dataset.first || !id ? a.dataset.base : a.dataset.base + '?project=' + id;
            a.href = url; a.dataset.url = url;
          });
          try { localStorage.setItem(key, id); } catch (e) {}
        };
        box.addEventListener('input', apply); apply();
      }
    })();
    (function () {
      var b = document.getElementById('copy-links'); if (!b) return;
      b.addEventListener('click', function () {
        var text = Array.prototype.map.call(document.querySelectorAll('.quick-steps a[data-url]'), function (a, i) {
          return (i + 1) + '. ' + a.textContent.replace(/^\s*\d+\s*/, '').replace(' ↗', '') + ': ' + a.dataset.url;
        }).join('\n');
        var done = function () { b.textContent = '✅ Copied'; setTimeout(function () { b.textContent = '📋 Copy all links'; }, 1500); };
        if (navigator.clipboard) navigator.clipboard.writeText(text).then(done); else done();
      });
    })();
  if (!window.__cpBound) {
    window.__cpBound = true;
    document.addEventListener('click', function (e) {
      var c = e.target.closest ? e.target.closest('code.cp') : null;
      if (!c) return;
      if (!c.dataset.copy) c.dataset.copy = c.textContent.trim();
      var v = c.dataset.copy;
      var shown = function () {
        c.textContent = '✅ copied';
        clearTimeout(c.__cpTimer);
        c.__cpTimer = setTimeout(function () { c.textContent = v; }, 1200);
      };
      var fallback = function () {
        var box = document.createElement('textarea');
        box.value = v; box.setAttribute('readonly', ''); box.style.position = 'fixed'; box.style.opacity = '0';
        document.body.appendChild(box); box.select();
        try { document.execCommand('copy'); shown(); } catch (err) { window.prompt('Copy this:', v); }
        document.body.removeChild(box);
      };
      if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(v).then(shown, fallback);
      else fallback();
    });
  }
    </script>
    {% if factory %}
    <details style="margin-top:10px"><summary class="hint" style="cursor:pointer">Channel plan{% if ch.topic %}: "{{ch.topic}}"{% endif %}</summary>
      <div class="hint" style="margin-top:6px"><b>Look:</b> {{ {'stock':'real video clips','cartoon':'animated cartoon pictures','still':'AI pictures'}.get(ch.visuals, ch.visuals) }} &middot; <b>Voice:</b> {{ch.voice}} &middot; <b>Tone:</b> {{ch.tone}}</div>
      {% if ch.ideas %}<div class="hint"><b>First video ideas (one a day):</b> {{ch.ideas|join(' · ')}}</div>{% endif %}
      <form method="post" action="/channel-delete" onsubmit="return confirm('Delete {{ch.name}} from this bot? Its YouTube channel and videos are not touched.')" style="margin-top:8px"><input type="hidden" name="channel" value="{{ch.id}}"><button class="red sm" type="submit">Delete this channel</button></form>
    </details>
    {% endif %}
  </div>
      </div>
    </div>

    <div class="platform-panel" id="platform-facebook">
      <div class="row" style="justify-content:space-between"><div><strong>Facebook Page</strong> {% if social.facebook.configured and social.facebook.verified_name %}<span class="chip" style="background:rgba(61,220,151,.18);color:var(--ok);border-color:rgba(61,220,151,.5)">✅ Connected: {{social.facebook.verified_name}}</span>{% if social.facebook.auto_upload %} <span class="chip" style="color:var(--ok)">auto-publish ON</span>{% else %} <span class="chip">auto-publish off</span>{% endif %}{% elif social.facebook.configured %}<span class="chip" style="color:var(--warn)">⚠ Saved, not connected yet: click Save &amp; Connect</span>{% else %}<span class="chip">setup required</span>{% endif %}<div class="hint">Shorts publish as Page Reels; long videos publish as Page videos.</div>{{ fb_owner_line() }}</div><a href="{{social.guides.facebook_app}}" target="_blank"><button class="ghost sm" type="button">Create Meta App</button></a></div>
      <form method="post" action="/social-settings" style="margin-top:14px">
        <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="platform" value="facebook">
        <div class="platform-grid">
          <label class="field">Facebook Page ID<input type="text" name="page_id" value="{{social.facebook.page_id}}" placeholder="numbers only, e.g. 123456789012345" autocomplete="off" inputmode="numeric" pattern="[0-9]+" title="The Page ID is a number"></label>
          <label class="field">Page Access Token<input type="password" name="page_access_token" autocomplete="new-password" placeholder="{{'Saved - leave blank to keep it' if social.facebook.configured else 'Paste Page Access Token'}}"></label>
        </div>
        <div class="row" style="margin-top:12px"><label class="field" style="flex:0 1 300px">Facebook video language<select name="fb_language"><option value="same" {{'selected' if social.facebook.language == 'same' else ''}}>Same as YouTube</option><option value="ur" {{'selected' if social.facebook.language == 'ur' else ''}}>Urdu (Roman Urdu, Urdu voice)</option><option value="en" {{'selected' if social.facebook.language == 'en' else ''}}>English</option></select><span class="hint">Different from YouTube: the bot also renders a copy in this language, over the same pictures, and posts that one.</span></label>
          <label class="field" style="flex:0 1 300px">Facebook posting runs from<select name="fb_place">{% for value, label in social.facebook_places.items() %}<option value="{{value}}" {{'selected' if social.facebook_place == value else ''}}>{{label}}</option>{% endfor %}</select><span class="hint">One place only, for every Page: posting from both made Facebook lock the account. After changing it, press Send to GitHub so the daily run knows.</span></label><label class="chk"><input type="checkbox" name="auto_upload" {{'checked' if social.facebook.auto_upload else ''}}> Automatically publish new videos</label><label class="chk"><input type="checkbox" name="daily_post" {{'checked' if social.facebook.daily_post else ''}}> Also post one picture a day</label><button class="green sm" type="submit">Save &amp; Connect</button></div>
      </form>
      <form method="post" action="/facebook-user-token" class="row" style="margin-top:12px;align-items:flex-end;gap:10px;padding:12px;border:1px dashed var(--line);border-radius:10px">
        <input type="hidden" name="channel" value="{{ch.id}}">
        <label class="field" style="flex:1 1 320px">⚡ Paste a Facebook token (Graph API Explorer, step 5)
          <input type="password" name="user_token" autocomplete="new-password" placeholder="EAA… token"></label>
        <label class="field" style="flex:0 1 220px">Page ID (only if asked)
          <input type="text" name="page_id" value="" placeholder="leave blank" inputmode="numeric"></label>
        <button class="green sm" type="submit">Connect this channel</button>
        <button class="ghost sm" type="submit" name="all_channels" value="1">Connect ALL channels</button>
        <span class="hint" style="flex-basis:100%">The bot finds the Page itself: the Page with the channel's name (like "Legendra Scope"). It saves its ID and a Page token that never expires, then verifies it. <b>Connect ALL channels</b>: one token links every channel to the Page with its name.</span>
      </form>
      <details class="guide-box" {{'open' if not social.facebook.verified_name else ''}}><summary>📘 Facebook setup guide with direct links (one time per Page, ~10 minutes)</summary>
        <div class="hint" style="margin:8px 0">Sign in to Facebook as an <b>admin of the Page</b>. Click a grey value to copy it. Meta renames menus now and then; pick the closest one.</div>
        <ol class="fb-steps">
          <li><b>Create the app:</b> <a href="https://developers.facebook.com/apps/creation/" target="_blank">Create app ↗</a> → app name (e.g. the Page's name) and your email → <b>Next</b>.
            <br>Use cases: click <b>Content management</b> on the left → tick only <b>“Manage everything on your Page”</b> → <b>Next</b>. <span class="hint">Do not tick ads, Threads or anything else.</span>
            <br>Business: <b>“I don't want to connect a business portfolio yet”</b> → <b>Next</b> → <b>Next</b> → <b>Create app</b>.</li>
          <li><b>Permissions:</b> on the app's Dashboard → <b>“Customize the Manage everything on your Page use case”</b> → <b>Add</b> next to <code class="cp">pages_show_list</code> <code class="cp">pages_read_engagement</code> <code class="cp">pages_manage_posts</code> (and <code class="cp">publish_video</code> if listed).</li>
          <li><b>App settings → Basic</b> (left menu), then <b>Save changes</b>:
            <ul>
              <li>App domains: <code class="cp">{{branding[3][1]}}</code></li>
              <li>Privacy policy URL: <code class="cp">{{branding[1][1]}}</code></li>
              <li>Terms of Service URL: <code class="cp">{{branding[2][1]}}</code></li>
              <li>User data deletion: “Data deletion instructions URL” → <code class="cp">{{branding[1][1]}}</code></li>
              <li>Category: <b>Business and pages</b></li>
              <li>App icon: <a href="/guide/app-icon.png">⬇ download a ready 1024×1024 icon</a></li>
            </ul>
            <span class="hint">“Something went wrong” on Save: fill the data deletion link, save the links first and the icon separately, or try an Incognito window (extensions can break Meta's form).</span></li>
          <li><b>Do not press Publish.</b> Meta asks for a Business verification there. The app stays in Development mode, which can post to your own Page; check visibility with the test in step 7.</li>
          <li><b>Get a token:</b> <a href="https://developers.facebook.com/tools/explorer/" target="_blank">Graph API Explorer ↗</a> → Meta App: your app → <b>Permissions</b> tab → <b>Add a Permission</b>: the three from step 2 → <b>Generate Access Token</b> → tick the <b>Page</b> → Continue → copy the token with 📋.
            <br><span class="hint">“No configurations available” is fine; use the Permissions tab. For a token that never expires, first paste it in the <a href="https://developers.facebook.com/tools/debug/accesstoken/" target="_blank">Access Token Debugger ↗</a> → Debug → <b>Extend Access Token</b>, and use the long one.</span></li>
          <li><b>Here:</b> paste it in <b>⚡ Fast way</b> above → <b>Get Page token &amp; verify</b>. The badge turns <b>✅ Connected: Page name</b>.</li>
          <li><b>Test, then switch on:</b> Video Library → <b>Share Facebook</b> on one video → open the Page in an Incognito window, logged out. Visible? Tick <b>Automatically publish new videos</b> → <b>Save Facebook Settings</b> → <b>⬆ Send to GitHub</b> on the setup card. Each new video then goes to the Page too (Shorts as Reels, long videos as Page videos).</li>
        </ol>
        <div class="hint">Token stopped working (Facebook password changed, Page role removed)? Repeat steps 5–6. Never send a token in a chat or a screenshot. Reference: <a href="{{social.guides.facebook}}" target="_blank">Reels publishing API ↗</a></div>
      </details>
    </div>

    <div class="platform-panel" id="platform-tiktok">
      <div><strong>TikTok</strong> {% if social.tiktok.verified_name %}<span class="chip" style="background:rgba(61,220,151,.18);color:var(--ok)">Connected: {{social.tiktok.verified_name}}</span>{% elif social.tiktok.configured %}<span class="chip" style="color:var(--warn)">Saved, not connected yet</span>{% else %}<span class="chip">Not set up</span>{% endif %}
        <div class="hint">Pick a method first. Only that method's settings show below.</div></div>
      <form method="post" action="/social-settings" style="margin-top:6px">
        <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="platform" value="tiktok">
        <input type="hidden" name="privacy" value="{{social.tiktok.privacy}}">
        <div class="mode-cards">
          <label class="mode-card"><input type="radio" name="mode" value="zernio" {{'checked' if social.tiktok.mode=='zernio' else ''}}><span><b>Auto PUBLIC post (Zernio)</b><small>Recommended. Every video goes public automatically, no clicks. Free (2 accounts).</small></span></label>
          <label class="mode-card"><input type="radio" name="mode" value="draft" {{'checked' if social.tiktok.mode in ('draft','direct') else ''}}><span><b>TikTok drafts</b><small>Uses your own TikTok developer app. The video lands in your phone inbox; you post it.</small></span></label>
          <label class="mode-card"><input type="radio" name="mode" value="private" {{'checked' if social.tiktok.mode=='private' else ''}}><span><b>Private post</b><small>Uses your own app, "Only me". You make it public in TikTok Studio. Needs an app audit.</small></span></label>
        </div>

        <div class="tt-group" data-tt-for="zernio">
          <h4>Zernio settings</h4>
          <div class="platform-grid">
            <label class="field">Zernio API key<input type="password" name="zernio_api_key" autocomplete="new-password" placeholder="{{'Saved - leave blank to keep it' if social.tiktok.zernio else 'sk_... (zernio.com > API Keys)'}}"></label>
            <label class="field">This channel's TikTok username<input type="text" name="zernio_username" value="{{social.tiktok.zernio_username}}" placeholder="e.g. trendnerve.global"></label>
          </div>
          <div class="hint">One Zernio account serves all channels. Connect each channel's TikTok in that same Zernio account and enter its username here. <a href="https://zernio.com" target="_blank">zernio.com</a></div>
        </div>

        <div class="tt-group" data-tt-for="draft private">
          <h4>Your own TikTok developer app</h4>
          <div class="platform-grid">
            <label class="field">Client Key<input type="text" name="client_key" value="{{social.tiktok.client_key}}" placeholder="developers.tiktok.com > app > Credentials"></label>
            <label class="field">Client Secret<input type="password" name="client_secret" autocomplete="new-password" placeholder="Saved - leave blank to keep it"></label>
          </div>
          <details style="margin-top:8px"><summary class="hint" style="cursor:pointer">Want to paste tokens yourself? (Not needed: use "Login with TikTok" below)</summary>
            <div class="platform-grid" style="margin-top:8px">
              <label class="field">Access Token<input type="password" name="access_token" autocomplete="new-password" placeholder="{{'Saved' if social.tiktok.configured else 'Optional'}}"></label>
              <label class="field">Refresh Token<input type="password" name="refresh_token" autocomplete="new-password" placeholder="Optional"></label>
            </div>
          </details>
        </div>

        <div class="row" style="margin-top:12px"><label class="chk"><input type="checkbox" name="auto_upload" {{'checked' if social.tiktok.auto_upload else ''}}> Send every new video to TikTok automatically</label><button class="green sm" type="submit">Save &amp; Connect</button></div>
      </form>
      <div class="row" style="margin-top:10px">
        <form method="post" action="/tiktok-login" data-tt-for="draft private"><input type="hidden" name="channel" value="{{ch.id}}"><button class="green sm" type="submit">Login with TikTok</button></form>
      </div>
      <script>
      (function(){
        var panel=document.getElementById('platform-tiktok');
        function sync(){
          var picked=(panel.querySelector('input[name=mode]:checked')||{}).value||'zernio';
          panel.querySelectorAll('[data-tt-for]').forEach(function(el){
            el.style.display=el.getAttribute('data-tt-for').split(' ').indexOf(picked)>=0?'':'none';
          });
        }
        panel.querySelectorAll('input[name=mode]').forEach(function(r){r.addEventListener('change',sync)});
        sync();
      })();
      </script>
      {% if social.tiktok.mode == 'zernio' %}
      <div class="guide-box" style="margin-top:12px">
        <div class="row" style="justify-content:space-between;align-items:center">
          <strong>TikTok auto PUBLIC post: {{ 'ON' if social.tiktok.auto_upload else 'OFF (tick the box)' }}{% if social.tiktok.verified_name %} &middot; {{ social.tiktok.verified_name }}{% endif %}</strong>
          <button class="ghost sm" type="button" onclick="checkTikTokPosts('{{ch.id}}')">Check latest TikTok posts</button>
        </div>
        <div id="tiktok-recent" class="hint" style="margin-top:8px">Click the button to get the status of the latest posts from Zernio (including posts made on GitHub). If you see <strong>failed</strong>, read "When the system can stop" below.</div>
      </div>
      <script>
      function checkTikTokPosts(channel){
        var box=document.getElementById('tiktok-recent'); box.textContent='Asking Zernio...';
        fetch('/tiktok-recent?channel='+encodeURIComponent(channel)).then(function(r){return r.json()}).then(function(d){
          if(!d.ok){box.innerHTML='<span style="color:#ff8a8a">No reply from Zernio: </span>'; box.appendChild(document.createTextNode(d.error)); return;}
          if(!d.posts.length){box.textContent='No TikTok posts yet.'; return;}
          var t=document.createElement('table'); t.style.width='100%'; t.style.fontSize='13px';
          d.posts.forEach(function(p){
            var tr=t.insertRow(), a=tr.insertCell(), b=tr.insertCell(), c=tr.insertCell();
            a.textContent=p.time?new Date(p.time).toLocaleString([], {day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit'}):'';
            b.textContent=p.status; b.style.color=p.status==='published'?'#5be39a':(p.status==='failed'?'#ff8a8a':'#f5c56b');
            if(p.url){var l=document.createElement('a'); l.href=p.url; l.target='_blank'; l.textContent=p.title; c.appendChild(l);} else {c.textContent=p.title;}
            if(p.error){var e=document.createElement('div'); e.style.color='#ff8a8a'; e.textContent=p.error; c.appendChild(e);}
          });
          box.innerHTML=''; box.appendChild(t);
        }).catch(function(e){box.textContent='Error: '+e;});
      }
      </script>
      {% endif %}
      <details class="guide-box"{{' open' if not social.tiktok.configured else ''}}><summary>Full guide to connect TikTok (~30 minutes the first time; with URLs and copy-paste text)</summary>
        <p class="hint" style="margin-top:8px">Remember the order: <strong>connect with Sandbox &rarr; record a demo video &rarr; submit for Production</strong>. The Production form will not even save without a demo video, and the review takes a few days. Sandbox has no review, so drafts start working today.</p>

        <h4>A. Create the app</h4><ol>
        <li><a href="https://developers.tiktok.com/apps/" target="_blank">developers.tiktok.com/apps</a> &rarr; <strong>Connect an app</strong> (or open your existing app). Ownership: Individual.</li>
        <li><strong>App icon:</strong> 1024&times;1024 PNG. If the channel has no logo, any clean icon works.</li>
        <li><strong>Category:</strong> Entertainment.</li>
        <li><strong>Description</strong> (up to 120 characters):<code class="copy">Posts my own daily {{ch.genre or 'short'}} videos to my TikTok account as drafts, so I can review them before posting.</code></li>
        <li><strong>Terms of Service URL:</strong><code class="copy">{{tiktok_site}}terms.html</code><strong>Privacy Policy URL:</strong><code class="copy">{{tiktok_site}}privacy.html</code></li>
        <li><strong>Platforms:</strong> only &#9745; <strong>Desktop</strong>. <strong>Web/Desktop URL</strong> takes the website link, not the redirect:<code class="copy">{{tiktok_site}}</code></li>
        </ol>

        <h4>B. If you see "This URL is not verified"</h4><ol>
        <li>Top right: <strong>URL properties</strong> &rarr; <strong>Verify properties</strong> &rarr; type <strong>URL prefix</strong> (not Domain) &rarr; URL: <code>{{tiktok_site}}</code></li>
        <li>Download TikTok's <code>tiktok&hellip;.txt</code> file. <strong>Do not click Verify yet.</strong></li>
        <li><strong>Upload that file here</strong>. The bot sends it to the website itself (2&ndash;4 minutes). As soon as "Live: &hellip;" shows in Jobs, click <strong>Verify</strong> in TikTok:
          <form method="post" action="/site-file" enctype="multipart/form-data" class="row" style="margin:8px 0;gap:10px;align-items:center">
            <input type="hidden" name="channel" value="{{ch.id}}">
            <input type="file" name="site_file" accept=".txt,.html" required>
            <button class="green sm" type="submit">Upload &amp; put on website</button>
          </form>
          {% set present = site_extra_files() %}{% if present %}<span class="hint">Already on the website: {% for f in present %}<a href="{{tiktok_site}}{{f}}" target="_blank">{{f}}</a>{{ ', ' if not loop.last else '' }}{% endfor %}</span>{% endif %}
        </li>
        <li>Verification is separate for each app and each mode (Production / Sandbox). Switch between "for Production" / "for Sandbox" in the URL properties dropdown to check both. Once the file is on the website, you only need to click Verify later.</li>
        </ol>

        <h4>C. Products and Scopes</h4><ol>
        <li><strong>Add products</strong> &rarr; first <strong>Login Kit</strong>, then <strong>Content Posting API</strong>. Do not add Share Kit, Webhooks or Data Portability.</li>
        <li><strong>Login Kit &rarr; Redirect URI &rarr; Desktop*</strong> tab (not the Web tab), exactly this, including the final <code>/</code>:<code class="copy">{{tiktok_redirect_uri}}</code></li>
        <li>In Content Posting API keep <strong>Direct Post off</strong>. <strong>Verify domains</strong> is not needed; the bot sends the video file itself.</li>
        <li><strong>Scopes</strong>: only <code>user.info.basic</code> and <code>video.upload</code>. TikTok adds extra scopes like <code>user.info.profile</code> and <code>video.list</code> by itself; remove them with <strong>(&minus;)</strong>, or the review takes longer.</li>
        </ol>

        <h4>D. Sandbox (to connect today)</h4><ol>
        <li>At the top, <strong>Sandbox</strong> tab &rarr; <strong>Create sandbox</strong>. Fill in A (icon, category, description, links, Desktop) and C again in the Sandbox too.</li>
        <li><strong>Sandbox settings &rarr; Target Users &rarr; Add account</strong> &rarr; the channel's TikTok account. Login does not work without this.</li>
        <li>Click the red <strong>Apply changes</strong> at the top until "Saved" appears. If it says "Unsaved changes", nothing was saved.</li>
        </ol>

        <h4>E. Connect to the bot</h4><ol>
        <li>In the Sandbox <strong>Credentials</strong>, use the eye icon to copy the <strong>Client key</strong> and <strong>Client secret</strong> (sandbox and production keys are different).</li>
        <li>Paste the Client Key / Client Secret above, leave Access/Refresh Token blank &rarr; <strong>Save TikTok Settings</strong>.</li>
        <li><strong>Login with TikTok</strong> &rarr; log in with the channel's TikTok account &rarr; <strong>Authorize</strong>. "TikTok connected to: &hellip;" shows above. The login lasts ~1 year; the bot renews the daily token itself.</li>
        <li><strong>Automatically send new videos to drafts</strong> tick &rarr; Save. Test: click <strong>Send TikTok</strong> on any video in Video Library, then TikTok app &rarr; Inbox / Profile &rarr; Drafts.</li>
        <li><strong>GitHub makes the daily videos</strong>, so after connecting you must send this login to GitHub:<code class="copy">.venv\Scripts\python.exe scripts\setup_github_actions.py</code>Run this command again whenever you log in to TikTok again or change keys.</li>
        </ol>

        <h4>F. Production review (public app)</h4><ol>
        <li><strong>Demo video</strong> (MP4, under 50MB): record the screen with <kbd>Win</kbd>+<kbd>Alt</kbd>+<kbd>R</kbd>. Show: this dashboard &rarr; TikTok panel &rarr; Login with TikTok &rarr; authorize &rarr; "connected" &rarr; Send TikTok &rarr; the draft on the phone. Do not use an old YouTube video; that gets the app rejected.</li>
        <li>In <strong>"Explain how each product and scope works"</strong>:<code class="copy">This is a personal desktop tool that I run on my own computer to publish the short videos I create for my own TikTok account.
Login Kit (user.info.basic): I sign in with my own TikTok account so the tool can show which account is connected.
Content Posting API (video.upload): the tool sends my finished videos to my TikTok inbox as drafts. I then open the TikTok app, review each draft, and post it myself. Nothing is posted automatically and no other users' data is collected.</code></li>
        <li><strong>Submit for review</strong>. Once approved, paste the production Client Key/Secret here, do <strong>Login with TikTok</strong> again, and run the command from E-5.</li>
        </ol>

        <h4>G. PUBLIC auto post with no clicks (Zernio, free)</h4><ol>
        <li>TikTok does not let your own app post publicly without a human click on every post. Zernio's app is audited by TikTok, so it can post publicly straight through the API. First 2 accounts free, unlimited posts, no card needed.</li>
        <li><a href="https://zernio.com" target="_blank">zernio.com</a> &rarr; create a free account &rarr; <strong>Accounts / Connect</strong> &rarr; <strong>TikTok</strong> &rarr; log in with the channel's TikTok account and allow.</li>
        <li>Zernio dashboard &rarr; <strong>API Keys</strong> &rarr; <strong>Create key</strong> &rarr; copy the <code>sk_&hellip;</code> key (it is shown only once).</li>
        <li>Paste it in <strong>Zernio API key</strong> above, <strong>Posting mode</strong> = "Auto PUBLIC post via Zernio", tick the auto box &rarr; <strong>Save TikTok Settings</strong> &rarr; <strong>Verify TikTok</strong> (you should see "&hellip; (via Zernio)").</li>
        <li>Send to GitHub:<code class="copy">.venv\Scripts\python.exe scripts\setup_github_actions.py</code>Now every new video also goes public on TikTok automatically, along with YouTube, with an "AI-generated" label.</li>
        <li><strong>For another channel:</strong> do not make a new Zernio account. Connect that channel's TikTok in the same Zernio, then in that channel's TikTok panel enter the <em>same</em> API key and its <strong>Zernio TikTok username</strong>. The free plan covers only the first 2 social accounts in all of Zernio; the third one costs money.</li>
                <li>Remember: news goes public without review. If a video is wrong, delete it in TikTok Studio &rarr; Posts.</li>
        </ol>

        <h4>H. What happens every day (Zernio mode)</h4><ol>
        <li>GitHub runs 4 times a day (morning ~7:30, afternoon ~1:30, evening ~7:30, night ~1:30 Pakistan time). Each run makes the channel's video.</li>
        <li>As soon as a video is made and passes the quality check, it is <strong>scheduled</strong> on TikTok: if it has a set public time on YouTube, TikTok uses <strong>the same time</strong>; otherwise 3 hours after the last TikTok post. Several videos from one run do not go public at once. The YouTube quota does not block TikTok.</li>
        <li>Caption: the video title + the channel's hashtags. The "AI-generated" label is added on TikTok automatically. Long (5 minute) videos go to TikTok too.</li>
        <li>To see the status, use <strong>Check latest TikTok posts</strong> above: <span style="color:#5be39a">published</span> = live (click the title to open TikTok), <span style="color:#f5c56b">pending/publishing</span> = in progress, <span style="color:#ff8a8a">failed</span> = see the list below.</li>
        </ol>

        <h4>I. When the system can stop, and what to do</h4><ol>
        <li><strong>TikTok loses its link to Zernio</strong> (TikTok password changed, "Disconnect" was clicked, or TikTok ended the login): zernio.com &rarr; Connections &rarr; TikTok &rarr; Connect again. Nothing changes in the bot.</li>
        <li><strong>Zernio API key deleted/changed</strong>: put the new key in the box above &rarr; Save &rarr; Verify &rarr; run the GitHub command (E-5). Without this, GitHub keeps failing with the old key.</li>
        <li><strong>A third social account</strong> added to Zernio: free covers only 2 accounts; after that it costs money.</li>
        <li><strong>TikTok's limit</strong>: one account can post up to ~15 times a day. 2&ndash;3 videos a day is far below that.</li>
        <li><strong>Zernio is busy</strong>: free accounts without a card can sometimes be delayed when TikTok is busy. If a post stays "pending", check again a bit later.</li>
        <li><strong>The video is not posted at all</strong> if: the quality check fails, it is a duplicate, approval mode is on, or the "Automatically send" box is unticked. This is on purpose.</li>
        <li><strong>TikTok removes a post itself</strong> (community guidelines, war/politics news): a notice comes to the TikTok app inbox. The bot does not know about it.</li>
        <li><strong>The GitHub run does not run at all</strong> (GitHub down, or an old secret): repo &rarr; Actions &rarr; Daily videos shows a red mark. Whenever any key or login changes, always run the E-5 command.</li>
        <li><strong>Wrong news</strong>: it now goes public without review. If you spot it, delete it in TikTok Studio &rarr; Posts, and in YouTube Studio too.</li>
        </ol>

        <h4>Problems and fixes</h4><ol>
        <li><strong>redirect_uri</strong> error: the URI in the Login Kit Desktop tab does not match the one above letter for letter.</li>
        <li><strong>scope</strong> error: <code>video.upload</code> is missing from Scopes, or the changes were not applied.</li>
        <li>The login page rejects the account: that account is not in the Sandbox Target Users.</li>
        <li>"Please correct all errors before you save": a required box is empty (a page refresh often clears Description/Links), or there is no demo video for production.</li>
        <li>Official docs: <a href="{{social.guides.tiktok}}" target="_blank">Content Posting API</a> &middot; <a href="https://developers.tiktok.com/doc/login-kit-desktop" target="_blank">Login Kit (Desktop)</a></li>
        </ol>
      </details>
    </div>
  </div>
  </section>

  <section class="dash-section" id="section-analytics">
  <div class="section-head"><h2>Analytics &amp; Queue</h2><div class="muted">Performance report and upcoming publish schedule</div></div>

  <div class="row" style="justify-content:space-between;margin-top:22px">
    <h2 style="margin:0">YouTube Analytics: Last 28 Days</h2>
    {% if analytics.connected %}
    <form method="post" action="/analytics-refresh"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">Refresh Analytics</button></form>
    {% endif %}
  </div>
  <div class="card" style="margin-top:12px">
    {% if not analytics.connected %}
      <strong>Analytics is not connected for {{ch.name}}.</strong>
      <div class="hint">This uses a separate read-only permission and does not change the upload connection.</div>
      <form method="post" action="/analytics-connect" style="margin-top:12px"><input type="hidden" name="channel" value="{{ch.id}}"><button class="green" type="submit">Connect Analytics</button></form>
    {% elif not analytics.data %}
      <strong>Analytics permission is connected.</strong>
      <div class="hint">Enable the YouTube Analytics API in Google Cloud once, wait a few minutes, then click Refresh Analytics.</div>
      <a href="https://console.cloud.google.com/apis/library/youtubeanalytics.googleapis.com" target="_blank"><button class="green" type="button" style="margin-top:12px">Enable YouTube Analytics API</button></a>
    {% else %}
      {% set a=analytics.data %}{% set m=a.summary %}
      <div class="row" style="justify-content:space-between"><div class="muted">{{a.start_date}} to {{a.end_date}}{% if analytics.stale %} ? cached report needs refresh{% endif %}</div></div>
      <div class="analytics-grid">
        <div class="metric"><div class="n">{{m.get('views',0)|int}}</div><div class="l">Views</div></div>
        <div class="metric"><div class="n">{{m.get('estimatedMinutesWatched',0)|round(0)|int}}</div><div class="l">Minutes watched</div></div>
        <div class="metric"><div class="n">{{m.get('averageViewDuration',0)|round(1)}}s</div><div class="l">Average view duration</div></div>
        <div class="metric"><div class="n">{{m.get('averageViewPercentage',0)|round(1)}}%</div><div class="l">Average viewed</div></div>
        <div class="metric"><div class="n">+{{m.get('subscribersGained',0)|int}}</div><div class="l">Subscribers gained</div></div>
      </div>
      {% if a.content_types %}
      <h2 style="margin-top:12px">Shorts vs Long</h2>
      <table class="analytics-table"><tr><th>Type</th><th>Views</th><th>Watch minutes</th><th>Avg duration</th><th>Avg viewed</th></tr>
      {% for row in a.content_types %}<tr><td>{{row.creatorContentType}}</td><td>{{row.views|int}}</td><td>{{row.estimatedMinutesWatched|round(0)|int}}</td><td>{{row.averageViewDuration|round(1)}}s</td><td>{{row.averageViewPercentage|round(1)}}%</td></tr>{% endfor %}</table>
      {% endif %}
      <h2 style="margin-top:16px">Top Videos</h2>
      {% if a.top_videos %}<table class="analytics-table"><tr><th>Video</th><th>Views</th><th>Watch minutes</th><th>Avg duration</th><th>Subscribers</th></tr>
      {% for row in a.top_videos %}<tr><td><a href="https://youtu.be/{{row.video}}" target="_blank">{{row.title}}</a></td><td>{{row.views|int}}</td><td>{{row.estimatedMinutesWatched|round(0)|int}}</td><td>{{row.averageViewDuration|round(1)}}s</td><td>+{{row.subscribersGained|int}}</td></tr>{% endfor %}</table>{% else %}<div class="muted">No analytics rows returned for this period.</div>{% endif %}
    {% endif %}
  </div>

  <div class="row" style="justify-content:space-between;margin-top:22px"><h2 style="margin:0">Content Calendar &amp; Queue</h2><span class="chip">{{ch.name}} only</span></div>
  <div class="card" style="margin-top:12px">
    {% if calendar %}<table class="analytics-table"><tr><th>Publish time (UTC)</th><th>Type</th><th>Video</th><th>Status</th></tr>
    {% for row in calendar %}<tr><td>{{row.publish_at[:16].replace('T',' ')}}</td><td>{{row.content_type}}</td><td>{{row.title}}</td><td>{{row.status}}</td></tr>{% endfor %}</table>
    {% else %}<div class="muted">No scheduled videos in this channel queue yet.</div>{% endif %}
  </div>

  </section>
  <section class="dash-section" id="section-create">
  <div class="section-head"><h2>Create Videos</h2><div class="muted">Every action below applies to {{ch.name}} only</div></div>
  {{ post_targets() }}

  <div class="card" style="margin-bottom:16px;border-left:4px solid var(--ok)">
    <div class="row" style="justify-content:space-between">
      <div><strong>Direct YouTube Upload</strong><div class="hint">Videos upload to YouTube as soon as they are rendered — there is no waiting queue. YouTube then releases each one publicly at its own scheduled time.</div><div class="hint"><strong>{{ch.name}} upload budget today:</strong> {{channel_uploads_today}} / {{channel_upload_limit}} for this channel.{% if upload_queue.count %} <strong>{{upload_queue.count}}</strong> video(s) waiting for the next quota day.{% endif %}</div>{% if upload_pause %}<div class="hint" style="color:#ffd27a"><strong>Waiting for YouTube quota:</strong> resumes {{upload_pause[1]|localdt}}. Video creation remains active.</div>{% endif %}</div>
    </div>
  </div>

  <div class="workspace-title">Create videos for {{ch.name}}</div>
  <div class="action-grid">
    <div class="card action-card">
      <div class="action-head"><h2>Short Videos</h2><span class="scope">{{ch.name}} only</span></div>
      <form method="post" action="/generate">
        <input type="hidden" name="channel" value="{{ch.id}}">
        <label class="field">Choose topic
          <select name="topic" required style="max-width:none;width:100%">
            <option value="" disabled selected>Select from {{stats.topics}} topics...</option>
            {% for k,t in topics %}<option value="{{k}}">{{t}}</option>{% endfor %}
          </select>
        </label>
        <div class="row" style="margin-top:12px">
          <label class="chk"><input type="checkbox" name="upload" checked title="Uploads to YouTube, and to Facebook/TikTok too if auto is ON in Connections"> Upload &amp; post</label>
          <button type="submit">Create One Short</button>
        </div>
      </form>
      <div class="row" style="margin-top:14px">
        <form method="post" action="/daily">
          <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="upload" value="on">
          <button class="pink" type="submit">Daily Shorts ({{ch.topics_per_day}})</button>
        </form>
        <form method="post" action="/batch" class="row">
          <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="upload" value="on">
          <input type="number" name="count" value="3" min="1" max="50" style="width:70px">
          <button class="ghost" type="submit">Create Batch</button>
        </form>
        <form method="post" action="/retry">
          <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="content_type" value="short"><button class="ghost" type="submit">Retry Shorts</button>
        </form>
      </div>
      {% if not ch.builtin %}
      <div class="row" style="margin-top:14px;padding-top:14px;border-top:1px solid var(--line)">
        <form method="post" action="/gen-topics" class="row">
          <input type="hidden" name="channel" value="{{ch.id}}">
          <input type="number" name="count" value="10" min="1" max="30" style="width:70px" title="topics">
          <input type="hidden" name="scenes" value="5"><button class="ghost" type="submit">Add Short Topics</button>
        </form>
      </div>
      {% endif %}
      <div class="action-note">Creates vertical Shorts for {{ch.name}} only. Finished videos upload to YouTube straight away.</div>
    </div>

    <div class="card action-card long">
      <div class="action-head"><h2>Long Videos (~5 min)</h2><span class="scope">{{ch.name}} only</span></div>

      <form method="post" action="/long-topic">
        <input type="hidden" name="channel" value="{{ch.id}}">
        <label class="field">Choose topic
          <select name="topic" required style="max-width:none;width:100%">
            <option value="" disabled selected>Select from {{stats.topics}} topics...</option>
            {% for key,title in topics %}<option value="{{key}}">{{title}}</option>{% endfor %}
          </select>
        </label>
        <div class="row" style="margin-top:12px">
          <label class="chk"><input type="checkbox" name="upload" checked title="Uploads to YouTube, and to Facebook/TikTok too if auto is ON in Connections"> Upload &amp; post</label>
          <button class="pink" type="submit">Create One Long</button>
        </div>
      </form>

      <div class="row" style="margin-top:14px">
        <form method="post" action="/long-auto" class="row">
          <input type="hidden" name="channel" value="{{ch.id}}">
          <label class="chk"><input type="checkbox" name="upload" checked title="Uploads to YouTube, and to Facebook/TikTok too if auto is ON in Connections"> Upload &amp; post</label>
          <button class="green" type="submit">Auto Long</button>
        </form>
        <form method="post" action="/long-batch" class="row">
          <input type="hidden" name="channel" value="{{ch.id}}">
          <input type="number" name="count" value="2" min="1" max="20" style="width:70px" title="long videos">
          <label class="chk"><input type="checkbox" name="upload" checked title="Uploads to YouTube, and to Facebook/TikTok too if auto is ON in Connections"> Upload &amp; post</label>
          <button class="ghost" type="submit">Create Batch</button>
        </form>
        <form method="post" action="/retry">
          <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="content_type" value="long">
          <button class="ghost" type="submit">Retry Long</button>
        </form>
      </div>

      <div style="margin:16px 0;border-top:1px solid var(--line)"></div>
      <form method="post" action="/long-custom">
        <input type="hidden" name="channel" value="{{ch.id}}">
        <label class="field">New long-video topic
          <input type="text" name="prompt" placeholder="e.g. A complete story about a brave little lion" required>
        </label>
        <div class="row" style="margin-top:12px">
          <label class="chk"><input type="checkbox" name="upload" checked title="Uploads to YouTube, and to Facebook/TikTok too if auto is ON in Connections"> Upload &amp; post</label>
          <button class="pink" type="submit">Create From My Topic</button>
        </div>
      </form>
      <div class="action-note">Create as many long videos as needed for {{ch.name}}. <b>Upload &amp; post</b> off = the video stays in the dashboard only; on = right after it is made it goes to YouTube, and to Facebook/TikTok too if their auto is ON in Connections.</div>
    </div>

    <details class="card action-card buffer full advanced-card">
      <summary>Offline Buffer <span class="scope">{{ch.name}} only</span></summary><div class="advanced-body">
      <form method="post" action="/offline-buffer" onsubmit="return confirm('Prepare this offline buffer for {{ch.name}} only? Keep the PC online until it finishes.')">
        <input type="hidden" name="channel" value="{{ch.id}}">
        <div class="row">
          <label class="field" style="max-width:130px">Days offline (1-14)
            <input type="number" name="days" value="3" min="1" max="14">
          </label>
          <label class="field">Video type
            <select name="content_mode" style="max-width:none;width:100%">
              <option value="both" selected>Shorts + Long videos</option>
              <option value="long">Long videos only</option>
              <option value="short">Shorts only</option>
            </select>
          </label>
        </div>
        <label class="field" style="margin-top:12px">Optional content guideline
          <input type="text" name="guideline" placeholder="e.g. Focus on animal stories and do not repeat topics">
        </label>
        <button class="green" type="submit" style="margin-top:12px">Prepare {{ch.name}} Offline Buffer</button>
      </form>
      <div class="action-note">Only {{ch.name}} videos are prepared. Keep this PC online until the job finishes; afterward YouTube publishes the private queue automatically every 3 hours.</div>
      </div>
    </details>

    <details class="card action-card custom full advanced-card">
      <summary>Custom Short <span class="scope">{{ch.name}} only</span></summary><div class="advanced-body">
      <form method="post" action="/custom" class="row">
        <input type="hidden" name="channel" value="{{ch.id}}">
        <input type="text" name="prompt" placeholder="Type your short-video idea..." required style="flex:1;min-width:260px">
        <select name="scenes" style="max-width:200px" title="Length: each scene is one sentence (~6-7 seconds)"><option value="5">~30 sec (5 scenes)</option><option value="6" selected>~40 sec (6 scenes)</option><option value="8">~1 min (8 scenes)</option><option value="12">~1.5 min (12 scenes)</option></select>
        <label class="chk" title="Uploads to YouTube, and to Facebook/TikTok too if auto is ON in Connections"><input type="checkbox" name="upload" checked> Upload &amp; post</label>
        <button type="submit">Create Custom Short</button>
      </form>
      </div>
    </details>
  </div>

  <div class="row" style="justify-content:space-between;margin-top:18px">
    <h2 style="margin:0">Live Creation Status</h2>
    <span class="scope">{{ch.name}} only</span>
  </div>
  <div class="card jobs-box" data-job-scope="{{ch.id}}" style="margin-top:12px">
    <div class="muted jobs-empty">No creation jobs yet.</div>
  </div>

  </section>
  <section class="dash-section" id="section-system">
  <div class="section-head"><h2>System &amp; Storage</h2><div class="muted">Images, API limits, backup and background jobs</div></div>
  <div class="card" style="margin-bottom:18px">
    <div class="row" style="justify-content:space-between;gap:12px">
      <div><strong>📱 Phone notifications (Telegram)</strong>
        <span class="chip">{{ '✅ connected' if phone.ready else '❌ not connected' }}</span>
        <div class="hint">Every upload, every video held or flagged for review by Video QA (with Approve / Reject buttons), and autopilot changes go to your phone. Send /status in Telegram to get today's status.</div></div>
    </div>
    <ol class="hint" style="margin:10px 0 6px 18px;line-height:1.8">
      <li>In Telegram, open <a href="https://t.me/BotFather" target="_blank">@BotFather</a> → <b>/newbot</b> → give it a name → paste the token you get here.</li>
      <li>Open your new bot from the link BotFather gives you and click <b>Start</b>.</li>
      <li>Click <b>Connect &amp; test</b>: a test message arrives on your phone.</li>
      <li>Click <b>Send to GitHub</b> so the daily GitHub runs also send messages and read your Approve replies.</li>
    </ol>
    <form method="post" action="/phone/token" class="row" style="gap:8px">
      <input type="hidden" name="channel" value="{{ch.id}}">
      <input type="password" name="token" placeholder="{{ 'Token saved - paste a new one to replace' if phone.token else 'Bot token from @BotFather' }}" style="flex:1;min-width:260px" required>
      <button class="ghost sm" type="submit">Save token</button>
    </form>
    <div class="row" style="gap:8px;margin-top:8px">
      <form method="post" action="/phone/connect"><input type="hidden" name="channel" value="{{ch.id}}"><button class="green sm" type="submit" {{ '' if phone.token else 'disabled' }}>Connect &amp; test</button></form>
      <form method="post" action="/phone/to-github" onsubmit="return confirm('Send the Telegram settings (with the other private files) to GitHub?')"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit" {{ '' if phone.ready else 'disabled' }}>Send to GitHub</button></form>
    </div>
  </div>
  <div class="card" style="margin-bottom:18px">
    <form method="post" action="/automation" class="row" style="justify-content:space-between;align-items:center;gap:12px">
      <input type="hidden" name="channel" value="{{ch.id}}">
      <div><strong>This PC's automation: {% if automation_on %}<span style="color:var(--ok)">ON</span>{% else %}<span style="color:var(--warn)">OFF</span>{% endif %}</strong>
        <div class="hint">ON: while this dashboard is open it makes any of today's missing videos and uploads them. OFF: only the daily GitHub run does that; every button here still works. Keep it OFF while GitHub runs the channels, or both upload and share the same quota.</div></div>
      <input type="hidden" name="on" value="{{'0' if automation_on else '1'}}">
      <button class="{{'ghost' if automation_on else 'green'}} sm" type="submit">{{'Switch OFF' if automation_on else 'Switch ON'}}</button>
    </form>
  </div>

  {% if assets %}
  <h2>🖼 Asset Coverage</h2>
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <div>Images ready: <strong>{{assets.existing}}</strong> / {{assets.total}} &nbsp; Missing: <strong style="color:var(--warn)">{{assets.missing}}</strong></div>
    </div>
    <div class="bar"><i style="width:{{ (100*assets.existing/assets.total)|round(0,'floor') if assets.total else 0 }}%"></i></div>
    <div class="row" style="margin-top:8px">
      <form method="post" action="/asset-missing" class="row"><input type="hidden" name="channel" value="{{ch.id}}"><input type="number" name="count" value="10" min="1" max="50" style="width:76px"><button class="ghost sm" type="submit">Generate missing (AI/free)</button></form>
      <form method="post" action="/asset-upgrade" class="row"><input type="hidden" name="channel" value="{{ch.id}}"><input type="number" name="count" value="30" min="1" max="200" style="width:76px"><button class="green sm" type="submit">⬆ Upgrade low-quality images</button></form>
    </div>
  </div>
  {% endif %}

  <h2>API &amp; Quota Center</h2>
  <div class="card">
    <div class="row">
      <span class="chip">YouTube: {{'paused' if api.youtube_pause else 'ready'}}</span>
      <span class="chip">Gemini: {{'ready' if api.gemini else 'not configured'}}</span>
      <span class="chip">OpenAI: {{'ready' if api.openai else 'not configured'}}</span>
      <span class="chip">Pollinations: {{'ready' if api.pollinations else 'off'}}</span>
      <span class="chip">Openverse: ready</span><span class="chip">Wikimedia: ready</span><span class="chip">Notifications: {{'ready' if api.notifications else 'optional setup'}}</span>
    </div>
    <div class="hint" style="margin-top:12px">Paid OpenAI images today: <strong>{{api.openai_images_used}} / {{api.openai_images_limit}}</strong>. When OpenAI billing/quota is unavailable, the next free source is selected automatically.</div>
    <div class="row" style="margin-top:10px"><strong>Image fallback order:</strong><span class="chip">1. OpenAI</span><span class="chip">2. Openverse (free)</span><span class="chip">3. Wikimedia (free)</span><span class="chip">Kids cartoon fallback: Pollinations</span></div>
    <div class="card" style="margin-top:12px;padding:14px">
      <div class="row" style="justify-content:space-between"><div><strong>Free AI images</strong> <span class="chip">{{'key connected' if api.pollinations_key else 'limited without key'}}</span><div class="hint">Add a free Pollinations key to reduce anonymous HTTP 429 errors. No text-board placeholder is used when a real image cannot be found.</div></div><a href="https://enter.pollinations.ai" target="_blank"><button class="ghost sm" type="button">Get Free Key</button></a></div>
      <form method="post" action="/pollinations-key" class="row" style="margin-top:10px"><input type="hidden" name="channel" value="{{ch.id}}"><input type="password" name="api_key" placeholder="{{'Key saved - paste a new key to replace' if api.pollinations_key else 'Paste pk_ or sk_ key'}}" style="flex:1;min-width:240px"><button class="green sm" type="submit">Save Image Key</button></form>
    </div>
    <div class="card" style="margin-top:12px;padding:14px">
      <div class="row" style="justify-content:space-between">
        <div><strong>Thumbnails</strong>
          <span class="chip">{{'custom thumbnails ON' if api.thumbnails_allowed else 'blocked by YouTube'}}</span>
          <span class="chip" title="REQUIRE_THUMBNAIL in .env">{{'no upload without a verified thumbnail' if thumb_required else 'thumbnail check OFF'}}</span>
          <span class="chip">{{'Pexels connected (free)' if api.pexels_key else 'Pexels key not set'}}</span>
          <div class="hint">Every new video gets its own 16:9 thumbnail about its topic, with the title on it. Free Pexels stock photos are used first, then AI.
          {% if not api.thumbnails_allowed %}YouTube refused custom thumbnails for {{ch.name}} — verify that channel at <a href="https://youtube.com/verify" target="_blank">youtube.com/verify</a>, then press "Thumbnails Are Verified".{% endif %}</div>
        </div>
      </div>
      <div class="row" style="margin-top:10px">
        <form method="post" action="/fix-thumbnails"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="limit" value="10"><button class="green sm" type="submit">🖼 Fix Thumbnails On YouTube (10)</button></form>
        {% if not api.thumbnails_allowed %}<form method="post" action="/enable-thumbnails"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">✅ Thumbnails Are Verified</button></form>{% endif %}
        <a href="https://www.pexels.com/api/" target="_blank"><button class="ghost sm" type="button">Get Free Pexels Key</button></a>
      </div>
      <form method="post" action="/pexels-key" class="row" style="margin-top:10px"><input type="hidden" name="channel" value="{{ch.id}}"><input type="password" name="api_key" placeholder="{{'Key saved - paste a new key to replace' if api.pexels_key else 'Paste your free Pexels API key'}}" style="flex:1;min-width:240px"><button class="green sm" type="submit">Save Pexels Key</button></form>
    </div>
    {% if api.youtube_pause %}<div class="hint">YouTube retry after: {{api.youtube_pause[1]}}</div>{% endif %}
  </div>

  <h2>💾 Storage (keep the app small)</h2>
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <div class="muted">Local: <strong>runs {{storage.runs_mb}} MB</strong> + <strong>assets {{storage.assets_mb}} MB</strong>
        &nbsp;•&nbsp; Google Drive: {% if storage.drive %}<span style="color:var(--ok)">● connected</span>{% else %}<span style="color:var(--warn)">● not connected</span>{% endif %}</div>
      <div class="row">
        <form method="post" action="/drive-connect"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">🔗 Connect Google Drive</button></form>
        <form method="post" action="/drive-backup" onsubmit="return confirm('Upload local videos to Drive and delete the local copies?')"><input type="hidden" name="channel" value="{{ch.id}}"><button class="green sm" type="submit">☁ Backup videos to Drive &amp; free space</button></form>
      </div>
    </div>
    <div class="hint">Final videos move to your Drive folder and the local copies are removed, so the app stays small. Connect Drive once first.</div>
  </div>

  <h2>⚙️ Jobs</h2>
  <div class="card jobs-box" data-job-scope="all"><div class="muted jobs-empty">No jobs yet.</div></div>

  </section>
  <style>
    .st-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px}
    .st-card{background:#141a2e;border:1px solid var(--line);border-radius:12px;padding:12px}
    .st-row{display:flex;gap:12px;align-items:center;padding:10px 0;border-top:1px solid var(--line)}
    .st-row img{border-radius:6px;flex:0 0 auto}
    .st-badge{display:inline-block;font-size:12px;padding:3px 9px;border-radius:999px;background:#1d2440;white-space:nowrap}
    .st-badge.weak,.st-badge.frame,.st-badge.wrong,.st-badge.worse{background:#3a1515;color:#ff9b9b}
    .st-badge.shelf_frame,.st-badge.measuring{background:#3a2f12;color:var(--warn)}
    .st-badge.good,.st-badge.better,.st-badge.ok{background:#123a1f;color:var(--ok)}
    .st-big{font-size:42px;font-weight:800;line-height:1}
    .st-steps{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px;margin-top:12px}
    .st-step{background:#101527;border:1px solid var(--line);border-radius:10px;padding:10px 12px}
    .st-step b{display:block;margin-bottom:4px}
    details.st-more>summary{cursor:pointer;color:var(--muted);margin-top:10px}
  </style>

  {# ============================================================ SEO EXPERT #}
  <section class="dash-section" id="section-seo">
  <div class="section-head"><h2>SEO Expert</h2><div class="muted">Which videos are weak and what to change, in one click</div></div>

  <div class="card" style="margin-bottom:14px">
    <div class="row" style="justify-content:space-between;align-items:flex-start;gap:16px">
      <div class="row" style="gap:16px;align-items:center">
        {% set a = studio.audit.result if studio.audit else {} %}
        <div class="st-big" style="color:{{ 'var(--ok)' if (a.score or 0) >= 70 else 'var(--warn)' }}">{{ a.score or '–' }}<span class="muted" style="font-size:15px">/100</span></div>
        <div><b>Channel SEO score</b>
          <div class="hint">{% if studio.audit %}{{studio.audit.created_at[:10]}} · {{ a.videos_seen }} videos · {{ 'with Analytics' if (a.data_used or {}).analytics else 'without Analytics' }}{% if a.scorecard %} · measured on every upload's title, description and tags{% if a.ai_score %} (AI opinion: {{a.ai_score}}){% endif %}{% endif %}{% else %}No audit yet{% endif %}</div></div>
      </div>
      <div class="row" style="gap:8px">
        <form method="post" action="/studio/seo-audit"><input type="hidden" name="channel" value="{{ch.id}}"><button class="green sm" type="submit">{{ 'Audit again' if studio.audit else 'Run audit' }}</button></form>
        <form method="post" action="/studio/autopilot-run"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">🤖 Run autopilot now</button></form>
        {% if not studio.analytics_on %}<form method="post" action="/analytics-connect"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">Connect Analytics</button></form>{% endif %}
      </div>
    </div>
    {% if a.applied and a.applied.applied %}
    <div style="margin-top:14px"><b>🤖 Applied by the SEO Expert</b> <span class="hint">These settings changed by themselves and every new video uses them. Change one yourself and yours wins.</span></div>
    <ul style="margin:6px 0 0 18px">{% for line in a.applied.applied %}<li>{{line}}</li>{% endfor %}</ul>
    {% if a.applied.advice %}<div class="hint" style="margin-top:6px">Only advice (no setting can do these): {{ a.applied.advice|length }} point(s) below.</div>{% endif %}
    {% endif %}
    {% if a.profile %}{% set pr = a.profile %}
    <div style="margin-top:14px"><b>📺 Channel page updated by the SEO Expert</b> <span class="hint">About text, channel tags, country, language and the trailer for new visitors, from this audit. The name, picture, email and password are never touched.</span></div>
    {% if pr.error %}<div style="color:var(--err);font-size:13px;margin-top:4px">Not updated: {{pr.error}}</div>
    {% elif pr.changed %}<ul style="margin:6px 0 0 18px;font-size:13px">{% for k in pr.changed %}<li><b>{{ {'description':'About text','keywords':'Channel tags','country':'Country','defaultLanguage':'Language','unsubscribedTrailer':'Trailer for new visitors'}.get(k, k) }}</b>: {% if k == 'unsubscribedTrailer' %}<a href="https://youtu.be/{{pr.new[k]}}" target="_blank">{{pr.new[k]}}</a>{% else %}{{ pr.new[k][:300] }}{% if pr.new[k]|length > 300 %}...{% endif %}{% endif %}
      {% if pr.old[k] %}<details style="display:inline"><summary class="hint" style="display:inline">before</summary><div class="muted">{{ pr.old[k][:600] }}</div></details>{% endif %}</li>{% endfor %}</ul>
    <form method="post" action="/seo/profile-restore" style="margin-top:6px" onsubmit="return confirm('Put the channel page back as it was before this change?')"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">↩ Restore the previous channel page</button></form>
    {% else %}<div class="hint">{{ pr.note or pr.skipped or 'No change needed.' }}</div>{% endif %}
    {% endif %}
    {% if a.scorecard and a.scorecard.points_lost %}{% set sc = a.scorecard %}
    <div style="margin-top:14px"><b>📏 Where the points were lost</b> <span class="hint">Rules, not opinion: the same upload always gets the same score. Fix these and the score goes up.</span></div>
    <table style="width:100%;border-collapse:collapse;margin:6px 0;font-size:13px">{% for p in sc.points_lost[:8] %}<tr style="border-top:1px solid var(--line)"><td>{{p.meaning}}</td><td class="muted" style="width:120px">{{p.videos}} of {{sc.videos_checked}} videos</td><td style="width:70px;color:var(--warn)">-{{p.avg_points}}</td></tr>{% endfor %}</table>
    {% if sc.unsupported_keywords %}<div class="hint">Channel keywords no recent video is about (removed by the audit): {{ sc.unsupported_keywords|join(', ') }}</div>{% endif %}
    <details class="st-more"><summary>Every upload's score</summary>
      <table style="width:100%;border-collapse:collapse;font-size:13px">{% for v in sc.videos %}<tr style="border-top:1px solid var(--line);vertical-align:top"><td style="width:46px"><b style="color:{{ 'var(--ok)' if v.score >= 80 else 'var(--warn)' }}">{{v.score}}</b></td><td><a href="https://youtu.be/{{v.id}}" target="_blank">{{v.title[:70]}}</a><div class="hint">{{v.views}} views · {{v.age_days}} days{% if v.outlier %} · {{v.outlier}}x the median of same-age uploads{% endif %}</div>{% for f in v.fails %}<div class="muted">• {{f.check.replace('_',' ')}}: {{f.detail[:120]}}</div>{% endfor %}</td></tr>{% endfor %}</table>
    </details>
    {% if a.fix_drafts %}<div class="hint" style="margin-top:6px">✍️ Rewrite drafts ready for {{ a.fix_drafts|length }} weakest upload(s){% for d in a.fix_drafts %}: <b>{{d.title[:40]}}</b> {{d.before}}→{{d.after or '?'}}{% endfor %}. Open each one in the video SEO tool below and press Apply only if you agree; nothing changes on YouTube by itself.</div>{% endif %}
    {% endif %}
    {% if a.problems %}
    <div style="margin-top:14px"><b>3 things to do now</b></div>
    <div class="st-steps">{% for p in a.problems[:3] %}
      <div class="st-step"><b>{{loop.index}}. {{p.issue}}</b><div>{{p.fix}}</div></div>{% endfor %}</div>
    {% endif %}
    {% if a.topics %}
    <div style="margin-top:14px"><b>Next topics</b> <span class="hint">🤖 Every day the SEO Expert adds one of these to "Next videos line" by itself (Competitors tab); the audit runs weekly by itself. You can also add one with the button.</span></div>
    <div class="st-steps">{% for t in a.topics[:6] %}
      <form method="post" action="/queue/add" class="st-step">
        <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="source" value="seo"><input type="hidden" name="topic" value="{{t.title}}"><input type="hidden" name="hook" value="{{t.hook}}"><input type="hidden" name="anchor" value="seo">
        <b>{{t.title}}</b><div class="hint">{{t.hook}}</div>
        <button class="ghost sm" type="submit" style="margin-top:6px">➕ Add to next videos line</button>
      </form>{% endfor %}</div>
    {% endif %}
    {% if a %}
    <details class="st-more"><summary>Full report (all problems, keywords, formulas, data used)</summary>
      <p>{{a.summary}}</p>
      {% if a.problems %}<table style="width:100%;border-collapse:collapse;margin:6px 0 12px">{% for p in a.problems %}<tr style="border-top:1px solid var(--line);vertical-align:top"><td style="width:28%"><b>{{p.issue}}</b></td><td class="muted" style="width:36%">{{p.why}}</td><td>{{p.fix}}</td></tr>{% endfor %}</table>{% endif %}
      {% if a.keywords %}<b>Keywords</b><div class="row" style="gap:6px;margin:6px 0 12px;flex-wrap:wrap">{% for k in a.keywords %}<span class="chip" title="{{k.intent}}">{{k.term}}</span>{% endfor %}</div>{% endif %}
      {% if a.title_formulas %}<b>Title formulas</b><ul>{% for f in a.title_formulas %}<li>{{f}}</li>{% endfor %}</ul>{% endif %}
      {% set du = a.data_used or {} %}{% if du.search_terms %}<b>People came by searching:</b> {% for t in du.search_terms %}<span class="chip">{{t[0]}} · {{t[1]}}</span> {% endfor %}{% endif %}
    </details>{% endif %}
  </div>


  <div class="card" style="margin-bottom:14px" id="seo-log">
    <div class="row" style="justify-content:space-between;gap:12px"><div><b>🤖 What the SEO Expert did</b>
      <div class="hint">Record from {{seo_log.source}}{% if seo_log.fetched %} · {{seo_log.fetched}}{% endif %}. 7 days after each change, views/day before and after are measured.</div></div>
      <div class="row" style="gap:6px;flex-wrap:wrap">
        <span class="st-badge better">⬆ better {{seo_log.better or 0}}</span><span class="st-badge">= same {{seo_log.same or 0}}</span>
        <span class="st-badge weak">⬇ worse {{seo_log.worse or 0}}</span><span class="st-badge measuring">⏳ measuring {{seo_log.waiting or 0}}</span></div></div>
    {% for d in seo_log.days %}
    <div style="margin-top:12px"><b>{{d.day}}</b></div>
    {% for it in d['items'] %}
    <div class="st-row" style="align-items:flex-start">
      {% if it.video_id and it.kind in ('seo','thumbnail','cleanup') %}<a href="https://www.youtube.com/watch?v={{it.video_id}}" target="_blank"><img src="https://i.ytimg.com/vi/{{it.video_id}}/mqdefault.jpg" width="96" height="54" loading="lazy" style="border-radius:6px"></a>{% else %}<span style="font-size:22px;width:96px;text-align:center">{{it.icon}}</span>{% endif %}
      <div style="flex:1;min-width:0"><b>{{it.icon}} {{it.label}}</b>
        {% if it.kind == 'seo' and it.change %}<div style="font-size:13px"><span class="muted"><s>{{it.change.old_title}}</s></span><br>➜ <b>{{it.change.new_title}}</b></div>
          <div class="hint">Changed: {{it.change.fields.replace(',', ', ')}} · at that time {{it.change.views_at_apply}} views, {{ '%.2f'|format(it.change.before_per_day or 0) }}/day</div>
          {% if it.change.result %}<div style="font-size:12px;color:{{ 'var(--ok)' if it.change.result == 'better' else ('var(--warn)' if it.change.result == 'worse' else 'inherit') }}">After 7 days: {{ '%.2f'|format(it.change.after_per_day or 0) }}/day · {{ {'better':'⬆ better','worse':'⬇ worse','same':'= same'}.get(it.change.result, it.change.result) }}</div>{% else %}<div class="hint">⏳ Result 7 days after {{ it.at[:10] }}</div>{% endif %}
        {% else %}<div style="font-size:13px">{{it.title}}</div><div class="hint">{{it.result}}</div>{% endif %}
      </div>
      <span class="muted" style="font-size:12px">{{it.at[11:16]}} UTC</span>
    </div>{% endfor %}
    {% else %}<div class="muted" style="margin-top:8px">Nothing recorded yet (if the GitHub status is still loading, check again in a moment).</div>{% endfor %}
  </div>
  <div class="card" style="margin-bottom:14px">
    <div class="row" style="justify-content:space-between"><b>Videos ({{studio.rows|length}})</b>
      <form method="post" action="/studio/load-videos"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="anchor" value="seo"><button class="ghost sm" type="submit">↻</button></form></div>
    {% if studio.error %}<div class="hint" style="color:var(--warn)">{{studio.error}}</div>{% endif %}
    {% for v in studio.rows %}
    <div class="st-row">
      <img src="https://i.ytimg.com/vi/{{v.id}}/mqdefault.jpg" width="112" height="63" loading="lazy">
      <div style="flex:1;min-width:0"><a href="https://www.youtube.com/watch?v={{v.id}}" target="_blank" style="color:inherit"><b>{{v.title}}</b></a>
        <div class="muted" style="font-size:12px">{{ 'Short' if v.short else 'Long' }} · {{v.views}} views · {{v.pace}}/day · {{v.age}} days old</div></div>
      <span class="st-badge {{v.state}}">{{v.state_label}}</span>
      <div class="row" style="gap:6px">
        <a href="/?channel={{ch.id}}&vid={{v.id}}#seo"><button class="ghost sm" type="button">View</button></a>
        {% if v.state == 'weak' %}<span class="hint" style="font-size:12px">🤖 Autopilot will fix it</span>{% endif %}
        {% if v.privacy == 'public' and v.state != 'measuring' %}<form method="post" action="/studio/seo-auto" onsubmit="return confirm('Apply a new title, tags and description on YouTube now?')" title="No need to wait: optimize now"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="vid" value="{{v.id}}"><button class="ghost sm" type="submit" style="font-size:11px;padding:3px 8px">now</button></form>{% endif %}
      </div>
    </div>{% else %}<div class="muted">Videos did not load.</div>{% endfor %}
  </div>

  {% if studio.selected %}{% set v = studio.selected %}
  <div class="card" style="margin-bottom:14px" id="seo-detail">
    <form method="post" action="/studio/seo-video" class="row" style="justify-content:space-between">
      <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="vid" value="{{v.id}}">
      <div><b>{{v.title}}</b><div class="muted">To review and pick yourself first, use this</div></div>
      <button class="ghost sm" type="submit">{{ 'Write again' if studio.seo_video else 'Write suggestions' }}</button>
    </form>
    {% if studio.seo_video %}{% set r = studio.seo_video.result %}
    {% if r.why %}<div class="hint" style="margin:10px 0">{{r.why}}</div>{% endif %}
    <form method="post" action="/studio/seo-apply" onsubmit="return confirm('Apply these changes on YouTube?')">
      <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="vid" value="{{v.id}}">
      <label class="row" style="gap:6px;margin-top:8px"><input type="checkbox" name="apply" value="title" checked> <b>Title</b></label>
      {% for t in r.titles %}<label class="row" style="gap:6px;margin-left:20px"><input type="radio" name="title" value="{{t}}" {{ 'checked' if loop.index0 == r.best }}> {{t}}</label>{% endfor %}
      <label class="row" style="gap:6px;margin-top:10px"><input type="checkbox" name="apply" value="tags" checked> <b>Tags</b></label>
      <input name="tags" value="{{r.tags|join(', ')}}" style="width:100%">
      <label class="row" style="gap:6px;margin-top:10px"><input type="checkbox" name="apply" value="description"> <b>Description</b></label>
      <textarea name="description" rows="7" style="width:100%">{{r.description}}</textarea>
      <button class="green sm" type="submit" style="margin-top:8px">Apply on YouTube</button>
    </form>{% endif %}
  </div>{% endif %}

  <details class="card st-more" style="margin-bottom:14px"><summary><b>What changed and the results</b> ({{studio.changes|length}} changes · autopilot log)</summary>
    <form method="post" action="/studio/seo-measure" style="margin:8px 0"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">Check results</button></form>
    {% for c in studio.changes %}
    <div class="st-row"><span class="st-badge {{c.result or 'measuring'}}">{{ {'better':'⬆ better','worse':'⬇ worse','same':'≈ same'}.get(c.result, '⏳ 7 days') }}</span>
      <div style="flex:1"><b>{{(c.new_title or c.video_id)[:70]}}</b><div class="muted" style="font-size:12px">{{c.applied_at[:10]}} · {{c.fields}} · before {{ '%.1f'|format(c.before_per_day) if c.before_per_day is not none else '-' }}/day → after {{ '%.1f'|format(c.after_per_day) if c.after_per_day is not none else '…' }}/day</div></div></div>
    {% endfor %}
    {% for l in studio.autopilot.log[:15] %}<div class="muted" style="font-size:12px;padding:3px 0">🤖 {{l.at[:16].replace('T',' ')}} · {{l.kind}} · {{l.title[:50]}} · {{l.result[:90]}}</div>{% endfor %}
  </details>
  </section>

  {# ============================================================ THUMBNAIL STUDIO #}
  <section class="dash-section" id="section-thumbs">
  <div class="section-head"><h2>Thumbnail Studio</h2><div class="muted">Checks every video's thumbnail and fixes wrong ones itself ({{studio.style or 'no style'}} style)</div></div>
  {% set bad = studio.health|selectattr('problem')|list %}
  <div class="card" style="margin-bottom:14px">
    <div class="row" style="justify-content:space-between;gap:12px">
      <div><span class="st-big" style="color:{{ 'var(--ok)' if not bad else 'var(--warn)' }}">{{ bad|length }}</span> <b>thumbnails to fix</b>
        <div class="hint">{% if studio.health %}{{ studio.health|length }} videos checked · {{ (studio.health|map(attribute='checked_at')|max)[:16].replace('T',' ') }}{% else %}Not checked yet{% endif %} · 🤖 Guardian checks every ~2 hours and puts the saved card back; autopilot makes a new design every day. You don't need to click anything.</div></div>
      <div class="row" style="gap:8px">
        <form method="post" action="/studio/thumbs-check"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">🔍 Check all</button></form>
        <form method="post" action="/studio/thumbs-fix" onsubmit="return confirm('Fix all wrong thumbnails?')"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit" {{ '' if bad else 'disabled' }}>🛠 Fix all now</button></form>
      </div>
    </div>
    <div class="hint" style="margin-top:6px">Fixing: the bot's saved card is put back; if there is none, a new card is made from the SEO Expert's title (1 Cloudflare image).</div>
  </div>
  <div class="card" style="margin-bottom:14px">
    {% for h in studio.health %}
    <div class="st-row">
      <img src="https://i.ytimg.com/vi/{{h.video_id}}/{{ 'sardefault' if h.short else 'mqdefault' }}.jpg" height="{{ 96 if h.short else 63 }}" width="{{ 54 if h.short else 112 }}" style="object-fit:cover" loading="lazy">
      <div style="flex:1;min-width:0"><b>{{h.title}}</b><div class="muted" style="font-size:12px">{{ 'Short' if h.short else 'Long' }}{% if h.note %} · {{h.note}}{% endif %}</div></div>
      <span class="st-badge {{h.state}}">{{h.label}}</span>
      <div class="row" style="gap:6px">
        {% if h.problem %}<span class="hint" style="font-size:12px">🤖 Will be fixed automatically</span>
        <form method="post" action="/studio/thumbs-fix" title="No need to wait: fix it now"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="vid" value="{{h.video_id}}"><button class="ghost sm" type="submit" style="font-size:11px;padding:3px 8px">now</button></form>{% endif %}
        <a href="/?channel={{ch.id}}&vid={{h.video_id}}#thumbs"><button class="ghost sm" type="button">New design</button></a>
      </div>
    </div>{% else %}<div class="muted">Click "Check all": every video's thumbnail will be checked on YouTube.</div>{% endfor %}
  </div>
  {% if studio.selected %}{% set v = studio.selected %}
  <div class="card" style="margin-bottom:14px">
    <div class="row" style="gap:14px;align-items:flex-start">
      <img src="{{v.thumb}}" style="width:{{ '110px' if v.short else '200px' }};border-radius:6px">
      <form method="post" action="/studio/thumb-design" style="flex:1">
        <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="vid" value="{{v.id}}">
        <b>{{v.title}}</b>
        <input name="direction" placeholder="Design idea (optional)" style="width:100%;margin:8px 0">
        <div class="row"><select name="count"><option>1</option><option selected>2</option><option>3</option></select><button class="green sm" type="submit">Make design</button></div>
      </form>
    </div>
    {% if studio.variants %}
    <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax({{ '190px' if v.short else '300px' }},1fr));gap:12px;margin-top:12px">
      {% for d in studio.variants %}
      <div class="st-card">
        <img src="/studio/thumb/{{ch.id}}/{{v.id}}/{{d.file}}" style="width:100%;border-radius:6px">
        <form method="post" action="/studio/thumb-set" onsubmit="return confirm('Set this thumbnail on YouTube?')" style="margin:6px 0"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="vid" value="{{v.id}}"><input type="hidden" name="file" value="{{d.file}}"><button class="green sm" type="submit" {{ 'disabled' if d.check != 'ok' }}>Set on YouTube</button></form>
        {% if studio.editable %}<form method="post" action="/studio/thumb-redraw"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="vid" value="{{v.id}}"><input type="hidden" name="file" value="{{d.file}}">
          {% for k in studio.editable %}<input name="{{k}}" value="{{d.plan.get(k, '')}}" placeholder="{{k}}" style="width:100%;margin-top:4px">{% endfor %}
          <button class="ghost sm" type="submit" style="margin-top:4px">Redo with my words</button></form>{% endif %}
      </div>{% endfor %}
    </div>{% endif %}
  </div>{% endif %}
  </section>

  {# ============================================================ GROWTH #}
  <section class="dash-section" id="section-growth">
  <div class="section-head"><h2>🚀 Growth</h2><div class="muted">What the GitHub runs do to grow the channels, on their own, every run</div></div>

  <div class="card" style="margin-bottom:14px"><b>💰 Road to monetization</b>
    <span class="hint">YouTube Partner Program: 1,000 subscribers + 4,000 watch hours (12 months) or 10M Shorts views (90 days). Early door (memberships, Super Thanks): 500 subs + 3,000 h or 3M Shorts views.</span>
    {% for m in growth.money %}
    <div style="margin-top:10px"><b>{{m.name}}</b> <span class="muted" style="font-size:12px">checked {{m.checked_at[:16]|replace('T',' ')}}</span>
      {% set f = m.progress.full %}
      <div class="muted" style="font-size:13px">👥 {{m.subs}} / 1,000 subs ({{f.subs_pct}}%) ·
        ⏱ {{ m.hours if m.hours is not none else '?' }} / 4,000 h ({{ f.hours_pct if f.hours_pct is not none else '?' }}%) ·
        ▶ {{ '{:,}'.format(m.shorts_views) if m.shorts_views is not none else '?' }} / 10M Shorts views ({{ f.shorts_pct if f.shorts_pct is not none else '?' }}%)
        {% if f.eligible %}<span class="chip" style="background:#1f5a35">✅ eligible: apply in YouTube Studio</span>{% endif %}
        {% if not m.analytics %}<span class="hint">(watch hours need this channel's Analytics connection)</span>{% endif %}</div>
      <div style="height:6px;background:#2a2f3a;border-radius:3px;margin-top:4px"><div style="height:6px;border-radius:3px;background:#3f7a5a;width:{{f.subs_pct}}%"></div></div>
    </div>
    {% else %}<div class="muted" style="font-size:13px">No numbers yet; the next GitHub run checks them.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>🛡 YouTube Partner Program readiness</b>
    <span class="hint">Checks every video and each channel for what gets monetization refused: templated "repetitive" content, reused clips without commentary, misleading titles, missing AI disclosure. A score is a guide, not a promise from YouTube.</span>
    {% for p in growth.policy %}
    <div style="margin-top:8px"><b>{{p.name}}</b> <span class="chip" style="background:{{ '#1f5a35' if p.score >= 80 else '#6a4a12' if p.score >= 60 else '#6a1d1d' }}">{{p.score|round|int}}/100</span>
      <span class="muted" style="font-size:12px">{{p.at[:10]}}</span>
      <ul style="margin:4px 0 0 18px;font-size:13px">{% for f in p.fixes %}<li>{{f}}</li>{% endfor %}</ul></div>
    {% else %}<div class="muted" style="font-size:13px">The first audit runs on the next GitHub run.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>✅ Script fact check &amp; repetition</b>
    <span class="hint">Every new script: claims checked against Wikipedia (wrong ones fixed, unproven ones hedged), repeated lines and filler removed.</span>
    {% for c in growth.script_checks %}<div class="muted" style="font-size:13px;margin-top:4px">{{c.at[:16]|replace('T',' ')}} · <b>{{c.name}}</b>: {{c.title}} · {{c.verdict}}{% if c.fixes %} · {{c.fixes}} fix(es){% endif %}</div>
    {% else %}<div class="muted" style="font-size:13px">No script checked yet.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>🧠 Learning Brain</b>
    <span class="hint">Which hook types, video lengths and visual mixes get more views and retention, and a 30-day forecast. Advice goes to the script writer only when each compared group has 8+ videos.</span>
    {% for l in growth.learning %}<div style="margin-top:8px;font-size:13px"><b>{{l.channel}}</b> <span class="muted" style="font-size:12px">{{l.videos}} videos · {{(l.updated or '')[:10]}}</span>
      <div class="muted">🎣 Hooks: {% if l.hook_prefer %}prefer {{l.hook_prefer}}{% if l.hook_avoid %}, fewer {{l.hook_avoid}}{% endif %}{% elif l.hook_leans %}leans {{l.hook_leans}} (not enough data yet){% else %}not enough data yet{% endif %}</div>
      <div class="muted">⏱ Length: {{ l.short_length or l.length_note or 'not enough data yet' }}</div>
      <div class="muted">🔮 Next 30 days: {{l.forecast_views}} views · {{l.forecast_subs}} subscribers{% if l.backtest_error_pct is not none %} (last test off by {{l.backtest_error_pct}}%){% endif %}</div></div>
    {% else %}<div class="muted" style="font-size:13px">Builds up after the next GitHub runs.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>📊 Weekly report</b> <span class="hint">Sent to Telegram every Monday.</span>
    {% for w in growth.weekly %}<pre style="white-space:pre-wrap;font-size:12px;margin-top:8px">{{w.text}}</pre>
    {% else %}<div class="muted" style="font-size:13px">The first report comes on Monday.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>🏆 Winning Shorts → long video + Part 2</b>
    <span class="hint">A Short 2-10 days old with at least twice the channel's usual views gets a deeper long video and a Part 2 Short in its line; once the long one is public both descriptions link to each other.</span>
    {% for w in growth.winners %}
    <div class="st-row"><span class="st-badge measuring">{{ (w.views / w.median)|round(1) if w.median else '' }}x</span>
      <div style="flex:1;min-width:0"><b>{{w.title}}</b> <span class="muted" style="font-size:12px">{{w.name}} · {{w.views}} views</span>
        <div class="muted" style="font-size:12px">→ long: {{w.long_title or '…'}} {% if w.linked_at %}· 🔗 linked {{w.linked_at[:10]}}{% endif %}</div></div></div>
    {% else %}<div class="muted" style="font-size:13px">No winner yet.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>⚡ Breaking news Shorts</b>
    <span class="hint">Every run reads the last 24 h of news in each channel's niche; a strong fit jumps to the front of the line (max 1 a day per channel).</span>
    {% for b in growth.breaking %}<div class="muted" style="font-size:13px;margin-top:4px">{{b.added_at[:16]|replace('T',' ')}} · <b>{{b.name}}</b>: {{b.title}} <span style="font-size:12px">(news: {{b.from_title}})</span></div>
    {% else %}<div class="muted" style="font-size:13px">None yet.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>📚 Series playlists</b>
    <span class="hint">New public videos go into themed playlists, so a viewer who finishes one is offered the next.</span>
    {% for s in growth.series %}<div class="muted" style="font-size:13px;margin-top:4px"><b>{{s.name}}</b>: <a href="https://www.youtube.com/playlist?list={{s.playlist_id}}" target="_blank">{{s.series}}</a> ({{s.videos}} videos)</div>
    {% else %}<div class="muted" style="font-size:13px">None yet.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>🖼 Thumbnail A/B tests</b>
    <span class="hint">Long videos get two thumbnails; each shows for a while and the one with more views per hour stays. (YouTube does not give click rates to the API, so views decide.)</span>
    {% for t in growth.ab %}<div class="muted" style="font-size:13px;margin-top:4px">{{ t.channel }} · <b>{{ t.title }}</b>: {{ t.state }}{% if t.winner %} · winner {{t.winner}}{% endif %}</div>
    {% else %}<div class="muted" style="font-size:13px">No test yet.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>💬 Comment replies</b>
    <span class="hint">A first comment on each new video and short, friendly replies to viewers' questions. (YouTube does not let the API pin comments: pin by hand in the app if you like one.)</span>
    {% for c in growth.comments %}<div class="muted" style="font-size:13px;margin-top:4px">{{ c.when }} · {{ c.channel }}: {{ c.text }}</div>
    {% else %}<div class="muted" style="font-size:13px">Nothing yet.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>📝 Community post drafts</b>
    <span class="hint">YouTube has no API for Community posts. The bot writes one a day per channel and sends it to Telegram; paste it in the YouTube app (Create → Post).</span>
    {% for d in growth.community %}
    <div style="margin-top:10px"><b>{{d.name}}</b> <span class="muted" style="font-size:12px">{{d.day}} · {{d.data.kind}}</span>
      <div style="white-space:pre-wrap;font-size:13px">{{d.data.text}}</div>
      {% if d.data.kind == 'poll' %}<ol style="margin:4px 0 0 18px;font-size:13px">{% for o in d.data.options %}<li>{{o}}</li>{% endfor %}</ol>
      {% if d.data.answer %}<div class="muted" style="font-size:12px">Answer: {{d.data.answer}}</div>{% endif %}{% endif %}</div>
    {% else %}<div class="muted" style="font-size:13px">None yet.</div>{% endfor %}
  </div>

  <div class="card" style="margin-bottom:14px"><b>📉 Retention lessons</b>
    <span class="hint">Every 3 days the bot reads each channel's audience retention curves, finds the line where viewers leave, and gives the script writer rules from it.</span>
    {% for l in growth.lessons %}
    <div style="margin-top:8px"><b>{{l.name}}</b> <span class="muted" style="font-size:12px">{{l.kind}} · {{l.created_at[:10]}}</span>
      <ul style="margin:4px 0 0 18px;font-size:13px">{% for r in l.rules %}<li>{{r}}</li>{% endfor %}</ul></div>
    {% else %}<div class="muted" style="font-size:13px">Not enough views yet.</div>{% endfor %}
  </div>
  </section>

  {# ============================================================ COMPETITORS #}
  <section class="dash-section" id="section-upcoming">
  <div class="section-head"><h2>📋 Upcoming Topics</h2><div class="muted">What each channel makes next: the SEO Expert's picks, your own topics and hot competitor subjects, in the order the daily runs take them</div></div>
  <div class="card" style="margin-bottom:14px">
    <b>All channels</b> <span class="hint">When a channel's line is empty, its daily run picks a hot competitor subject or one from its own topic list.</span>
    {% for c in upcoming_all %}
    <div style="margin-top:12px"><b>{{c.name}}</b> <span class="chip">{{c.waiting|length}} waiting</span>
      {% if c.id != ch.id %}<a class="chip" href="/?channel={{c.id}}#upcoming" style="text-decoration:none">Open</a>{% endif %}</div>
    {% for q in c.waiting %}
    <div class="st-row"><span class="st-badge measuring">⏳ {{loop.index}}</span>
      <div style="flex:1;min-width:0"><b>{{q.title}}</b>
        <div class="muted" style="font-size:12px">{{ {'winner':'🏆 follow-up to a winning Short','breaking':'⚡ today\'s news (goes first)','anniversary':'📅 anniversary in 3 days (goes first)','repurpose':'✂️ part of a long video'}.get(q.source) or ('🤖 picked by SEO Expert' if q.auto else {'owner':'👤 added by you','seo':'🔎 SEO Expert (added by you)','competitor':'🔥 hot competitor topic','reference':'🔗 from Link Studio'}.get(q.source, q.source)) }}{% if q.ratio %} · {{q.ratio}}x{% endif %} · {{ {'any':'Short/Long','short':'Short','long':'Long'}.get(q.kind, q.kind) }} · added {{q.added_at[:10]}}</div></div></div>
    {% else %}<div class="muted" style="font-size:13px">Nothing waiting.</div>{% endfor %}
    {% for q in c.made %}<div class="muted" style="font-size:12px;margin-left:6px">✅ made {{q.used_at[:10]}}: {{q.our_title or q.title}}</div>{% endfor %}
    {% endfor %}
    {% if not queue.from_github %}<div class="hint" style="margin-top:6px">Loading GitHub status; the "made" state will show in a moment.</div>{% endif %}
  </div>
  <h3 style="margin:6px 0 10px">{{ch.name}}: add, reorder or remove</h3>
  <div class="card" style="margin-bottom:14px;border-color:#3f7a5a" id="next-line">
    <div class="row" style="justify-content:space-between;gap:12px;align-items:flex-start">
      <div><b>📋 Next videos line</b> <span class="chip">{{queue.waiting}} waiting</span>
        <div class="hint">Topics here go straight to GitHub. This channel's next daily run takes its topic from this line first, then from competitors and our own list. The script, title and pictures are always our own. The <b>➕ Line</b> buttons in SEO Expert, Analyse and hot topics also add here.</div></div>
    </div>
    <form method="post" action="/queue/add" class="row" style="gap:8px;margin-top:10px;flex-wrap:wrap">
      <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="source" value="owner"><input type="hidden" name="anchor" value="upcoming">
      <input name="title" placeholder="Topic, like: Could thorium reactors power cities by 2050?" style="flex:2;min-width:260px" required>
      <input name="hook" placeholder="Hook (optional): what the first line should be" style="flex:2;min-width:200px">
      <select name="kind"><option value="any">Short or Long</option><option value="short">Short only</option><option value="long">Long only</option></select>
      <button class="green sm" type="submit">➕ Add to line</button>
    </form>
    {% for q in queue.rows %}
    <div class="st-row">
      <span class="st-badge {{ 'better' if q.state == 'used' else 'measuring' }}">{{ '✅ made' if q.state == 'used' else '⏳ number ' ~ loop.index }}</span>
      <div style="flex:1;min-width:0"><b>{{q.title}}</b>
        <div class="muted" style="font-size:12px">{{ {'winner':'🏆 follow-up to a winning Short','breaking':'⚡ today\'s news (goes first)','anniversary':'📅 anniversary in 3 days (goes first)','repurpose':'✂️ part of a long video'}.get(q.source) or ('🤖 picked by SEO Expert' if q.auto else {'owner':'👤 added by you','seo':'🔎 SEO Expert (added by you)','competitor':'🔥 hot competitor topic','reference':'🔗 from Link Studio'}.get(q.source, q.source)) }}{% if q.ratio %} · {{q.ratio}}x{% endif %} · {{ {'any':'Short/Long','short':'Short','long':'Long'}.get(q.kind, q.kind) }} · {{q.added_at[:10]}}{% if q.hook %} · hook: "{{q.hook[:80]}}"{% endif %}</div>
        {% if q.state == 'used' %}<div style="font-size:12px;color:var(--ok)">{{q.used_at[:16].replace('T',' ')}} · {{q.our_title or 'video made'}}</div>{% endif %}</div>
      {% if q.state != 'used' %}<div class="row" style="gap:6px">
        {% if not q.auto %}<form method="post" action="/queue/up"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{q.id}}"><button class="ghost sm" type="submit" title="Move up">↑</button></form>{% endif %}
        <form method="post" action="/queue/remove"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{q.id}}"><button class="ghost sm" type="submit" title="Remove">✕</button></form></div>{% endif %}
    </div>{% else %}<div class="muted" style="margin-top:8px">The line is empty. When it is empty, the bot picks a hot competitor topic or one from our own list.</div>{% endfor %}
    {% if not queue.from_github %}<div class="hint" style="margin-top:6px">Loading GitHub status; the "made" state will show in a moment.</div>{% endif %}
  </div>

  </section>

  <section class="dash-section" id="section-rivals">
  <div class="section-head"><h2>Competitors</h2><div class="muted">Topics working for them, made into our own, better videos</div></div>
  <div class="card" style="margin-bottom:14px">
    <div class="row" style="justify-content:space-between;gap:12px;align-items:flex-start">
      <div><b>How it works</b>
        <div class="hint">🤖 <b>It all runs by itself; you don't need to click anything.</b> 1) Competitors' videos from the last 30 days are read. 2) A video that did many times better than their usual (<b>Nx</b>) has a "hot" topic. 3) The daily GitHub run makes our own video on the hottest topic (their words, footage or thumbnails are never copied). You can still make one now on any topic below, or use <b>🔍 Analyse</b> to see what works in that video.</div></div>
      <form method="post" action="/studio/competitor-hooks"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">Analyse patterns</button></form>
    </div>
    <div class="row" style="gap:8px;flex-wrap:wrap;margin-top:10px">{% for c in comp.channels %}
      <a href="{{c.link}}" target="_blank" class="chip" style="text-decoration:none">{% if c.avatar %}<img src="{{c.avatar}}" style="width:16px;height:16px;border-radius:50%;vertical-align:middle"> {% endif %}{{c.name or c.url}} · {{c.subs_text}}</a>{% endfor %}
      <details style="display:inline-block"><summary class="chip" style="cursor:pointer">✎ Change competitors</summary>
        <form method="post" action="/competitors/save" class="row" style="gap:8px;margin-top:8px"><input type="hidden" name="channel" value="{{ch.id}}">
          <textarea name="urls" rows="3" placeholder="https://www.youtube.com/@name (one per line)" style="min-width:360px">{{ (comp.channels|map(attribute='url')|list)|join('\n') }}</textarea>
          <button class="ghost sm" type="submit">Save &amp; read</button></form></details>
    </div>
  </div>

  <div class="card" style="margin-bottom:14px"><b>📋 Next videos line</b> <span class="hint">has its own tab now: <a href="#upcoming" onclick="showSection('upcoming');return false">📋 Upcoming Topics</a>. The ➕ Line buttons below still add to it.</span></div>

  {% if studio.cv_analysis %}{% set z = studio.cv_analysis.result %}
  <div class="card" style="margin-bottom:14px;border-color:#5268a5" id="cv">
    <div class="row" style="gap:14px;align-items:flex-start">
      <img src="https://i.ytimg.com/vi/{{z.video_id}}/mqdefault.jpg" width="240" style="border-radius:8px">
      <div style="flex:1"><b>{{z.their_title}}</b><div class="muted">{{z.channel_title}} · {{z.views}} views · {{ '%.1f'|format(z.ratio or 0) }}x usual{% if not z.saw_thumbnail %} · could not see the thumbnail{% endif %}</div>
        <div style="margin-top:8px;font-size:15px">💡 {{z.verdict}}</div></div>
    </div>
    <div class="st-steps">
      <div class="st-step"><b>🎣 Hook</b>{{z.hook.promise}}<div class="hint">{{z.hook.type}} · likely opening: "{{z.hook.likely_opening}}"</div></div>
      <div class="st-step"><b>🏷 Title</b>{{z.title.formula}}<div class="hint">Power words: {{(z.title.power_words or [])|join(', ')}}</div></div>
      <div class="st-step"><b>🖼 Thumbnail</b>"{{z.thumbnail.text}}" · {{z.thumbnail.emotion}} · {{z.thumbnail.colours}}<div class="hint">{{z.thumbnail.why_it_gets_clicks}}</div></div>
      <div class="st-step"><b>🔎 SEO</b>{{z.seo.main_keyword}}<div class="hint">{{z.seo.tags_strategy}} {{z.seo.description_strategy}}</div></div>
    </div>
    {% if z.what_we_can_do_better %}<div style="margin-top:12px"><b>What we can do better</b><ul>{% for x in z.what_we_can_do_better %}<li>{{x}}</li>{% endfor %}</ul></div>{% endif %}
    {% if z.our_video %}<div class="st-step" style="border-color:var(--ok)"><b>✅ Our video idea</b>{{z.our_video.title}}<div class="hint">Hook: "{{z.our_video.hook}}" · Thumbnail: {{z.our_video.thumbnail_text}} · {{z.our_video.angle}}</div>
      <div class="row" style="gap:8px;margin-top:8px">
        <form method="post" action="/queue/add"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="topic" value="{{z.our_video.title}}"><input type="hidden" name="hook" value="{{z.our_video.hook}}"><input type="hidden" name="anchor" value="rivals"><button class="ghost sm" type="submit">➕ Add to next videos line</button></form>
        <form method="post" action="/studio/competitor-make"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="video_id" value="{{z.video_id}}"><input type="hidden" name="kind" value="short"><button class="green sm" type="submit">Make Short</button></form>
        <form method="post" action="/studio/competitor-make"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="video_id" value="{{z.video_id}}"><input type="hidden" name="kind" value="long"><button class="ghost sm" type="submit">Make Long</button></form>
      </div></div>{% endif %}
  </div>{% endif %}

  <h3 style="margin:6px 0 10px">🔥 Hot topics (last 30 days)</h3>
  <div class="st-grid">{% for v in comp.videos[:30] %}
    <div class="st-card">
      <a href="https://www.youtube.com/watch?v={{v.video_id}}" target="_blank"><img src="{{v.thumb}}" style="width:100%;border-radius:8px" loading="lazy"></a>
      <div style="font-size:13.5px;margin-top:6px"><b>{{v.title}}</b></div>
      <div class="muted" style="font-size:12px">{{v.competitor_name}} · {{v.views_text}} views · {{v.age}}</div>
      <div class="row" style="gap:6px;margin-top:6px;flex-wrap:wrap">
        <span class="st-badge {{ 'good' if (v.ratio or 0) >= 3 else '' }}">{{v.ratio}}x usual</span>
        <span class="st-badge {{ 'better' if v.state == 'made' else ('measuring' if v.state == 'making' else '') }}">{{ {'made':'✅ ours made','making':'⏳ being made','next':'➡ next up','skip':'not hot enough'}.get(v.state, v.state) }}</span>
      </div>
      {% if v.our_title %}<div class="hint" style="font-size:12px">Ours: {{v.our_title[:60]}}</div>{% endif %}
      <div class="row" style="gap:6px;margin-top:8px">
        <form method="post" action="/studio/competitor-analyse"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="video_id" value="{{v.video_id}}"><button class="ghost sm" type="submit">🔍 Analyse</button></form>
        <form method="post" action="/queue/add" title="Next video on this subject (GitHub)"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="source" value="competitor"><input type="hidden" name="title" value="{{v.title}}"><input type="hidden" name="from_title" value="{{v.title}}"><input type="hidden" name="ratio" value="{{v.ratio}}"><input type="hidden" name="kind" value="{{ 'short' if v.short else 'long' }}"><input type="hidden" name="anchor" value="rivals"><button class="green sm" type="submit">➕ Line</button></form>
        {% if v.state == 'next' %}<span class="hint" style="font-size:12px">🤖 The daily run will make it</span>
        <form method="post" action="/studio/competitor-make" title="No need to wait: make it on this PC now"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="video_id" value="{{v.video_id}}"><input type="hidden" name="kind" value="{{ 'short' if v.short else 'long' }}"><button class="ghost sm" type="submit" style="font-size:11px;padding:3px 8px">now</button></form>{% endif %}
      </div>
    </div>{% else %}<div class="muted">Add competitors above and click "Save &amp; read".</div>{% endfor %}</div>

  {% if studio.hooks %}{% set h = studio.hooks.result %}
  <details class="card st-more" style="margin-top:14px"><summary><b>Patterns: why their videos work</b> ({{studio.hooks.created_at[:10]}})</summary>
    <p>{{h.summary}}</p>
    {% for p in h.hook_patterns or [] %}<div class="st-row" style="display:block"><b>{{p.pattern}}</b><div class="hint">{{p.why_it_works}}</div></div>{% endfor %}
    {% if h.gaps %}<b>Gaps (our chance)</b><ul>{% for g in h.gaps %}<li>{{g.topic}}</li>{% endfor %}</ul>{% endif %}
    {% for o in h.our_hooks or [] %}
    <form method="post" action="/queue/add" class="st-row"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="topic" value="{{o.title}}"><input type="hidden" name="hook" value="{{o.hook}}"><input type="hidden" name="anchor" value="rivals">
      <div style="flex:1"><b>{{o.title}}</b><div class="muted">"{{o.hook}}"</div></div><button class="ghost sm" type="submit">➕ Line</button></form>{% endfor %}
  </details>{% endif %}
  </section>

  <section class="dash-section" id="section-linkstudio">
  <div class="section-head"><h2>🔗 Link Studio</h2><div class="muted">Any channel or video link → analysis → our own better videos, posted</div></div>
  <div class="card" style="margin-bottom:14px;border-color:#3f7a5a">
    <b>Paste a YouTube channel (or one video)</b>
    <div class="hint">🤖 The bot reads the channel's videos and <b>watches its best ones</b>: what it is about, its animation look, how its videos open, its titles, and its <b>weak points</b>. Then it plans videos on the subjects that audience wants, made <b>better</b> (stronger hook, no slow parts, real facts), in <b>the same kind of animation</b> using our engine closest to theirs (stick figures, cartoon, real footage ...), and posts them on the channel you choose. Their videos, characters and drawings are never copied or downloaded: copying, even edited, gets claims and no monetization.</div>
    <form method="post" action="/studio/from-link" class="row" style="gap:8px;margin-top:10px;flex-wrap:wrap">
      <input name="url" placeholder="https://www.youtube.com/@channel  or a video / Short link" style="flex:3;min-width:280px" required>
      <select name="channel" title="Our channel that makes and posts the videos">{% for c in channels %}<option value="{{c.id}}" {{ 'selected' if c.id == ch.id }}>{{c.name}} ({{ c.visuals or 'stock' }})</option>{% endfor %}</select>
      <select name="count" title="Videos to plan from a channel"><option value="3">3 videos</option><option value="5" selected>5 videos</option><option value="10">10 videos</option></select>
      <select name="kind" title="For a single video link"><option value="">Short/Long: as theirs</option><option value="short">Short</option><option value="long">Long</option></select>
      <button class="green sm" type="submit" name="mode" value="line" title="Analyse, then the videos go first in the line (the daily runs make and post them)">🔍 Analyse + ➕ Line</button>
      <button class="ghost sm" type="submit" name="mode" value="now" title="Analyse and make the first video on this PC now">Make now</button>
      <button class="ghost sm" type="submit" name="mode" value="newchannel" title="Analyse the channel and make a NEW channel of ours like it">🆕 New channel like this</button>
    </form>
    <div class="hint">🆕 <b>New channel like this</b>: paste a channel link; the bot makes a new channel of ours in the same niche and kind of animation, with its own name, its first topics from the analysis, and that channel kept as a competitor. Then connect the new channel's YouTube and press Send to GitHub.</div>
    <div class="jobs-box" data-job-scope="{{ch.id}}" style="margin-top:8px"></div>
  </div>
  {% for a in link_studio_history(ch.id) %}{% set r = a.result %}
  <div class="card" style="margin-bottom:12px">
    {% if a.kind == 'channel_analysis' %}
    <div class="row" style="justify-content:space-between;gap:8px"><div><b>📺 {{ r.their_title }}</b> <span class="chip">{{ r.subscribers }} subs</span> <span class="chip">median {{ '{:,}'.format(r.median_views or 0) }} views</span> <span class="chip">{{ '👁 watched' if r.watched else '📄 titles only' }}</span></div><span class="muted" style="font-size:12px">{{ a.created_at[:16].replace('T',' ') }}</span></div>
    <div style="font-size:13px;margin-top:6px"><b>About:</b> {{ r.niche }}</div>
    <div style="font-size:13px"><b>Their look:</b> {{ r.visual_style }}</div>
    <div style="font-size:13px"><b>Our engine:</b> <span class="chip">{{ r.engine }}</span> {{ r.engine_why }}
      {% if r.engine != (ch.visuals or 'stock') %}<div style="color:var(--err);font-size:12px">⚠ {{ch.name}} makes '{{ ch.visuals or 'stock' }}' videos, not '{{ r.engine }}'.{% set m = channels_with_visuals(r.engine) %}{% if m %} Closer match: {% for c in m %}<a href="/?channel={{c.id}}#linkstudio">{{c.name}}</a>{{ ', ' if not loop.last }}{% endfor %}.{% else %} None of our channels uses '{{ r.engine }}' yet; a new channel in that style can be made from Create Videos.{% endif %}</div>{% endif %}</div>
    {% if r.hook_patterns %}<div style="font-size:13px"><b>Their hooks:</b> {{ r.hook_patterns|join('; ') }}</div>{% endif %}
    {% if r.what_works %}<div style="font-size:13px"><b>What works:</b> {{ r.what_works|join('; ') }}</div>{% endif %}
    {% if r.weak_points %}<div style="font-size:13px;color:var(--warn,#d9a441)"><b>Weak points we beat:</b> {{ r.weak_points|join('; ') }}</div>{% endif %}
    <div style="margin-top:8px"><b>Our videos</b></div>
    {% for p in r.our_videos %}
    <div class="st-row"><span class="st-badge measuring">{{ 'Long' if p.kind == 'long' else 'Short' }}</span>
      <div style="flex:1;min-width:0"><b>{{ p.title }}</b><div class="muted" style="font-size:12px">hook: "{{ p.hook }}"{% if p.fixes %} · better: {{ p.fixes|join('; ') }}{% endif %}</div></div>
      <form method="post" action="/studio/link-plan"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{a.id}}"><input type="hidden" name="i" value="{{loop.index0}}"><button class="ghost sm" type="submit" title="Make and post this one on this PC now">Make now</button></form>
    </div>{% endfor %}
    <div class="row" style="gap:8px;align-items:center;margin-top:6px"><div class="hint" style="flex:1">These are in the <a href="#" onclick="document.querySelector('[data-section=upcoming]').click();return false">Upcoming Topics</a> line unless made with "Make now".</div>
      <form method="post" action="/studio/link-newchannel"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{a.id}}"><button class="ghost sm" type="submit" title="A new channel of ours in this niche and animation style">🆕 New channel like this</button></form></div>
    {% else %}
    <div class="row" style="justify-content:space-between;gap:8px"><div><b>🎬 {{ (r.their_title or r.subject or '')[:80] }}</b> <span class="chip">{{ '👁 watched' if r.watched else '📄 read' }}</span>{% if r.hook %} <span class="chip">their hook {{ r.hook.strength }}/10</span>{% endif %}</div><span class="muted" style="font-size:12px">{{ a.created_at[:16].replace('T',' ') }}</span></div>
    {% if r.hook %}<div style="font-size:13px;margin-top:6px"><b>Their hook:</b> {{ r.hook.what_it_does }}{% if r.hook.problem %} <span class="muted">({{ r.hook.problem }})</span>{% endif %}</div>{% endif %}
    {% if r.structure %}<div style="font-size:13px"><b>Structure:</b> {{ r.structure|join(' → ') }}</div>{% endif %}
    {% if r.visual_style %}<div style="font-size:13px"><b>Look:</b> {{ r.visual_style }}</div>{% endif %}
    {% if r.what_works %}<div style="font-size:13px"><b>What works:</b> {{ r.what_works|join('; ') }}</div>{% endif %}
    {% if r.weak_points %}<div style="font-size:13px;color:var(--warn,#d9a441)"><b>Weak points:</b> {{ r.weak_points|join('; ') }}</div>{% endif %}
    <div style="font-size:13px;margin-top:4px"><b>Ours:</b> {{ r.our_video.title }} · hook: "{{ r.our_video.hook }}"{% if r.our_video.fixes %} · better: {{ r.our_video.fixes|join('; ') }}{% endif %}</div>
    {% endif %}
  </div>
  {% else %}<div class="muted">No analysis yet. Paste a channel link above.</div>{% endfor %}
  </section>

  <section class="dash-section" id="section-guardian">
  <div class="section-head"><h2>🛡 Channel Guardian</h2><div class="muted">Watches every channel every ~2 hours: fixes small problems itself, asks you about big decisions</div></div>
  {% macro g_block(rows, acts, where) %}
    {% set waiting = acts|selectattr('status', 'equalto', 'pending')|list %}
    {% if waiting %}<div class="card" style="margin-bottom:12px;border-color:var(--warn)"><b>🙋 Your decision needed ({{waiting|length}})</b>
      {% for a in waiting %}<div class="st-row"><div style="flex:1;white-space:pre-line">{{a.channel}} · {{a.summary}}</div>
        {% if where == 'local' %}<form method="post" action="/guardian/decide" class="row" style="gap:6px"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{a.id}}">
          <button class="green sm" name="decision" value="approve">Approve</button><button class="ghost sm" name="decision" value="reject">Reject</button></form>
        {% else %}<span class="hint">Approve / Reject on Telegram</span>{% endif %}</div>{% endfor %}</div>{% endif %}
    {% set open = rows|selectattr('status', 'equalto', 'open')|list %}
    <div class="card" style="margin-bottom:12px">
      {% for f in open %}<div class="st-row">
        <span class="st-badge {{ 'frame' if f.severity == 'critical' else ('shelf_frame' if f.severity == 'warn' else '') }}">{{ {'critical':'🔴 critical','warn':'🟠 attention','info':'ℹ️ info'}.get(f.severity, f.severity) }}</span>
        <div style="flex:1;min-width:0"><b>{{f.channel}} · {{f.title}}</b>{% if f.detail %}<div class="muted" style="font-size:12px">{{f.detail[:200]}}</div>{% endif %}
          {% if f.done %}<div style="font-size:12px;color:var(--ok)">✔ {{f.done[:160]}}</div>{% endif %}</div>
        <span class="muted" style="font-size:12px">{{f.last_seen[:16].replace('T',' ')}}</span></div>
      {% else %}<div class="muted">✅ All fine. No open problems.</div>{% endfor %}
      {% set closed = rows|selectattr('status', 'equalto', 'resolved')|list %}
      {% if closed %}<details class="st-more"><summary>Resolved ({{closed|length}})</summary>{% for f in closed %}<div class="muted" style="font-size:12px;padding:3px 0">✓ {{f.channel}} · {{f.title[:90]}}</div>{% endfor %}</details>{% endif %}
    </div>
  {% endmacro %}
  <div class="card" style="margin-bottom:14px">
    <div class="row" style="justify-content:space-between;gap:12px">
      <div class="hint" style="max-width:900px">Watches: bot health (runs, login, quota), stopped or stuck videos, thumbnails, Analytics (views dropping or suddenly rising), new comments, and competitor hits. <b>Does by itself:</b> retries stuck uploads, puts saved thumbnails back, adds a follow-up topic for a video that is doing well. <b>Asks you:</b> replying to comments, hiding spam, pausing uploads. Daily report on Telegram at 8 pm.</div>
      <div class="row" style="gap:8px">
        <form method="post" action="/qa/refresh-github"><input type="hidden" name="channel" value="{{ch.id}}"><button class="ghost sm" type="submit">Load GitHub status</button></form>
        <form method="post" action="/guardian/run"><input type="hidden" name="channel" value="{{ch.id}}"><button class="green sm" type="submit">Check now</button></form>
      </div>
    </div>
  </div>
  <h3>☁️ GitHub runs (the real daily work)</h3>
  {{ g_block(guardian.gh_findings, guardian.gh_actions, 'github') }}
  <h3>💻 On this PC</h3>
  {{ g_block(guardian.local_findings, guardian.local_actions, 'local') }}
  </section>

  <section class="dash-section" id="section-videoqa">
  <div class="section-head"><h2>Video QA</h2><div class="muted">Every video is checked before publishing: script, facts, footage, render, subtitles, description</div></div>
  <div class="hint" style="margin-bottom:12px"><b>pass</b>: can be uploaded. <b>review</b>: a historical claim or check is not certain; it uploads once you Approve. <b>blocked</b>: critical error; it will never upload and must be made again.</div>
  {% macro qa_list(rows, where) %}
    {% for r in rows %}{% set c = r.report.counts or {} %}
    <details class="card" style="margin-bottom:10px;padding:12px">
      <summary style="cursor:pointer">
        <span class="chip" style="{{ 'background:#3a1515;color:#ff8a8a' if r.verdict=='blocked' else ('background:#3a2f12;color:var(--warn)' if r.verdict=='review' else 'background:#123a1f;color:var(--ok)') }}">{{r.verdict}}{% if r.decision %} · {{r.decision}}d{% endif %}</span>
        <strong>#{{r.id}}</strong> {{r.channel}} · {{r.content_type}} · {{(r.title or '')[:70]}}
        <span class="muted"> · critical {{c.critical or 0}} · review {{c.review or 0}} · major {{c.major or 0}} · minor {{c.minor or 0}}{% if r.video_status %} · video: {{r.video_status}}{% endif %} · {{(r.created_at or '')[:16].replace('T',' ')}}</span>
      </summary>
      {% if r.verdict == 'review' and not r.decision %}
      <form method="post" action="/qa/decide" class="row" style="margin:10px 0;gap:8px">
        <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="where" value="{{where}}"><input type="hidden" name="qa_id" value="{{r.id}}">
        <input name="note" placeholder="Note (what you checked)" style="flex:1;min-width:200px">
        <button class="green sm" name="decision" value="approve" type="submit" onclick="return confirm('I have checked the claims against the sources. Approve?')">Approve</button>
        <button class="ghost sm" name="decision" value="reject" type="submit">Reject</button>
      </form>{% endif %}
      {% if r.note %}<div class="hint">Decision note: {{r.note}} ({{r.decided_by}})</div>{% endif %}
      <table style="width:100%;border-collapse:collapse;margin-top:8px;font-size:.92em">
        <tr class="muted" style="text-align:left"><th>Severity</th><th>Check</th><th>Scene / time</th><th>Problem</th><th>Fix</th></tr>
        {% for i in r.report.issues or [] %}
        <tr style="border-top:1px solid var(--line,#333);vertical-align:top">
          <td>{{i.severity}}</td><td>{{i.check}}</td>
          <td>{% if i.scene %}{{i.scene}}{% endif %}{% if i.at is not none %} @ {{ (i.at|int // 60) }}:{{ '%02d' % (i.at|int % 60) }}{% endif %}</td>
          <td>{{i.message}}{% if i.evidence %}<div class="muted">{{i.evidence[:160]}}</div>{% endif %}</td><td>{{i.fix}}</td>
        </tr>{% else %}<tr><td colspan="5" class="muted">No problems found.</td></tr>{% endfor %}
      </table>
      {% if r.report.storyboard %}
      <details style="margin-top:8px"><summary class="muted" style="cursor:pointer">Storyboard ({{r.report.storyboard|length}} scenes)</summary>
        <table style="width:100%;border-collapse:collapse;font-size:.88em">
          <tr class="muted" style="text-align:left"><th>#</th><th>Start</th><th>Narration</th><th>On screen</th><th>Shared words</th></tr>
          {% for s in r.report.storyboard %}
          <tr style="border-top:1px solid var(--line,#333);vertical-align:top"><td>{{s.scene}}</td>
            <td>{% if s.start is not none %}{{ (s.start|int // 60) }}:{{ '%02d' % (s.start|int % 60) }}{% endif %}</td>
            <td>{{(s.narration or '')[:140]}}</td><td>{{s.visual}}: {{(s.visual_description or '')[:80]}}</td>
            <td>{% if s.relevance is none %}-{% else %}{{s.shared_words|join(', ') or 'none'}}{% endif %}</td></tr>
          {% endfor %}
        </table></details>{% endif %}
      <div class="muted" style="margin-top:6px">Checks run: {{(r.report.checks_run or [])|join(', ')}}</div>
    </details>
    {% else %}<div class="muted">No reports yet.</div>{% endfor %}
  {% endmacro %}

  <h2>GitHub daily runs</h2>
  <div class="card" style="margin-bottom:14px">
    <form method="post" action="/qa/refresh-github" class="row" style="justify-content:space-between">
      <input type="hidden" name="channel" value="{{ch.id}}">
      <div class="muted">{{qa.repo}} · {% if qa.github_fetched %}loaded {{qa.github_fetched}}{% else %}not loaded yet{% endif %}. Approve/Reject here starts the GitHub "Video QA review" run.</div>
      <button class="ghost sm" type="submit">Load GitHub reports</button>
    </form>
  </div>
  {{ qa_list(qa.github, 'github') }}

  <h2>This PC</h2>
  {{ qa_list(qa.local, 'local') }}
  </section>
  <section class="dash-section" id="section-botapi">
  <div class="section-head"><h2>Bot API</h2><div class="muted">Let other bots control this bot, and let this bot talk to other bots</div></div>

  <h2>🔑 This bot's API</h2>
  <div class="card">
    <div class="hint">Give the other bot (like your SEO bot) this address and a key. The key goes in the <code>Authorization: Bearer &lt;key&gt;</code> header of every request.</div>
    <script>
    async function copyKey(keyId, btn){
      const body=new URLSearchParams({key_id:keyId});
      const r=await fetch('/bot-api/key-copy',{method:'POST',body,headers:{'X-Requested-With':'storybot'}});
      const d=await r.json();
      if(!r.ok){alert(d.error||'Could not copy');return;}
      const holder=document.createElement('input');holder.id='key-copy-holder';holder.value=d.key;holder.style.position='fixed';holder.style.opacity='0';
      document.body.appendChild(holder);copyText('key-copy-holder',btn);holder.remove();
    }
    function copyText(id, btn){
      const el=document.getElementById(id); const text=el.tagName==='INPUT'?el.value:el.textContent;
      const done=()=>{const t=btn.textContent;btn.textContent='Copied ✓';setTimeout(()=>btn.textContent=t,1500);};
      if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(text).then(done).catch(()=>prompt('Copy this (Ctrl+C):',text));}
      else{const ta=document.createElement('textarea');ta.value=text;document.body.appendChild(ta);ta.select();document.execCommand('copy');ta.remove();done();}
    }
    </script>
    <div class="row" style="margin:10px 0"><strong>API address:</strong> <code id="api-base">{{bot_api.base_url}}</code>
      <button class="ghost sm" type="button" onclick="copyText('api-base', this)">Copy</button></div>
    {% if bot_api.new_key %}
    <div class="card" style="margin:10px 0;padding:14px;border:1px solid var(--ok)">
      <strong>🔑 New key for {{bot_api.new_key.name}}</strong> <span class="chip">{{bot_api.new_key.scopes}}</span> <span class="chip">{{bot_api.new_key.where}}</span>
      <div class="row" style="margin-top:8px">
        <input id="new-api-key" value="{{bot_api.new_key.key}}" readonly style="flex:1;min-width:260px;font-family:monospace" onclick="this.select()">
        <button class="green sm" type="button" onclick="copyText('new-api-key', this)">Copy key</button>
      </div>
      <div class="hint" style="color:var(--warn)">Copy it now and save it in the other bot. This key will never be shown again; if you lose it, Revoke it and create a new one.</div>
    </div>
    {% endif %}
    <div class="hint" style="margin-bottom:10px"><b>read</b>: view channels, accounts, videos, topics. <b>write</b>: add new topics, make videos, change a video's title/description/tags (SEO). Full list: <a href="/api/v1" target="_blank">/api/v1</a> and docs/BOT_API.md.</div>
    <form method="post" action="/bot-api/key-create" class="row">
      <input type="hidden" name="channel" value="{{ch.id}}">
      <input name="name" placeholder="Key name, e.g. seo-bot" required style="flex:1;min-width:200px">
      <label class="row" style="gap:4px"><input type="checkbox" name="scopes" value="read" checked> read</label>
      <label class="row" style="gap:4px"><input type="checkbox" name="scopes" value="write"> write</label>
      <button class="green sm" type="submit">Create API key</button>
      <div class="row" style="width:100%;gap:14px;margin-top:6px"><span class="muted">Channels this key may use:</span>
        <label class="row" style="gap:4px"><input type="checkbox" name="channels" value="*"> <b>All channels</b> (new ones too)</label>
        {% for c in channels %}<label class="row" style="gap:4px"><input type="checkbox" name="channels" value="{{c.id}}"> {{c.name}}</label>{% endfor %}
      </div>
    </form>
    {% if bot_api.key_list %}
    <div style="margin-top:14px">
      {% for k in bot_api.key_list|reverse %}
      {% set kc = k.channels if k.channels is defined else ['*'] %}
      <div style="border-top:1px solid var(--line, #333);padding:12px 0{% if k.revoked %};opacity:.55{% endif %}">
        <div class="row" style="gap:10px;align-items:center">
          <strong style="font-size:1.05em">{{k.name}}</strong>
          <code>{{k.hint}}</code>
          {% if k.revoked %}<span class="chip">revoked</span>
          {% elif k.copyable %}<button class="green sm" type="button" onclick="copyKey('{{k.id}}', this)">Copy</button>
          {% else %}<button class="ghost sm" type="button" onclick="alert('This key was made before the copy feature existed, so its full key is not saved. Delete it and create a new key; Copy will work on that one.')">Copy</button>{% endif %}
        </div>
        <div class="row" style="gap:14px;margin-top:8px;align-items:center;flex-wrap:wrap">
          <span class="chip">{{k.scopes|join(' + ')}}</span>
          {% if k.revoked %}<span class="muted">channels: {{ 'all' if '*' in kc else kc|join(', ') }}</span>
          {% else %}
          <form method="post" action="/bot-api/key-channels" class="row" style="gap:8px">
            <input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="key_id" value="{{k.id}}">
            <label class="row" style="gap:3px"><input type="checkbox" name="channels" value="*" {{'checked' if '*' in kc}}> All</label>
            {% for c in channels %}<label class="row" style="gap:3px"><input type="checkbox" name="channels" value="{{c.id}}" {{'checked' if c.id in kc}}> {{c.name}}</label>{% endfor %}
            <button class="ghost sm" type="submit">Save</button>
          </form>{% endif %}
          <span class="muted">created {{k.created_at[:16].replace('T',' ')}} · last used {{(k.last_used_at or 'never')[:16].replace('T',' ')}}</span>
          <span class="row" style="gap:6px;margin-left:auto">
            {% if not k.revoked %}<form method="post" action="/bot-api/key-revoke" onsubmit="return confirm('Revoke this key? Any bot using it stops working.')"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="key_id" value="{{k.id}}"><button class="ghost sm" type="submit">Revoke</button></form>{% endif %}
            <form method="post" action="/bot-api/key-delete" onsubmit="return confirm('Delete key {{k.name}}? Any bot using it stops working, and it leaves this list.')"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="key_id" value="{{k.id}}"><button class="ghost sm" type="submit" style="color:var(--bad, #e55)">Delete</button></form>
          </span>
        </div>
      </div>
      {% endfor %}
    </div>
    {% endif %}
  </div>

  <h2>🔗 Connected bots</h2>
  <div class="card">
    <div class="hint">Add the other bot's address and the key it gave you here. From code you can call that bot with <code>bot_api.call("name", "GET", "/api/v1/status")</code>.</div>
    <form method="post" action="/bot-api/bot-add" class="row" style="margin-top:10px">
      <input type="hidden" name="channel" value="{{ch.id}}">
      <input name="name" placeholder="Name, e.g. seo-bot" required style="width:150px">
      <input name="base_url" placeholder="http://127.0.0.1:8100" required style="flex:1;min-width:200px">
      <input type="password" name="api_key" placeholder="That bot's API key" required style="flex:1;min-width:200px">
      <button class="green sm" type="submit">Add &amp; test</button>
    </form>
    {% for b in bot_api.bot_list %}
    <div class="row" style="justify-content:space-between;margin-top:12px;padding-top:10px;border-top:1px solid var(--line, #333)">
      <div><strong>{{b.name}}</strong> <code>{{b.base_url}}</code> <span class="chip">key {{b.key_hint}}</span>
        <span class="chip">{% if b.last_ok %}✅ connected{% elif b.last_ok is sameas false %}❌ not reachable{% else %}not tested{% endif %}</span>
        {% if b.last_result %}<div class="hint">{{b.last_result}}{% if b.last_checked_at %} ({{b.last_checked_at[:16].replace('T',' ')}}){% endif %}</div>{% endif %}</div>
      <div class="row">
        <form method="post" action="/bot-api/bot-test"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="name" value="{{b.name}}"><button class="ghost sm" type="submit">Test</button></form>
        <form method="post" action="/bot-api/bot-remove" onsubmit="return confirm('Remove {{b.name}}?')"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="name" value="{{b.name}}"><button class="ghost sm" type="submit">Remove</button></form>
      </div>
    </div>
    {% else %}<div class="muted" style="margin-top:10px">No bots connected yet.</div>{% endfor %}
  </div>
  </section>
  <section class="dash-section" id="section-library">
  <div class="section-head"><h2>Video Library</h2><div class="muted">Preview, upload, retry or remove generated videos</div></div>

  <div class="row" style="justify-content:space-between;margin-top:22px">
    <h2 style="margin:0">Videos: {{ch.name}}</h2>
    <div class="row">
      {% if accounts|length > 1 %}
      <select onchange="location.href=this.value" title="Show videos of one YouTube channel">
        <option value="/?channel={{ch.id}}&amp;type={{selected_type}}&amp;view={{selected_view}}&amp;account=all" {{'selected' if selected_account=='all' else ''}}>All YouTube channels</option>
        {% for a in accounts %}<option value="/?channel={{ch.id}}&amp;type={{selected_type}}&amp;view={{selected_view}}&amp;account={{a.id}}" {{'selected' if selected_account==a.id else ''}}>{{a.name}}</option>{% endfor %}
      </select>
      {% endif %}
      <a class="tab {{'active' if selected_view=='all' and selected_type=='all' else ''}}" href="/?channel={{ch.id}}&amp;type=all&amp;view=all&amp;account={{selected_account}}">All</a>
      <a class="tab {{'active' if selected_view=='unuploaded' else ''}}" href="/?channel={{ch.id}}&amp;type=all&amp;view=unuploaded&amp;account={{selected_account}}">Unuploaded ({{upload_queue.unuploaded_count}})</a>
      <a class="tab {{'active' if selected_view=='all' and selected_type=='short' else ''}}" href="/?channel={{ch.id}}&amp;type=short&amp;view=all&amp;account={{selected_account}}">Shorts</a>
      <a class="tab {{'active' if selected_view=='all' and selected_type=='long' else ''}}" href="/?channel={{ch.id}}&amp;type=long&amp;view=all&amp;account={{selected_account}}">Long Videos</a>
    </div>
  </div>
  <div class="grid vids" id="video-grid" style="margin-top:12px">
    {% for v in videos %}
    {% set vs=social_uploads.get(v['id'], {}) %}
    <div class="card vid" data-video-card="{{v['id']}}">
      {% if v['drive_url'] %}
        <div class="card" style="text-align:center;padding:28px"><a href="{{v['drive_url']}}" target="_blank">☁ On Google Drive ↗</a></div>
      {% elif v['video_path'] %}<video controls preload="none"{% if thumb_checks.get(v['id']) and thumb_checks.get(v['id']).kb %} poster="/media?path={{v['thumbnail_path']|urlencode}}"{% endif %} src="/media?path={{v['video_path']|urlencode}}"></video>{% endif %}
      <div class="ptimes">
        {% for p in timelines.get(v['id'], []) %}
        <div class="pt"><div class="pt-name"><span class="pt-ic">{{p.icon}}</span>{% if p.link %}<a href="{{p.link}}" target="_blank">{{p.name}} ↗</a>{% else %}{{p.name}}{% endif %}</div>
          {% for s in p.steps %}<div class="pt-step {{s.state}}"><span class="dot"></span>{{s.text}}{% if s.when %} <b>{{s.when|localdt}}</b>{% endif %}</div>{% endfor %}
        </div>
        {% endfor %}
      </div>
      {% set tc=thumb_checks.get(v['id']) %}
      <div class="thumb-check {{'ok' if tc and tc.ok else 'bad'}}">
        {% if v['thumbnail_path'] and tc and tc.kb %}<a href="/media?path={{v['thumbnail_path']|urlencode}}" target="_blank"><img src="/media?path={{v['thumbnail_path']|urlencode}}" alt="Thumbnail" loading="lazy"></a>{% endif %}
        <div class="thumb-verdict">{% if tc and tc.ok %}✓ Thumbnail verified · {{tc.width}}×{{tc.height}} · {{tc.kb}} KB{% else %}✗ Thumbnail not ready: {{tc.summary if tc else 'no thumbnail'}}{% if thumb_required and not v['video_url'] %} · upload is on hold{% endif %}{% endif %}</div>
        {% if v['status'] not in ('uploading','duplicate_blocked','files_lost') and (v['video_path'] or v['video_url']) %}<form method="post" action="/remake-thumbnail" onsubmit="this.querySelector('button').disabled=true"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{v['id']}}"><button class="ghost sm" type="submit">Remake thumbnail</button></form>{% endif %}
      </div>
      <div class="t">{{v['title']}} <span class="chip">{{v['content_type']}}</span>{% if accounts|length > 1 %} <span class="chip">{{v['account']}}</span>{% endif %}</div>
      <div class="hint">Created: {{v['created_at']|localdt}}</div>
      <div class="row" style="justify-content:space-between;margin:2px 0 8px">
        <span class="st {{v['status']}}" data-video-status="{{v['id']}}">{{v['status']}}</span>
        {% if v['video_url'] %}<a href="{{v['video_url']}}" target="_blank">YouTube ↗</a>{% endif %}
      </div>
      <div class="upload-meter" data-video-progress="{{v['id']}}" style="display:{{'block' if v['status']=='uploading' else 'none'}};margin:8px 0">
        <div class="row" style="justify-content:space-between"><span class="hint">Uploading to YouTube</span><strong class="upload-percent">{{v['upload_progress']}}%</strong></div>
        <div class="bar" style="margin-top:5px"><i style="width:{{v['upload_progress']}}%"></i></div>
      </div>
      {% if upload_pause and not v['video_url'] and v['status'] in ('rendered','upload_failed','daily_upload_pending') %}
      <div style="margin:8px 0;padding:9px 10px;border:1px solid #705b20;border-radius:9px;background:#302912">
        <div class="row" style="justify-content:space-between"><span class="hint">Waiting for YouTube quota reset</span><strong>0%</strong></div>
        <div class="bar" style="margin-top:5px"><i style="width:0%"></i></div>
        <div class="hint">Automatic retry: {{upload_pause[1]|localdt}}. Video creation continues while uploads wait.</div>
      </div>
      {% endif %}
      {% if v['status']=='daily_upload_pending' %}<div class="hint" style="margin:6px 0;color:#9fc4ff"><strong>Daily direct upload:</strong> {% if upload_pause %}YouTube quota paused. Automatic retry: {{upload_pause[1]|localdt}}.{% else %}Ready; automatic upload retry will start shortly.{% endif %}</div>{% endif %}      {% if vs %}<div class="social-state">{% for platform,item in vs.items() %}<span class="chip {{item.status}}">{{ {'facebook': 'Facebook', 'tiktok': 'TikTok'}.get(platform, platform|title) }}: {{ {'submitted': '✅ posted', 'failed': '❌ failed', 'uploading': '⏳ uploading'}.get(item.status, item.status) }}</span>{% if item.post_url %}<a href="{{item.post_url}}" target="_blank">Open</a>{% endif %}{% endfor %}</div>{% endif %}      {% if v['status']=='scheduled' and v['publish_at'] %}<div class="hint"><strong>Goes public on YouTube:</strong> {{v['publish_at']|localdt}}</div>{% endif %}
      <div class="row">
        <a href="/media?path={{v['video_path']|urlencode}}" download><button class="ghost sm" type="button">Download</button></a>
        {% if upload_pause and not v['video_url'] and v['status'] in ('rendered','upload_failed','daily_upload_pending') %}<button class="ghost sm" type="button" disabled>Waiting for YouTube quota</button>{% elif v['status']=='daily_upload_pending' %}<form method="post" action="/upload-now"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{v['id']}}"><input type="hidden" name="type" value="{{selected_type}}"><button class="green sm" type="submit">Upload Now</button></form>{% elif v['status'] in ('awaiting_approval','rendered','upload_failed') %}<form method="post" action="/upload-now"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{v['id']}}"><input type="hidden" name="type" value="{{selected_type}}"><button class="green sm" type="submit">Upload to YouTube</button></form>{% elif v['status']=='thumbnail_pending' %}<form method="post" action="/upload-one"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{v['id']}}"><button class="green sm" type="submit">Retry Thumbnail</button></form>{% endif %}
        {% if v['status'] in ('quality_failed','awaiting_approval','rendered','thumbnail_pending','uploaded','scheduled') %}<form method="post" action="/regenerate-one"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{v['id']}}"><button class="ghost sm" type="submit">Regenerate</button></form>{% endif %}
        {% if social.facebook.configured and not (vs.get('facebook') and vs.get('facebook').status=='submitted') %}<form method="post" action="/social-upload"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{v['id']}}"><input type="hidden" name="platform" value="facebook"><input type="hidden" name="type" value="{{selected_type}}"><input type="hidden" name="view" value="{{selected_view}}"><button class="ghost sm" type="submit">Share Facebook</button></form>{% endif %}
        {% if social.tiktok.configured and not (vs.get('tiktok') and vs.get('tiktok').status=='submitted') %}<form method="post" action="/social-upload" onsubmit="return confirm('Send this video to TikTok? Direct Post mode confirms your consent for this upload.')"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{v['id']}}"><input type="hidden" name="platform" value="tiktok"><input type="hidden" name="consent" value="on"><input type="hidden" name="type" value="{{selected_type}}"><input type="hidden" name="view" value="{{selected_view}}"><button class="ghost sm" type="submit">Send TikTok</button></form>{% endif %}        <form method="post" action="/delete-one" onsubmit="return confirm('Delete this video?')"><input type="hidden" name="channel" value="{{ch.id}}"><input type="hidden" name="id" value="{{v['id']}}"><button class="red sm" type="submit">Delete</button></form>
      </div>
      {% if v['error'] %}<div class="err">{% if 'quotaexceeded' in v['error']|lower %}YouTube daily quota is finished. The video is already online; its thumbnail will retry after quota reset.{% else %}{{v['error'][:180]}}{% endif %}</div>{% endif %}
    </div>
    {% else %}<div class="muted">No videos yet for {{ch.name}}.</div>{% endfor %}
  </div>
  </section>
</div>
<script>
function showPlatform(name){
  const valid=['youtube','facebook','tiktok'];
  if(!valid.includes(name)) name='youtube';
  document.querySelectorAll('.platform-panel').forEach(x=>x.classList.toggle('active',x.id==='platform-'+name));
  document.querySelectorAll('.platform-tabs button').forEach(x=>x.classList.toggle('active',x.dataset.platform===name));
  localStorage.setItem('storybot-platform',name);
}
document.querySelectorAll('.platform-tabs button').forEach(x=>x.addEventListener('click',()=>showPlatform(x.dataset.platform)));
function openPlatform(name){showSection('connections');showPlatform(name);}
function openSetup(){openPlatform('youtube');const el=document.getElementById('yt-setup');if(el)el.scrollIntoView({behavior:'smooth',block:'start'});}
showPlatform(localStorage.getItem('storybot-platform')||'youtube');function showSection(name){
  const valid=['overview','connections','create','analytics','library','system','seo','upcoming','growth','thumbs','rivals','linkstudio','guardian','videoqa','botapi'];
  if(!valid.includes(name)) name='overview';
  document.querySelectorAll('.dash-section').forEach(x=>x.classList.toggle('active',x.id==='section-'+name));
  document.querySelectorAll('.section-nav button').forEach(x=>x.classList.toggle('active',x.dataset.section===name));
  localStorage.setItem('storybot-section',name);
  window.scrollTo({top:0,behavior:'instant'});
}
document.querySelectorAll('.section-nav button').forEach(x=>x.addEventListener('click',()=>showSection(x.dataset.section)));
// A link can open a place directly: #connections, #tiktok, #facebook, #youtube.
(function(){const h=location.hash.slice(1);
  if(['youtube','facebook','tiktok'].includes(h)) openPlatform(h);
  else showSection(h||localStorage.getItem('storybot-section')||'overview');})();
async function poll(){
  try{
    const r=await fetch('/status'); const jobs=await r.json();
    const keys=Object.keys(jobs).reverse(); let running=false;
    document.querySelectorAll('.jobs-box').forEach(box=>{
      const scope=box.dataset.jobScope||'all';
      const scoped=keys.filter(k=>scope==='all'||String(jobs[k].label||'').startsWith('['+scope+']'));
      if(!scoped.length){ box.innerHTML='<div class="muted jobs-empty">No creation jobs yet.</div>'; return; }
      box.innerHTML=scoped.map(k=>{const j=jobs[k];
        if(j.status==='running'||j.status==='queued') running=true;
        let detail=String(j.detail||'');
        const d=detail?' — <span class="muted">'+detail.slice(0,260)+'</span>':'';
        return '<div class="job"><div>'+j.label+(j.created_at?' <span class="muted">• '+j.created_at+'</span>':'')+d+'</div><span class="badge '+j.status+'">'+j.status+'</span></div>';}).join('');
    });
    const pr=await fetch('/video-progress?channel={{ch.id}}');
    const videos=await pr.json();
    Object.keys(videos).forEach(id=>{
      const item=videos[id], meter=document.querySelector('[data-video-progress="'+id+'"]');
      if(meter){
        const active=item.status==='uploading';
        meter.style.display=active?'block':'none';
        const pct=meter.querySelector('.upload-percent'), fill=meter.querySelector('.bar i');
        if(pct) pct.textContent=item.progress+'%';
        if(fill) fill.style.width=item.progress+'%';
      }
      const badge=document.querySelector('[data-video-status="'+id+'"]');
      if(badge && badge.textContent.trim()!==item.status){ badge.textContent=item.status; badge.className='st '+item.status; }
    });
    if(!running && window.__was){ window.__was=false; setTimeout(refreshVideos,900); }
    if(running) window.__was=true;
  }catch(e){}
}
setInterval(poll,1500); poll();

// ---------------------------------------------------------------- no reloads
// Clicking Upload Now used to POST, redirect, and reload the whole page, which
// threw the reader back to the top of a long video list. Action forms are now
// sent in the background and only the video grid is refreshed afterwards, so
// the scroll position and the open tab both survive.
function toast(message, kind){
  var box=document.getElementById('inline-toast');
  if(!box){
    box=document.createElement('div');
    box.id='inline-toast';
    box.style.cssText='position:fixed;left:50%;bottom:22px;transform:translateX(-50%);z-index:99;'+
      'padding:11px 18px;border-radius:10px;font-size:14px;box-shadow:0 6px 22px rgba(0,0,0,.45);max-width:min(560px,92vw)';
    document.body.appendChild(box);
  }
  box.style.background = kind==='error' ? '#4a1f22' : '#173a24';
  box.style.color = kind==='error' ? '#ffb4b4' : '#b7f5cd';
  box.textContent=message;
  box.style.display='block';
  clearTimeout(window.__toastTimer);
  window.__toastTimer=setTimeout(function(){ box.style.display='none'; }, 4500);
}

async function refreshVideos(){
  var grid=document.getElementById('video-grid');
  if(!grid) return;
  try{
    const response=await fetch(window.location.href, {headers:{'X-Requested-With':'fetch'}});
    const parsed=new DOMParser().parseFromString(await response.text(), 'text/html');
    const fresh=parsed.getElementById('video-grid');
    // A playing <video> would restart if its card were replaced, so keep any
    // card the reader has open and only swap the rest.
    const playing=grid.querySelector('video:not([paused])');
    if(fresh && !(playing && !playing.paused)) grid.innerHTML=fresh.innerHTML;
  }catch(e){}
}

document.addEventListener('submit', function(event){
  const form=event.target;
  if(form.method.toLowerCase()!=='post') return;
  const action=(form.getAttribute('action')||'');
  // Only the per-video action buttons; creation forms keep their normal flow
  // so their job cards and flash messages appear as before.
  const inline=['/upload-now','/upload-one','/delete-one','/regenerate-one','/social-upload'];
  if(!inline.includes(action)) return;
  event.preventDefault();
  const button=form.querySelector('button');
  const label=button?button.textContent:'';
  if(button){ button.disabled=true; button.textContent='Working...'; }
  fetch(action, {method:'POST', body:new FormData(form), headers:{'X-Requested-With':'fetch'}})
    .then(function(response){
      if(!response.ok) throw new Error('HTTP '+response.status);
      if(action==='/delete-one'){
        const card=form.closest('[data-video-card]');
        if(card) card.remove();
        toast('Video deleted.');
        return;
      }
      toast(action==='/upload-now' ? 'Uploading to YouTube now. It stays private until its scheduled release time.'
                                   : 'Done.');
      window.__was=true;   // let the poller refresh the grid when the job ends
      poll();
    })
    .catch(function(error){ toast('Failed: '+error.message, 'error'); })
    .finally(function(){ if(button){ button.disabled=false; button.textContent=label; } });
});
</script>
</body></html>
"""


def _online() -> bool:
    import socket
    try:
        socket.create_connection(("www.google.com", 80), timeout=4).close()
        return True
    except OSError:
        return False


def _daily_automation_check():
    """Create missing valid daily videos; uploads may wait for YouTube quota."""
    try:
        if not dashboard_automation_on():
            return  # switched off on the dashboard; the finally block re-arms the timer
        from src.daily_runner import _can_publish, run_daily_catchup, run_daily_long_all
        from src.channels import get_channel, load_channels
        from src.pending_uploads import has_daily_pending, retry_daily_uploads

        active = any(
            job.get("status") in {"queued", "running"}
            and ("Auto daily" in job.get("label", "") or "generation" in job.get("label", "").lower())
            for job in JOBS.values()
        )
        # A channel with only a Facebook Page counts too: its videos go there.
        connected_channels = [channel for channel in load_channels() if _can_publish(channel)]
        shorts_missing = any(
            short_videos_generated_today_count(channel.id) < 3
            for channel in connected_channels
        )
        long_missing = any(
            long_videos_generated_today_count(channel.id) < 1
            for channel in connected_channels
        )
        daily_uploads_waiting = has_daily_pending()
        if not active and (daily_uploads_waiting or shorts_missing or long_missing):
            online = _online()

            def job():
                messages: list[str] = []
                if online and has_daily_pending():
                    messages.extend(f"direct-upload:{item}" for item in retry_daily_uploads(limit=20))
                elif has_daily_pending():
                    messages.append("Direct daily uploads are waiting for internet")
                for channel in [item for item in load_channels() if _can_publish(item)]:
                    if short_videos_generated_today_count(channel.id) < 3:
                        short_results = run_daily_catchup(
                            target_count=3, upload=online, start_hour=0,
                            channel=channel, queue=False,
                        )
                        messages.extend(
                            f"short:{channel.id}:{topic}:{status}"
                            for topic, status in short_results
                        )
                if any(
                    long_videos_generated_today_count(channel.id) < 1
                    for channel in [item for item in load_channels() if _can_publish(item)]
                ):
                    long_results = run_daily_long_all(upload=online, scenes=20)
                    messages.extend(f"long:{channel_id}:{status}" for channel_id, status in long_results)
                return "; ".join(messages) or "Daily targets already complete"

            start_job(f"Auto daily creation{' + upload' if online else ' (offline render only)'}", job)
    except Exception as exc:
        print("daily automation check skipped:", exc)
    finally:
        timer = threading.Timer(2 * 60, _daily_automation_check)
        timer.daemon = True
        timer.start()

def _port_is_free(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


from src.bot_api import blueprint as _bot_api_blueprint  # noqa: E402

app.register_blueprint(_bot_api_blueprint(start_job, JOBS))


from src.hub_embed import install as _hub_embed_install  # noqa: E402

_hub_embed_install(app)  # Bot Hub tab support; no effect unless hub.py started this dashboard


if __name__ == "__main__":
    import webbrowser
    # Starting a second copy used to fail in a way that looked like the app had
    # opened, while the browser actually showed the OLD instance still holding
    # the port. Say so plainly instead.
    if not _port_is_free(PORT):
        print(f"Port {PORT} is already in use — Story Bot Studio is probably already running.")
        print(f"Open http://127.0.0.1:{PORT} , close the other window first, or")
        print(f"start this copy on another port:  set DASHBOARD_PORT=8010")
        input("Press Enter to close...")
        raise SystemExit(1)
    print(f"Story Bot STUDIO: http://127.0.0.1:{PORT}  (close this window to stop)")
    _schedule_history_cleanup()
    if os.getenv("DASHBOARD_NO_BROWSER") != "1":  # the Bot Hub shows it in a tab instead
        threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")).start()
    # The timers always run; each tick does nothing while the dashboard's
    # automation switch is off, so the switch works without a restart.
    queue_timer = threading.Timer(8.0, _schedule_auto_upload_queue)
    queue_timer.daemon = True
    queue_timer.start()
    # Check shortly after launch and then hourly. The checker only creates
    # missing daily targets, so restarts never duplicate completed videos.
    daily_timer = threading.Timer(5.0, _daily_automation_check)
    daily_timer.daemon = True
    daily_timer.start()
    if not dashboard_automation_on():
        print("This PC's automation is OFF: the daily GitHub run makes and uploads the videos; "
              "the dashboard only does what you click. Switch it in System.")
    app.run(host="127.0.0.1", port=PORT, debug=False)
