"""Automatic AI replies to YouTube comments, and a first creator comment per video.

Each channel has its own Google project (10,000 units a day) and uploads already
use about 8,000 of it, so everything here is capped hard:

    commentThreads.list / videos.list / channels.list   1 unit each
    comments.insert / commentThreads.insert             50 units each

The API cannot pin or heart a comment, so neither is attempted.

Public entry points (all return human-readable lines and never raise for one
bad video or channel):

    reply_to_new_comments(channel_ids=None, dry_run=False, max_per_channel=8,
                          max_per_video=3, max_per_run=4)
    post_first_comment(video_id, channel, title, dry_run=False)
    due_first_comments(channel_ids=None, dry_run=False, max_per_channel=4)

dry_run=True makes every read call and every AI call, but no insert call and
no database write; it prints what it would post.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from .db import connect, youtube_quota_day_start

# How far back a video still counts as "new" for replies.
REPLY_WINDOW_HOURS = 72
# How far back a video still gets a first comment (so the first deploy does
# not comment on a backlog of old videos).
FIRST_COMMENT_WINDOW_HOURS = 24
# Most comments of one video sent to the AI in one call.
MAX_COMMENTS_PER_AI_CALL = 15
INSERT_COST = 50
REPLY_MAX_CHARS = 280

HISTORY_CHANNELS = {"pastveil_mysteries", "atlas_novera"}
REPLY_LANGUAGES = {"en", "ur", "hi"}

URL_RE = re.compile(r"(https?://|www\.|\b[\w-]+\.(com|net|org|io|ly|gg|me|tv|xyz|link|shop|site|info)\b)", re.I)
HUMAN_CLAIM_RE = re.compile(
    r"\b(i\s*'?\s*a?m\s+(a\s+)?(real\s+)?(human|person)|as\s+a\s+(human|person)|"
    r"i\s+am\s+not\s+(a\s+)?(bot|ai)|i'?m\s+not\s+(a\s+)?(bot|ai))\b", re.I)
PROMISE_RE = re.compile(r"\b(i|we)\s*('ll|\s+will|\s+promise)\b", re.I)
NUMBER_RE = re.compile(r"\d[\d,.]*")


# ---------------------------------------------------------------- database

def _conn():
    conn = connect()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS comment_replies (
            comment_id TEXT PRIMARY KEY,
            video_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            replied_at TEXT NOT NULL,
            reply_text TEXT
        )
        """
    )
    # Comments the AI judged not worth (or not safe) to answer: never sent to
    # the AI again.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS comment_skips (
            comment_id TEXT PRIMARY KEY,
            video_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            reason TEXT,
            skipped_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS first_comments (
            video_id TEXT PRIMARY KEY,
            channel TEXT NOT NULL,
            comment_id TEXT,
            comment_text TEXT NOT NULL,
            posted_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def _say(text: str) -> None:
    """print() that survives a Windows console that cannot show emoji."""
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "backslashreplace").decode("ascii"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def video_id_from_url(url: str | None) -> str | None:
    if not url:
        return None
    match = re.search(r"(?:v=|youtu\.be/|/shorts/)([\w-]{11})", url)
    return match.group(1) if match else None


def _replied_ids(conn, ids: Iterable[str]) -> set[str]:
    ids = list(ids)
    if not ids:
        return set()
    marks = ",".join("?" * len(ids))
    done = {r[0] for r in conn.execute(f"SELECT comment_id FROM comment_replies WHERE comment_id IN ({marks})", ids)}
    done |= {r[0] for r in conn.execute(f"SELECT comment_id FROM comment_skips WHERE comment_id IN ({marks})", ids)}
    return done


def replies_today(conn, channel: str, now: datetime | None = None) -> int:
    start = youtube_quota_day_start(now).isoformat()
    row = conn.execute("SELECT COUNT(*) FROM comment_replies WHERE channel = ? AND replied_at >= ?",
                       (channel, start)).fetchone()
    return int(row[0]) if row else 0


def first_comments_today(conn, channel: str, now: datetime | None = None) -> int:
    start = youtube_quota_day_start(now).isoformat()
    row = conn.execute("SELECT COUNT(*) FROM first_comments WHERE channel = ? AND posted_at >= ?",
                       (channel, start)).fetchone()
    return int(row[0]) if row else 0


@dataclass
class RecentVideo:
    video_id: str
    channel: str
    title: str
    topic: str
    public_at: datetime


def recent_public_videos(conn, channel: str, hours: float, now: datetime | None = None) -> list[RecentVideo]:
    """The bot's videos of this channel that went public in the last `hours`, newest first.

    A scheduled video is public from its publish_at; one uploaded public
    straight away is public from its upload_date.
    """
    now = now or _now()
    since = now - timedelta(hours=hours)
    rows = conn.execute(
        "SELECT video_url, title, topic, status, publish_at, upload_date FROM videos "
        "WHERE channel = ? AND video_url IS NOT NULL AND status IN ('scheduled', 'uploaded', 'published', 'public')",
        (channel,),
    ).fetchall()
    out: dict[str, RecentVideo] = {}
    for url, title, topic, _status, publish_at, upload_date in rows:
        vid = video_id_from_url(url)
        public_at = _parse_time(publish_at) or _parse_time(upload_date)
        if not vid or not public_at or not (since <= public_at <= now):
            continue
        out[vid] = RecentVideo(vid, channel, title or "", (topic or "").replace("_", " "), public_at)
    return sorted(out.values(), key=lambda v: v.public_at, reverse=True)


# ---------------------------------------------------------------- YouTube

def _client(channel):
    from .youtube_upload import _youtube

    return _youtube(channel.client_secret_path, channel.token_path)


def _http_reason(exc: Exception) -> str:
    text = str(exc)
    for reason in ("quotaExceeded", "commentsDisabled", "videoNotFound", "forbidden", "processingFailure"):
        if reason in text:
            return reason
    return text[:160]


def _own_channel_id(youtube) -> str:
    items = youtube.channels().list(part="id", mine=True).execute().get("items") or []
    return items[0]["id"] if items else ""


def _video_states(youtube, video_ids: list[str]) -> dict[str, dict]:
    """privacyStatus and commentCount per video, 1 unit per 50 videos."""
    states: dict[str, dict] = {}
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i:i + 50]
        resp = youtube.videos().list(part="status,statistics", id=",".join(chunk), maxResults=50).execute()
        for item in resp.get("items") or []:
            states[item["id"]] = {
                "privacy": (item.get("status") or {}).get("privacyStatus", ""),
                "comments": int((item.get("statistics") or {}).get("commentCount", 0) or 0),
            }
    return states


