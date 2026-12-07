"""The line of next videos: topics the owner (or the SEO Expert) wants made next.

The line lives in data/topic_queue.json on the main branch, so a topic queued
on the dashboard reaches the GitHub runs: the dashboard writes it there through
the GitHub API (gh CLI). Each daily run takes the first waiting topic of the
right kind for a channel before it looks at competitors or the topic bank, and
records it as used in the bot's database (topic_queue_used), which travels with
the bot's state, so main never has to change when a topic is used.

Item: {"id", "channel", "title", "hook", "kind": short|long|any,
       "source": owner|seo|competitor|reference, "from_title", "ratio", "added_at"}
A "reference" item (reference_video.py, a video the owner sent a link to) also
carries "ref": the analysis and our plan, which go to the script writer.
"""
from __future__ import annotations

import base64
import json
import sqlite3
import subprocess
import uuid
from datetime import datetime, timezone

from .config import settings

QUEUE_FILE = settings.root / "data" / "topic_queue.json"
REPO_PATH = "data/topic_queue.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _file() -> dict:
    try:
        return json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load(db_path=None) -> list[dict]:
    """The owner's topics (main branch file) first, then the SEO Expert's own
    picks (topic_queue_auto in the bot's database, written by the GitHub runs).
    A pick the owner took out is listed under "skip" in the file."""
    data = _file()
    skip = set(data.get("skip", []))
    items = [i for i in data.get("items", []) if isinstance(i, dict) and i.get("id")]
    try:
        conn = _conn(db_path)
        try:
            items += [dict(r) | {"auto": True} for r in conn.execute("SELECT * FROM topic_queue_auto ORDER BY added_at")]
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return [i for i in items if i["id"] not in skip]


def add_auto(channel_id: str, title: str, hook: str = "", kind: str = "any", source: str = "seo",
             from_title: str = "", ratio: float = 0) -> bool:
    """The SEO Expert puts its own pick in the line (runs on GitHub; no git push needed)."""
    title = " ".join(title.split())[:200]
    if not title:
        return False
    conn = _conn()
    try:
        if conn.execute("SELECT 1 FROM topic_queue_auto WHERE channel = ? AND lower(title) = lower(?)",
                        (channel_id, title)).fetchone():
            return False
        conn.execute("INSERT INTO topic_queue_auto (id, channel, title, hook, kind, source, from_title, ratio, added_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     ("a" + uuid.uuid4().hex[:9], channel_id, title, " ".join(hook.split())[:300],
                      kind if kind in ("short", "long") else "any", source, from_title[:200],
                      round(float(ratio or 0), 2), _now()))
        conn.commit()
        return True
    finally:
        conn.close()


def waiting_count(channel_id: str, source: str | None = None) -> int:
    done = used()
    return sum(1 for i in load() if i.get("channel") == channel_id and i["id"] not in done
               and (source is None or i.get("source") == source))


def _dump(items: list[dict], skip: list[str] | None = None) -> str:
    return json.dumps({"_note": "Next videos, written by the dashboard. The daily GitHub run makes them "
                                "in order; used ones are recorded in the bot's database.",
                       "items": items, "skip": skip or []}, indent=1, ensure_ascii=False) + "\n"


# ------------------------------------------------------------ used (state)

