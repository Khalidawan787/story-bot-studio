"""Step-by-step Google Cloud setup guide with screenshots.

The steps are fixed text with direct console links. Screenshots are added by
the operator once, by pasting them into the guide page while doing a real
setup, and are then shown for every channel and in the guide file sent to
clients. They live in data/guide/ (not committed: they can show email
addresses).
"""
from __future__ import annotations

import base64
import html
import os
from pathlib import Path

from .config import settings

SHOT_DIR = settings.root / "data" / "guide"
_MAX_BYTES = 6 * 1024 * 1024
_FORMATS = {b"\x89PNG": ("png", "image/png"), b"\xff\xd8\xff": ("jpg", "image/jpeg")}

CONSOLE = "https://console.cloud.google.com"

# The public GitHub Pages site carries the home, privacy and terms pages that
# Google needs on the Branding page before an app can be published
# (scripts/legal_pages.py). One set of links serves every channel's project.
SITE = os.getenv("STATUS_PAGE_URL", "https://YOUR-GITHUB-NAME.github.io/story-bot-studio/").rstrip("/") + "/"
SITE_DOMAIN = SITE.split("//", 1)[-1].split("/", 1)[0]
BRANDING = [
    ("Application home page", SITE),
    ("Application privacy policy link", SITE + "privacy.html"),
    ("Application terms of service link", SITE + "terms.html"),
    ("Authorized domain", SITE_DOMAIN),
]


def _copy(value: str) -> str:
    return f'<code class="cp" title="Click to copy">{html.escape(value)}</code>'