@dataclass
class Comment:
    id: str
    video_id: str
    text: str
    likes: int = 0
    published_at: str = ""
    author_channel: str = ""
    can_reply: bool = True
    we_replied: bool = False


def _threads(youtube, video_id: str, own_channel: str) -> list[Comment]:
    resp = youtube.commentThreads().list(
        part="snippet,replies", videoId=video_id, order="time", maxResults=50, textFormat="plainText",
    ).execute()
    out = []
    for thread in resp.get("items") or []:
        snip = thread.get("snippet") or {}
        top = (snip.get("topLevelComment") or {})
        tsnip = top.get("snippet") or {}
        replies = ((thread.get("replies") or {}).get("comments")) or []
        we_replied = any(((r.get("snippet") or {}).get("authorChannelId") or {}).get("value") == own_channel
                         for r in replies) if own_channel else False
        out.append(Comment(
            id=top.get("id", ""),
            video_id=video_id,
            text=(tsnip.get("textOriginal") or tsnip.get("textDisplay") or "").strip(),
            likes=int(tsnip.get("likeCount", 0) or 0),
            published_at=tsnip.get("publishedAt", ""),
            author_channel=((tsnip.get("authorChannelId") or {}).get("value")) or "",
            can_reply=bool(snip.get("canReply", True)),
            we_replied=we_replied,
        ))
    return out