def _conn(db_path=None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS topic_queue_used (
        id TEXT PRIMARY KEY, channel TEXT, used_at TEXT, kind TEXT, our_title TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS topic_queue_auto (
        id TEXT PRIMARY KEY, channel TEXT, title TEXT, hook TEXT, kind TEXT, source TEXT,
        from_title TEXT, ratio REAL, added_at TEXT)""")
    return conn


def used(db_path=None) -> dict[str, dict]:
    try:
        conn = _conn(db_path)
    except sqlite3.Error:
        return {}
    try:
        return {r["id"]: dict(r) for r in conn.execute("SELECT * FROM topic_queue_used")}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def view(channel_id: str, db_path=None) -> list[dict]:
    """The channel's line with each item's state (waiting / used and its title)."""
    done = used(db_path)
    rows = []
    for item in load(db_path):
        if item.get("channel") != channel_id:
            continue
        row = dict(item)
        hit = done.get(item["id"])
        row["state"] = "used" if hit else "waiting"
        row["used_at"] = (hit or {}).get("used_at", "")
        row["our_title"] = (hit or {}).get("our_title", "")
        rows.append(row)
    rows.sort(key=lambda r: (r["state"] == "used", r.get("added_at", "")))
    return rows


_TAKEN: set[str] = set()   # handed out in this process (a Short and a long video of one run)


def take(channel, kind: str) -> dict | None:
    """The first waiting topic of this kind for the channel. It counts as used once
    its script is written (record_used); a script that fails leaves it in line."""
    done = used()
    # Fresh news (breaking.py) goes first: it is worth most in its first hours.
    for item in sorted(load(), key=lambda i: i.get("source") not in ("breaking", "anniversary")):
        if item.get("channel") != channel.id or item["id"] in done or item["id"] in _TAKEN:
            continue
        if item.get("kind", "any") not in ("any", kind):
            continue
        _TAKEN.add(item["id"])
        return item
    return None


def record_used(item_id: str, channel_id: str, kind: str, our_title: str) -> None:
    conn = _conn()
    try:
        conn.execute("INSERT OR REPLACE INTO topic_queue_used (id, channel, used_at, kind, our_title) "
                     "VALUES (?, ?, ?, ?, ?)", (item_id, channel_id, _now(), kind, our_title[:200]))
        conn.commit()
    finally:
        conn.close()


def as_idea(item: dict) -> dict:
    """The shape competitors.next_idea returns, so the daily run can use it the same way."""
    return {"video_id": f"queue:{item['id']}", "title": item.get("from_title") or item["title"],
            "ratio": float(item.get("ratio") or 0), "queue": item,
            # Their title is checked against ours for competitor and reference topics.
            "own": item.get("source") not in ("competitor", "reference")}


def brief(item: dict) -> str:
    """The instruction added to the script prompt for a queued topic."""
    if item.get("source") == "competitor" and item.get("from_title"):
        from .competitors import inspiration_brief

        return inspiration_brief({"title": item["from_title"], "ratio": float(item.get("ratio") or 1)})
    if item.get("source") == "reference":
        from .reference_video import brief as reference_brief

        return reference_brief(item)
    if item.get("source") == "breaking":
        return (f"\nMAKE THIS SHORT ABOUT TODAY'S NEWS: {item['title']}.\n"
                f"The news, as reported: {item.get('from_title', '')}\n"
                "State only what the news says plus well-established background facts; never invent numbers, "
                "names, quotes or details. Say it is new (\"scientists just...\", \"this week...\").\n")
    if item.get("source") == "repurpose":
        return (f"\nMAKE THIS SHORT ({item['title']}) from one part of our long video "
                f"\"{item.get('from_title', '')}\". The part and its hook: {item.get('hook', '')}\n"
                "Use only the facts in that part. The Short must make sense on its own: give the context in the "
                "first line, tell the whole part with its payoff, and in the last line say the full story is in "
                "the long video on the channel.\n")
    if item.get("source") == "anniversary":
        return (f"\nMAKE THIS SHORT ABOUT A HISTORICAL EVENT WHOSE ANNIVERSARY IS IN A FEW DAYS: {item['title']}.\n"
                f"{item.get('hook', '')}\n"
                "Mention the date and how many years ago it was in the opening. Only well-established facts.\n")
    who = "the channel's SEO analysis chose it" if item.get("source") == "seo" else "the channel owner chose it"
    text = f"\nMAKE THIS VIDEO ABOUT ({who}): {item['title']}.\n"
    if item.get("hook"):
        text += f"Open with this hook, in your own words: {item['hook']}\n"
    text += "Keep it true and inside the channel's rules; you may improve the title wording.\n"
    return text


# ------------------------------------------------------------ dashboard side

def _repo() -> str:
    url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=settings.root,
                         capture_output=True, text=True).stdout.strip()
    return url.rstrip("/").removesuffix(".git").split("github.com")[-1].lstrip(":/")


def _gh(args: list[str], stdin: str | None = None) -> str:
    # Story Bot Studio: gh on this PC is also signed in to another bot's account,
    # so every call goes as this bot's own account, Khalidawan787 (CLAUDE.md).
    import os

    env = dict(os.environ)
    token = subprocess.run(["gh", "auth", "token", "--user", "Khalidawan787"], capture_output=True,
                           text=True, timeout=30).stdout.strip()
    if token:
        env["GH_TOKEN"] = token
    out = subprocess.run(["gh", *args], cwd=settings.root, input=stdin, capture_output=True,
                         text=True, encoding="utf-8", timeout=60, env=env)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip()[:300])
    return out.stdout


def _save_everywhere(items: list[dict], message: str, skip: list[str] | None = None) -> str:
    """Write the line here and on GitHub's main branch (where the runs read it)."""
    text = _dump(items, skip if skip is not None else _fresh_skip)
    QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    QUEUE_FILE.write_text(text, encoding="utf-8")
    repo = _repo()
    sha = ""
    try:
        sha = json.loads(_gh(["api", f"repos/{repo}/contents/{REPO_PATH}?ref=main"])).get("sha", "")
    except RuntimeError:
        pass  # first topic: the file is created
    body = {"message": message, "branch": "main",
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}
    if sha:
        body["sha"] = sha
    _gh(["api", "-X", "PUT", f"repos/{repo}/contents/{REPO_PATH}", "--input", "-"], json.dumps(body))
    # Keep the local checkout in step so a later git pull/commit does not clash.
    subprocess.run(["git", "pull", "-q", "--ff-only"], cwd=settings.root, capture_output=True)
    return repo


_fresh_skip: list[str] = []


def _fresh_from_github() -> list[dict]:
    """GitHub's copy wins: another PC may have changed the line."""
    global _fresh_skip
    try:
        raw = json.loads(_gh(["api", f"repos/{_repo()}/contents/{REPO_PATH}?ref=main"]))
        data = json.loads(base64.b64decode(raw["content"]).decode("utf-8"))
    except Exception:
        data = _file()
    _fresh_skip = list(data.get("skip", []))
    return [i for i in data.get("items", []) if isinstance(i, dict) and i.get("id")]


def add(channel_id: str, title: str, hook: str = "", kind: str = "any", source: str = "owner",
        from_title: str = "", ratio: float = 0, extra: dict | None = None, first: bool = False) -> str:
    """extra: more fields kept on the item (a "reference" topic's analysis, "ref").
    first: put it ahead of the channel's other waiting topics."""
    title = " ".join(title.split())[:200]
    if not title:
        raise ValueError("A topic needs a title.")
    items = _fresh_from_github()
    if any(i.get("channel") == channel_id and i.get("title", "").lower() == title.lower() for i in items):
        return f"'{title[:60]}' is already in the line."
    item = {"id": uuid.uuid4().hex[:10], "channel": channel_id, "title": title,
            "hook": " ".join(hook.split())[:300], "kind": kind if kind in ("short", "long") else "any",
            "source": source, "from_title": from_title[:200], "ratio": round(float(ratio or 0), 2),
            "added_at": _now()} | {k: v for k, v in (extra or {}).items() if k not in ("id", "channel", "title")}
    if first:
        at = next((n for n, i in enumerate(items) if i.get("channel") == channel_id), len(items))
        items.insert(at, item)
    else:
        items.append(item)
    repo = _save_everywhere(items, f"Next video for {channel_id}: {title[:60]}")
    return f"'{title[:60]}' is in the line on GitHub ({repo}); the next daily run for this channel makes it."


def remove(item_id: str) -> str:
    items = _fresh_from_github()
    keep = [i for i in items if i.get("id") != item_id]
    if len(keep) == len(items):
        # One of the SEO Expert's own picks: it lives in GitHub's database, so the
        # file tells the runs to skip it.
        _save_everywhere(items, "SEO pick taken out of the line", skip=sorted(set(_fresh_skip) | {item_id}))
        return "Topic taken out of the line."
    _save_everywhere(keep, "Topic taken out of the line")
    return "Topic taken out of the line."


def move_up(item_id: str) -> str:
    items = _fresh_from_github()
    for n, item in enumerate(items):
        if item.get("id") == item_id:
            same = [k for k in range(n) if items[k].get("channel") == item.get("channel")]
            if not same:
                return "It is already first."
            k = same[-1]
            items[k], items[n] = items[n], items[k]
            _save_everywhere(items, "Topic moved up the line")
            return "Moved up."
    return "That topic is not in the line."