# who: client = the YouTube channel owner, you = the operator, dashboard = this app.
# {q} becomes "?project=<id>" once the channel's project is known.
STEPS = [
    {
        "id": "c1", "who": "client", "title": "Make a new project",
        "link": f"{CONSOLE}/projectcreate", "link_label": "Open: New project",
        "do": "Open the link with your Gmail. In “Project name” type <b>My YouTube Bot</b>. Leave everything else as it is and press <b>Create</b>.",
        "tip": "It takes a few seconds. A bell icon at the top says when it is ready.",
    },
    {
        "id": "c2", "who": "client", "title": "Open “IAM” and press “Grant access”",
        "link": f"{CONSOLE}/iam-admin/iam", "link_label": "Open: IAM",
        "do": "At the top of the page, check that <b>My YouTube Bot</b> is selected. Then press <b>Grant access</b>.",
        "tip": "If another project is shown, click its name at the top and pick My YouTube Bot.",
    },
    {
        "id": "c3", "who": "client", "title": "Add the bot manager as Editor",
        "link": "", "link_label": "",
        "do": "In “New principals” type <b>{email}</b>. In “Select a role” choose <b>Basic → Editor</b>. Press <b>Save</b>.",
        "tip": "This only lets the bot manager set up this one project. It gives no access to your Gmail, files or YouTube.",
    },
    {
        "id": "c4", "who": "client", "title": "Send the Project ID",
        "link": f"{CONSOLE}/home/dashboard", "link_label": "Open: Project dashboard",
        "do": "In the “Project info” box, copy the <b>Project ID</b> (for example <i>my-youtube-bot-123456</i>) and send it to the bot manager. That is all.",
        "tip": "",
    },
    {
        "id": "y1", "who": "you", "title": "Open the client's project",
        "link": f"{CONSOLE}/home/dashboard{{q}}", "link_label": "Open: project",
        "do": "With <b>your</b> Gmail, pick the client's project in the dropdown at the top (search for the Project ID they sent).",
        "tip": "Every next link opens on the project selected at the top, so check it first.",
    },
    {
        "id": "y2", "who": "you", "title": "Turn on YouTube Data API v3",
        "link": f"{CONSOLE}/apis/library/youtube.googleapis.com{{q}}", "link_label": "Open: YouTube Data API v3",
        "do": "Press <b>Enable</b>.",
        "tip": "If it says “Manage” instead, it is already on.",
    },
    {
        "id": "y3", "who": "you", "title": "Create the sign-in screen",
        "link": f"{CONSOLE}/auth/overview{{q}}", "link_label": "Open: Google Auth Platform",
        "do": "Press <b>Get started</b>. App name: <b>Story Bot</b>; support email: yours → <b>Next</b>. Audience: <b>External</b> → <b>Next</b>. Contact email: yours → <b>Next</b>. Tick the agreement → <b>Create</b>.",
        "tip": "",
    },
    {
        "id": "y3b", "who": "you", "title": "Fill the Branding links",
        "link": f"{CONSOLE}/auth/branding{{q}}", "link_label": "Open: Branding",
        "do": "Under <b>App domain</b> paste (click a value to copy it):<br>"
              + "<br>".join(f"{name}: {_copy(value)}" for name, value in BRANDING[:3])
              + f"<br>Under <b>Authorized domains</b> press <b>+ Add domain</b>: {_copy(BRANDING[3][1])}"
              + "<br>Check <b>Developer contact information</b> has your email, then <b>Save</b>.",
        "tip": "Without these Google keeps “Publish app” grey (“complete your configuration on the Branding page”). "
               "Logo stays empty: a logo would make Google ask for a full verification.",
    },
    {
        "id": "y4", "who": "you", "title": "Publish it (In production)",
        "link": f"{CONSOLE}/auth/audience{{q}}", "link_label": "Open: Audience",
        "do": "Under “Publishing status” press <b>Publish app</b> → <b>Confirm</b>. It must say <b>In production</b>.",
        "tip": "Important: left on “Testing”, Google ends the sign-in every 7 days, uploads stop, and Connect shows “Access blocked: … has not completed the Google verification process”. If “Publish app” is grey, the Branding step above is not saved yet; refresh this page after saving.",
    },
    {
        "id": "y5", "who": "you", "title": "Create a Desktop client",
        "link": f"{CONSOLE}/auth/clients/create{{q}}", "link_label": "Open: Create client",
        "do": "Application type: <b>Desktop app</b>. Name: anything. Press <b>Create</b>.",
        "tip": "",
    },
    {
        "id": "y6", "who": "you", "title": "Download the JSON file",
        "link": "", "link_label": "",
        "do": "In the window that opens, press <b>Download JSON</b>. The file is named like <i>client_secret_….json</i>.",
        "tip": "Closed the window? Open “Clients”, click the client's name and use the download icon.",
    },
    {
        "id": "d1", "who": "dashboard", "title": "Upload the JSON to the channel",
        "link": "", "link_label": "",
        "do": "On the channel page, in <b>Separate Google OAuth JSON</b>, choose the downloaded file and press <b>Save Separate Project</b>.",
        "tip": "Step 1 of the setup card turns green.",
    },
    {
        "id": "d2", "who": "dashboard", "title": "Connect YouTube",
        "link": "", "link_label": "",
        "do": "Press <b>Connect &amp; verify</b> and choose the Gmail that <b>owns the YouTube channel</b>.",
        "tip": "If the client is not with you, they can do this on a short screen-share call.",
    },
    {
        "id": "d3", "who": "dashboard", "title": "Pass the “unverified app” screen",
        "link": "", "link_label": "",
        "do": "Press <b>Advanced</b>, then <b>Go to Story Bot (unsafe)</b>.",
        "tip": "Normal for your own app that Google has not reviewed. It is your project, not someone else's. "
               "If instead it says <b>“Access blocked … Error 403: access_denied”</b>, the app is still on Testing: "
               "go back to the Publish step, then press Connect again.",
    },
    {
        "id": "d4", "who": "dashboard", "title": "Pick the channel and allow",
        "link": "", "link_label": "",
        "do": "If the account has several YouTube channels, pick the right one. Tick both permissions and press <b>Continue</b>.",
        "tip": "The dashboard then shows the YouTube channel's name. Check that it is the right one.",
    },
    {
        "id": "d5", "who": "dashboard", "title": "Send to GitHub",
        "link": "", "link_label": "",
        "do": "Press <b>⬆ Send to GitHub</b> on the setup card.",
        "tip": "From the next morning's run, this channel makes and uploads videos by itself.",
    },
]