def _insert_reply(youtube, parent_id: str, text: str) -> str:
    resp = youtube.comments().insert(
        part="snippet", body={"snippet": {"parentId": parent_id, "textOriginal": text}},
    ).execute()
    return resp.get("id", "")


def _insert_top_comment(youtube, video_id: str, text: str) -> str:
    resp = youtube.commentThreads().insert(
        part="snippet",
        body={"snippet": {"videoId": video_id, "topLevelComment": {"snippet": {"textOriginal": text}}}},
    ).execute()
    return resp.get("id", "")


# ---------------------------------------------------------------- selection & safety (pure)

def prefilter(comments: list[Comment], own_channel: str, done_ids: set[str]) -> list[Comment]:
    """Drop what never needs an AI opinion: ours, answered, links, empty."""
    keep = []
    for c in comments:
        if not c.id or c.id in done_ids or c.we_replied or not c.can_reply:
            continue
        if own_channel and c.author_channel == own_channel:
            continue
        if URL_RE.search(c.text) or len(re.findall(r"@\w", c.text)) > 1:
            continue
        if len(re.sub(r"[\W_]+", "", c.text)) < 2:   # emoji-only, "?" and the like
            continue
        keep.append(c)
    return keep


def _allowed_numbers(*sources: str) -> set[str]:
    return {n.strip(".,") for s in sources for n in NUMBER_RE.findall(s or "")}


def clean_reply(text: str, *, comment: str = "", title: str = "", topic: str = "") -> str | None:
    """The reply as it may be posted, or None when it breaks a rule."""
    text = re.sub(r"\s+", " ", str(text or "")).strip().strip('"').strip()
    if not text or len(text) > REPLY_MAX_CHARS:
        return None
    if URL_RE.search(text) or "#" in text or "@" in text:
        return None
    if HUMAN_CLAIM_RE.search(text) or PROMISE_RE.search(text):
        return None
    sentences = [s for s in re.split(r"(?<=[.!?۔।])\s+", text) if s.strip()]
    if len(sentences) > 2:
        return None
    # No number (year, count, size) that the video or the commenter did not
    # already say: the cheapest guard against an invented fact.
    allowed = _allowed_numbers(comment, title, topic)
    for number in NUMBER_RE.findall(text):
        if number.strip(".,") not in allowed:
            return None
    return text


KIND_SCORE = {"question": 30, "substantive": 20, "praise": 10, "other": 5}


@dataclass
class Candidate:
    comment: Comment
    kind: str
    reply: str
    language: str = "en"
    score: float = 0.0


def rank_candidates(comments: list[Comment], verdicts: list[dict], *, title: str, topic: str,
                    ) -> tuple[list[Candidate], dict[str, str]]:
    """(reply candidates best first, {comment_id: skip reason}) from the AI's verdicts."""
    by_id = {c.id: c for c in comments}
    picked: list[Candidate] = []
    skipped: dict[str, str] = {}
    seen: set[str] = set()
    for v in verdicts or []:
        if not isinstance(v, dict):
            continue
        cid = str(v.get("id", ""))
        c = by_id.get(cid)
        if not c or cid in seen:
            continue
        seen.add(cid)
        safe = v.get("safe")
        if safe is False or str(v.get("action", "")).lower() == "skip":
            skipped[cid] = str(v.get("reason") or v.get("kind") or "skip")[:120]
            continue
        kind = str(v.get("kind", "other")).lower()
        if kind not in KIND_SCORE:
            skipped[cid] = f"kind {kind}"
            continue
        reply = clean_reply(v.get("reply", ""), comment=c.text, title=title, topic=topic)
        if not reply:
            # A bad draft is not the comment's fault: leave it for a later run.
            continue
        lang = str(v.get("language", "en")).lower()[:2]
        score = KIND_SCORE[kind] + min(c.likes, 20) + min(len(c.text), 200) / 40
        picked.append(Candidate(c, kind, reply, lang if lang in REPLY_LANGUAGES else "en", score))
    picked.sort(key=lambda x: x.score, reverse=True)
    return picked, skipped