# Quick mode: the operator signs in to the client's Google account and does it
# all. Same screens as the full guide (so the same screenshots), worded for one
# person, without the IAM hand-over.
QUICK = [
    {
        "id": "q0", "who": "quick",
        "title": "Open a private window and sign in as the client",
        "link": "https://accounts.google.com/", "link_label": "Open: Google sign-in",
        "do": "In Chrome press <b>Ctrl + Shift + N</b> (Incognito), open the link and sign in with the <b>client's Gmail</b>. Open every link below in this same window.",
        "tip": "Google may ask the client for a code on their phone. Have them ready on WhatsApp.",
    },
    {"id": "c1", "title": "Make a new project",
     "do": "Project name: <b>YouTube Bot</b> → <b>Create</b>. Wait for the bell icon to say it is ready.",
     "tip": ""},
    {"id": "y2"}, {"id": "y3"}, {"id": "y3b"}, {"id": "y4"}, {"id": "y5"}, {"id": "y6"},
    {"id": "d1"},
    {"id": "d2", "do": "Press <b>Connect &amp; verify</b>. Google opens: pick the <b>client's Gmail</b> (or “Use another account” and sign in as the client).",
     "tip": "This window is your normal browser, not the Incognito one, so the client's account may need adding here once."},
    {"id": "d3"}, {"id": "d4"}, {"id": "d5"},
]

WHO = {
    "client": "Part 1 — The client does this (2 minutes)",
    "you": "Part 2 — You do this in the client's project (5 minutes)",
    "dashboard": "Part 3 — In this dashboard (2 minutes)",
    "quick": "In the client's Google account (about 6 minutes)",
}
_IDS = {step["id"] for step in STEPS} | {"q0"}


def shot_path(step_id: str) -> Path | None:
    for ext in ("png", "jpg"):
        path = SHOT_DIR / f"{step_id}.{ext}"
        if path.is_file():
            return path
    return None


def save_shot(step_id: str, data: bytes) -> None:
    if step_id not in _IDS:
        raise KeyError(f"Unknown step {step_id}")
    if len(data) > _MAX_BYTES:
        raise ValueError("Screenshot is larger than 6 MB.")
    kind = next((v for magic, v in _FORMATS.items() if data.startswith(magic)), None)
    if not kind:
        raise ValueError("Only PNG or JPG screenshots can be added.")
    delete_shot(step_id)
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    (SHOT_DIR / f"{step_id}.{kind[0]}").write_bytes(data)


def delete_shot(step_id: str) -> None:
    if step_id not in _IDS:
        raise KeyError(f"Unknown step {step_id}")
    path = shot_path(step_id)
    if path:
        path.unlink()


def steps_for(project_id: str = "", email: str = "") -> list[dict]:
    """Steps with links and the operator's email filled in."""
    q = f"?project={project_id}" if project_id else ""
    who = html.escape(email.strip()) if email.strip() else "the bot manager's Gmail"
    rows = []
    for step in STEPS:
        row = dict(step)
        row["link"] = step["link"].replace("{q}", q)
        row["do"] = step["do"].replace("{email}", who)
        row["has_shot"] = shot_path(step["id"]) is not None
        rows.append(row)
    return rows


def quick_steps_for(project_id: str = "") -> list[dict]:
    """The quick (operator-only) steps: full-guide steps re-worded where needed."""
    by_id = {row["id"]: row for row in steps_for(project_id)}
    q = f"?project={project_id}" if project_id else ""
    rows = []
    for override in QUICK:
        base = dict(by_id.get(override["id"], {}))
        base.update({k: v for k, v in override.items()})
        base["link"] = str(base.get("link", "")).replace("{q}", q)
        base.setdefault("tip", "")
        if base.get("who") != "dashboard":
            base["who"] = "quick"
        base["has_shot"] = shot_path(base["id"]) is not None
        rows.append(base)
    return rows