def plan_replies(per_video: list[tuple[RecentVideo, list[Candidate]]], *, already_today: int,
                 max_per_channel: int, max_per_video: int, max_per_run: int | None) -> list[Candidate]:
    """Which candidates to answer this run: newest video first, caps applied."""
    budget = max(0, max_per_channel - already_today)
    if max_per_run is not None:
        budget = min(budget, max(0, max_per_run))
    chosen: list[Candidate] = []
    for _video, cands in per_video:
        if len(chosen) >= budget:
            break
        chosen.extend(cands[:max(0, min(max_per_video, budget - len(chosen)))])
    return chosen


# ---------------------------------------------------------------- AI

def _channel_rules(channel) -> str:
    history = channel.id in HISTORY_CHANNELS or "history" in (channel.genre or "").lower()
    rule = ("This is a history channel: never state any fact, date, name or number that is not in the video "
            "title/topic below or in the comment itself. If a question needs a fact you do not have, ask the "
            "commenter what they think instead." if history else
            "Do not add new facts, numbers or claims beyond the video title/topic; keep answers general and safe.")
    return rule


def _classify_prompt(channel, video: RecentVideo, comments: list[Comment]) -> str:
    lines = "\n".join(f"- id {c.id}: {c.text[:400]!r}" for c in comments)
    return (
        f"You help the YouTube channel \"{channel.name}\" ({channel.genre}) answer viewer comments on its video.\n"
        f"Video title: {video.title}\nVideo topic: {video.topic}\n\n"
        "STEP 1, classify every comment. Set \"safe\": false and \"action\": \"skip\" for: spam, scams, links, "
        "self-promotion (\"check my channel\", \"sub4sub\"), hate, harassment, insults, sexual content, politics "
        "or religion bait, anything asking for or sharing personal info (phone, email, address, socials), "
        "anything about medicine/health treatment or money/investing, bots, gibberish. Also skip comments that "
        "need no reply (a single word, timestamps only).\n"
        "\"kind\" is one of: question, substantive (a real thought or opinion about the video), praise, other.\n\n"
        "STEP 2, for every comment with action \"reply\", write the reply:\n"
        "- 1 or 2 short sentences, friendly and warm, under 200 characters.\n"
        "- In the commenter's language if it is English, Urdu or Hindi (match their script: Roman Urdu stays "
        "Roman Urdu); any other language: reply in English. Put the language code (en, ur, hi, other) in "
        "\"language\".\n"
        "- No links, no hashtags, no @mentions, no emojis spam (at most one emoji), no promises about future "
        "videos, no medical, legal or financial advice. Never claim to be human or a person; do not mention AI.\n"
        f"- {_channel_rules(channel)}\n"
        "- Prefer: thanking them, a simple answer drawn from the title/topic, or a short follow-up question that "
        "invites them (and others) to reply.\n\n"
        "Return JSON only: {\"items\": [{\"id\": \"...\", \"safe\": true, \"action\": \"reply\" or \"skip\", "
        "\"kind\": \"...\", \"language\": \"en\", \"reason\": \"why skipped (if skipped)\", \"reply\": \"...\"}]}\n\n"
        f"Comments:\n{lines}"
    )


def _default_ai(prompt: str) -> dict:
    from .genre_topics import _script_json

    return _script_json(prompt)


def _first_comment_prompt(channel, title: str, topic: str = "") -> str:
    return (
        f"You run the YouTube channel \"{channel.name}\" ({channel.genre}). A new video just went public.\n"
        f"Video title: {title}\n" + (f"Video topic: {topic}\n" if topic else "") +
        "Write the channel's own first comment under it: ONE short question (under 120 characters) that makes "
        "viewers want to answer in the comments, e.g. asking for their opinion, guess or favourite. "
        f"{_channel_rules(channel)} No links, no hashtags, no 'subscribe', no promises, at most one emoji. "
        "Write it in English.\n"
        "Return JSON only: {\"comment\": \"...\"}"
    )


def _fallback_question(channel) -> str:
    genre = (channel.genre or "").lower()
    if "animal" in genre:
        return "Which animal fact surprised you the most? Tell us below!"
    if "future" in genre or "science" in genre:
        return "Would you want to see this in your lifetime? Why or why not?"
    if "mystery" in genre:
        return "What do you think really happened? Share your theory below!"
    if "history" in genre:
        return "Which part of this story surprised you most?"
    return "What did you think of this one? Tell us below!"


def first_comment_text(channel, title: str, topic: str = "", ai: Callable[[str], dict] | None = None) -> str:
    ai = ai or _default_ai
    try:
        raw = (ai(_first_comment_prompt(channel, title, topic)) or {}).get("comment", "")
        text = clean_reply(raw, title=title, topic=topic)
        if text and "?" in text and len(text) <= 160:
            return text
    except Exception:
        pass
    return _fallback_question(channel)


# ---------------------------------------------------------------- public API

def _channels(channel_ids):
    from .channels import load_channels

    chans = load_channels()
    if channel_ids:
        wanted = {c for c in channel_ids}
        chans = [c for c in chans if c.id in wanted]
    return chans


def _quota_blocked(channel) -> str | None:
    try:
        from .db import active_upload_backoff

        blocked = active_upload_backoff(channel.id)
        if blocked and "quota" in blocked[0].lower():
            return blocked[0][:100]
    except Exception:
        return None
    return None


def _can_manage(channel) -> bool:
    try:
        from .youtube_upload import can_manage

        return can_manage(channel.token_path)
    except Exception:
        return False


def reply_to_new_comments(channel_ids=None, dry_run: bool = False, max_per_channel: int = 8,
                          max_per_video: int = 3, max_per_run: int | None = 4, *,
                          youtube_factory: Callable | None = None, ai: Callable[[str], dict] | None = None,
                          now: datetime | None = None) -> list[str]:
    """Answer the best new comments on each channel's videos of the last 72 hours."""
    messages: list[str] = []
    for channel in _channels(channel_ids):
        try:
            messages.extend(_reply_channel(channel, dry_run, max_per_channel, max_per_video, max_per_run,
                                           youtube_factory or _client, ai or _default_ai, now or _now()))
        except Exception as exc:
            messages.append(f"{channel.id}: comment replies failed: {_http_reason(exc)}")
    return messages