# (label, console path, what to do there) for the setup card, in order.
# Paths after the first take "?project=<id>" so they open on the right project.
QUICK_STEPS = [
    ("New project", "/projectcreate",
     "Name it, press Create, then copy its Project ID into the box above."),
    ("YouTube API", "/apis/library/youtube.googleapis.com", "Press Enable."),
    ("Sign-in screen", "/auth/overview",
     "Get started → app name, support email → External → contact email → agree → Create."),
    ("Branding links", "/auth/branding",
     "Paste the home page, privacy and terms links and the authorized domain below → Save."),
    ("Publish (Audience)", "/auth/audience",
     "Publish app → Confirm → it must say “In production”."),
    ("Create client", "/auth/clients/create",
     "Application type Desktop app → Create → Download JSON."),
    ("All clients (JSON)", "/auth/clients",
     "Only if the download window was closed: open the client → download icon."),
]


def quick_links(project_id: str = "") -> list[tuple[str, str]]:
    """(label, url) in order, for the one-line link bar on the setup card."""
    q = f"?project={project_id}" if project_id else ""
    return [(label, CONSOLE + path + ("" if i == 0 else q)) for i, (label, path, _do) in enumerate(QUICK_STEPS)]


def client_guide_html(email: str) -> str:
    """A single self-contained page for the client: their four steps, with the
    screenshots embedded, ready to send on WhatsApp or email."""
    blocks = []
    for number, step in enumerate((s for s in steps_for(email=email) if s["who"] == "client"), start=1):
        shot = shot_path(step["id"])
        image = ""
        if shot:
            mime = "image/png" if shot.suffix == ".png" else "image/jpeg"
            data = base64.b64encode(shot.read_bytes()).decode("ascii")
            image = f'<img src="data:{mime};base64,{data}" alt="Screenshot for step {number}">'
        link = (f'<a class="btn" href="{step["link"]}" target="_blank" rel="noopener">{step["link_label"]} ↗</a>'
                if step["link"] else "")
        tip = f'<p class="tip">💡 {step["tip"]}</p>' if step["tip"] else ""
        blocks.append(
            f'<section><h2><span>{number}</span>{step["title"]}</h2>'
            f'<p>{step["do"]}</p>{link}{tip}{image}</section>'
        )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect your YouTube channel</title>
<style>
body{{margin:0;font-family:system-ui,'Segoe UI',Arial,sans-serif;background:#f4f6fb;color:#1c2240;line-height:1.55}}
main{{max-width:760px;margin:0 auto;padding:20px 16px 40px}}
h1{{font-size:24px;margin:8px 0 4px}} .lead{{color:#4a5275;margin:0 0 18px}}
section{{background:#fff;border:1px solid #dfe3f0;border-radius:14px;padding:16px 18px;margin:0 0 16px}}
h2{{font-size:18px;margin:0 0 8px;display:flex;gap:10px;align-items:center}}
h2 span{{flex:0 0 30px;height:30px;border-radius:50%;background:#3d5afe;color:#fff;display:grid;place-items:center;font-size:15px}}
p{{margin:6px 0}} .tip{{font-size:14px;color:#5b6283}}
.btn{{display:inline-block;margin:8px 0 4px;background:#3d5afe;color:#fff;text-decoration:none;padding:9px 14px;border-radius:10px;font-weight:600}}
img{{display:block;max-width:100%;height:auto;margin-top:12px;border:1px solid #dfe3f0;border-radius:10px}}
</style></head><body><main>
<h1>Connect your YouTube channel</h1>
<p class="lead">Four short steps on a computer, about 2 minutes. Sign in to Google with the Gmail that owns your YouTube channel first.</p>
{''.join(blocks)}
<p class="tip">Nothing here shares your password. You can remove the access at any time from the same IAM page.</p>
</main></body></html>"""