def _reply_channel(channel, dry_run, max_per_channel, max_per_video, max_per_run, youtube_factory, ai, now):
    tag = f"{channel.id}{' [dry run]' if dry_run else ''}"
    if youtube_factory is _client and not _can_manage(channel):
        return [f"{tag}: login cannot post comments (no force-ssl scope); skipped"]
    blocked = _quota_blocked(channel)
    if blocked:
        return [f"{tag}: YouTube quota exhausted today ({blocked}); no replies"]
    conn = _conn()
    try:
        already = replies_today(conn, channel.id, now)
        if already >= max_per_channel:
            return [f"{tag}: daily reply cap reached ({already}/{max_per_channel})"]
        videos = recent_public_videos(conn, channel.id, REPLY_WINDOW_HOURS, now)
        if not videos:
            return [f"{tag}: no video went public in the last {REPLY_WINDOW_HOURS} h"]
        youtube = youtube_factory(channel)
        own = _own_channel_id(youtube)
        states = _video_states(youtube, [v.video_id for v in videos])
        out: list[str] = []
        per_video: list[tuple[RecentVideo, list[Candidate]]] = []
        found = 0
        for video in videos:
            state = states.get(video.video_id)
            if not state or state["privacy"] != "public" or state["comments"] == 0:
                continue
            try:
                threads = _threads(youtube, video.video_id, own)
            except Exception as exc:
                out.append(f"{tag}: {video.video_id}: comments not readable ({_http_reason(exc)})")
                continue
            found += len(threads)
            fresh = prefilter(threads, own, _replied_ids(conn, [t.id for t in threads]))
            if not fresh:
                continue
            fresh = fresh[:MAX_COMMENTS_PER_AI_CALL]
            try:
                verdicts = (ai(_classify_prompt(channel, video, fresh)) or {}).get("items", [])
            except Exception as exc:
                out.append(f"{tag}: {video.video_id}: AI unavailable ({str(exc)[:100]}); try next run")
                continue
            cands, skipped = rank_candidates(fresh, verdicts, title=video.title, topic=video.topic)
            if skipped and not dry_run:
                conn.executemany(
                    "INSERT OR IGNORE INTO comment_skips (comment_id, video_id, channel, reason, skipped_at) "
                    "VALUES (?,?,?,?,?)",
                    [(cid, video.video_id, channel.id, reason, now.isoformat()) for cid, reason in skipped.items()])
                conn.commit()
            for cid, reason in skipped.items():
                out.append(f"{tag}: skip comment {cid} on {video.video_id}: {reason}")
            if cands:
                per_video.append((video, cands))
        chosen = plan_replies(per_video, already_today=already, max_per_channel=max_per_channel,
                              max_per_video=max_per_video, max_per_run=max_per_run)
        posted = 0
        for cand in chosen:
            c = cand.comment
            if dry_run:
                _say(f"[dry run] {channel.id} {c.video_id} reply to ({cand.kind}) {c.text[:120]!r}\n"
                      f"          -> {cand.reply!r}")
                out.append(f"{tag}: would reply on {c.video_id} to {c.text[:60]!r}: {cand.reply!r}")
                continue
            try:
                _insert_reply(youtube, c.id, cand.reply)
            except Exception as exc:
                reason = _http_reason(exc)
                out.append(f"{tag}: reply to {c.id} failed: {reason}")
                if reason == "quotaExceeded":
                    break
                continue
            conn.execute(
                "INSERT OR REPLACE INTO comment_replies (comment_id, video_id, channel, replied_at, reply_text) "
                "VALUES (?,?,?,?,?)", (c.id, c.video_id, channel.id, _now().isoformat(), cand.reply))
            conn.commit()
            posted += 1
            out.append(f"{tag}: replied on {c.video_id}: {cand.reply!r}")
        pending = sum(len(c) for _, c in per_video)
        verb = "would post" if dry_run else "posted"
        out.append(f"{tag}: {len(videos)} recent video(s), {found} comment(s) read, {pending} worth a reply, "
                   f"{verb} {len(chosen) if dry_run else posted} (today {already + (0 if dry_run else posted)}"
                   f"/{max_per_channel})")
        return out
    finally:
        conn.close()


def post_first_comment(video_id: str, channel, title: str, dry_run: bool = False, *, topic: str = "",
                       youtube=None, ai: Callable[[str], dict] | None = None) -> str:
    """Post the channel's own opening question under a video, once per video."""
    try:
        if isinstance(channel, str):
            from .channels import get_channel

            channel = get_channel(channel)
        tag = f"{channel.id}{' [dry run]' if dry_run else ''}"
        conn = _conn()
        try:
            if conn.execute("SELECT 1 FROM first_comments WHERE video_id = ?", (video_id,)).fetchone():
                return f"{tag}: {video_id} already has its first comment"
            text = first_comment_text(channel, title, topic, ai)
            if dry_run:
                _say(f"[dry run] {channel.id} {video_id} first comment -> {text!r}")
                return f"{tag}: would comment on {video_id}: {text!r}"
            youtube = youtube or _client(channel)
            comment_id = _insert_top_comment(youtube, video_id, text)
            conn.execute(
                "INSERT OR REPLACE INTO first_comments (video_id, channel, comment_id, comment_text, posted_at) "
                "VALUES (?,?,?,?,?)", (video_id, channel.id, comment_id, text, _now().isoformat()))
            conn.commit()
            return f"{tag}: first comment on {video_id}: {text!r}"
        finally:
            conn.close()
    except Exception as exc:
        return f"{getattr(channel, 'id', channel)}: first comment on {video_id} failed: {_http_reason(exc)}"


def due_first_comments(channel_ids=None, dry_run: bool = False, max_per_channel: int = 4, *,
                       youtube_factory: Callable | None = None, ai: Callable[[str], dict] | None = None,
                       now: datetime | None = None) -> list[str]:
    """First comment for every video gone public in the last 24 h that has none (cap per channel per day)."""
    now = now or _now()
    factory = youtube_factory or _client
    messages: list[str] = []
    for channel in _channels(channel_ids):
        tag = f"{channel.id}{' [dry run]' if dry_run else ''}"
        try:
            if factory is _client and not _can_manage(channel):
                messages.append(f"{tag}: login cannot post comments; skipped")
                continue
            blocked = _quota_blocked(channel)
            if blocked:
                messages.append(f"{tag}: YouTube quota exhausted today; no first comments")
                continue
            conn = _conn()
            try:
                done_today = first_comments_today(conn, channel.id, now)
                videos = [v for v in recent_public_videos(conn, channel.id, FIRST_COMMENT_WINDOW_HOURS, now)
                          if not conn.execute("SELECT 1 FROM first_comments WHERE video_id = ?",
                                              (v.video_id,)).fetchone()]
            finally:
                conn.close()
            budget = max(0, max_per_channel - done_today)
            if not videos:
                continue
            if budget == 0:
                messages.append(f"{tag}: first-comment cap reached ({done_today}/{max_per_channel})")
                continue
            youtube = factory(channel)
            states = _video_states(youtube, [v.video_id for v in videos])
            for video in videos:
                if budget <= 0:
                    break
                if (states.get(video.video_id) or {}).get("privacy") != "public":
                    continue
                msg = post_first_comment(video.video_id, channel, video.title, dry_run,
                                         topic=video.topic, youtube=youtube, ai=ai)
                messages.append(msg)
                if "failed" not in msg:
                    budget -= 1
                if "quotaExceeded" in msg:
                    break
        except Exception as exc:
            messages.append(f"{tag}: first comments failed: {_http_reason(exc)}")
    return messages


def run(channel_ids=None) -> list[str]:
    """One GitHub run: first comments on videos that just went public, then replies."""
    return due_first_comments(channel_ids) + reply_to_new_comments(channel_ids)


def already_replied(comment_id: str) -> bool:
    try:
        conn = _conn()
        try:
            return conn.execute("SELECT 1 FROM comment_replies WHERE comment_id = ?", (comment_id,)).fetchone() is not None
        finally:
            conn.close()
    except Exception:
        return False


def summary(db_path=None, limit: int = 10) -> list[dict]:
    """Latest replies and first comments, for the dashboard."""
    import sqlite3

    from .config import settings

    conn = sqlite3.connect(db_path or settings.db_path, timeout=30)
    try:
        rows = []
        for sql in ("SELECT channel, replied_at AS at, reply_text AS text, 'reply' AS kind FROM comment_replies",
                    "SELECT channel, posted_at AS at, comment_text AS text, 'first' AS kind FROM first_comments"):
            try:
                rows += [dict(zip(("channel", "at", "text", "kind"), r)) for r in conn.execute(sql)]
            except sqlite3.Error:
                pass
    finally:
        conn.close()
    rows.sort(key=lambda r: r["at"] or "", reverse=True)
    return [{"channel": r["channel"], "when": (r["at"] or "")[:16].replace("T", " "),
             "text": ("📌 first comment: " if r["kind"] == "first" else "↩ reply: ") + (r["text"] or "")}
            for r in rows[:limit]]


if __name__ == "__main__":   # python -m src.comment_replies [--live]
    import sys

    live = "--live" in sys.argv
    for line in due_first_comments(dry_run=not live) + reply_to_new_comments(dry_run=not live):
        _say(line)
