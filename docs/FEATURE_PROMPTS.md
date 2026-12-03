# Feature prompts for other bots

Each section is one prompt for an AI coding assistant working in another bot's
codebase. Copy the text under a heading as it is. Every prompt asks the assistant
to read the codebase first and adapt the idea to it; none assumes this bot's file
names. Do them one at a time, in this order where they depend on each other:
1 → 2 → 3, then any of the rest.

---

## 1. Video Quality Assurance gate (nothing publishes without passing)

```
Add a mandatory Video QA step between "video rendered" and "video published".
First read how this bot writes scripts, renders, builds metadata and uploads, and
tell me where the gate will sit before you write code.

Build real automated checks (not a cosmetic checklist), each returning issues with
severity (critical / review / major / minor), scene number, time in the video,
evidence and the fix:
- Script: stock filler sentences reused across videos, the same sentence narrated in
  more than one scene, near-duplicate scenes, an ending that trails off.
- Facts (for history / documentary / true-crime content): the script must come from a
  traceable source (e.g. a Wikipedia article) and every dated or named claim is checked
  against it; no source = critical; unsupported claims = human review (critical if more
  than 30% of scenes); a future year in history and impossible dates (Feb 30) = critical.
- Storyboard: record each scene's start time, narration and the footage actually on
  screen; flag footage whose description shares nothing with its narration; more than
  half unrelated = critical.
- Render (ffprobe/ffmpeg): video and audio streams present, audio not silent
  (volumedetect), orientation, 16:9 or 9:16, at least 1080p, H.264/AAC, video not
  shorter than the narration, Shorts at most 3 minutes.
- Subtitles: text matches the final narration (difflib ratio >= 0.85).
- Metadata: no filler or repeated sentences, at most 15 hashtags, chapters start at
  0:00, are >= 10 s apart and match real scene starts, stock footage is credited,
  history videos carry their source link.

Verdict: any critical, or 4+ majors = blocked (never published anywhere, including
cross-posting); any review item = held for a human (approve / reject); else pass.
Save the full report as JSON next to the video and in a database table. Add a
dashboard page listing reports with their issues and the storyboard, with Approve /
Reject for held videos; a blocked video can never be approved.

Also fix the causes, not only detect them: remove any code that pads scripts with
stock sentences, and build YouTube chapters from the real scene timings written at
render time (not fixed intervals).

Test: run every check on real past scripts and synthetic renders (silent audio,
640x360, filler sentence, Feb 30, 28 hashtags, unrelated footage) and show me the
verdicts. Calibrate so good videos pass; report false positives you find.
```

## 2. Re-edit instead of discarding a failed video

```
Depends on the Video QA gate. When a video is blocked ONLY because stock footage
does not match its narration, do not drop it: make the flagged scenes again with a
picture generated from that scene's own line (no stock), keep every other scene and
the narration, re-join, and run QA again. At most 2 re-edits, then it stays blocked.
Anything else (facts, script, render problems) is not re-edited. Keep a small state
file in the run folder (attempts, scenes excluded from stock) so a resumed render
honours it. Test with a real blocked report: show which scenes it would remake and
that passing videos are untouched.
```

## 3. Bot-to-bot API with keys, permissions and per-channel access

```
Give this bot an HTTP API so other bots can read and manage it, and let it connect to
other bots' APIs.
- Dashboard tab "Bot API": create keys with a name, permissions (read / write) and the
  channels the key may use (tick boxes + "All channels, new ones too"). Requests are
  checked against a SHA-256 hash; also keep the key so a Copy button can fetch it on
  demand (never put it in the HTML or the session cookie). Revoke and Delete buttons.
- Endpoints under /api/v1 with "Authorization: Bearer <key>": GET /api/v1 (no key:
  name, version, endpoint list), /status, /channels (only the key's channels), a
  channel's videos and topics, POST topics (optionally build the video), POST generate,
  POST a video's title/description/tags (check the video belongs to that channel and
  respect YouTube limits), GET job status. A channel the key was not given is neither
  listed nor reachable (404).
- "Connected bots": add another bot by name, URL and key, Test (calls /api/v1 and
  /api/v1/status), Remove, and a helper call(name, method, path, body).
- Never return tokens or passwords of any platform. Write docs/BOT_API.md with the
  contract so another bot can implement the same endpoints.
Test with a real server: no key 401, read key on write 403, other channel 404, revoked
401, connect the bot to itself and call it.
```

## 4. AI SEO Expert (on real data)

```
Add an "SEO Expert" tab, per channel.
Data it must use: the channel's latest uploads (YouTube Data API: titles, tags,
descriptions, views), YouTube Analytics when the channel has connected it (per video
views, minutes watched, average view duration and % watched, retention curve and where
viewers drop, the search terms viewers used, traffic sources; try impressions/CTR and
say clearly if the API refuses), YouTube search suggestions as free keyword demand
(suggestqueries.google.com, client=firefox, ds=yt; it shows demand, not volume), and
competitors' best recent videos if the bot tracks competitors.
Features: a channel audit (score, strengths, problems with evidence and fix, keywords
with intent, title formulas, next topics with a first-line hook, each addable to the
topic bank) and per-video optimisation (3 titles under 70 chars, description whose
first 150 chars carry the keyword, 10-15 tags under 480 chars, 3 hashtags). Apply only
the ticked parts on YouTube; always keep source and credit lines; strip stock filler
sentences. Use the stronger model available for this. Every applied change is recorded
with the video's views, and 7 days later views per day after vs before is shown
(better / worse / same). The model must name videos by title and say when data is
missing instead of guessing; hooks and topics must be truthful (no conspiracy framing,
speculation as a question).
```

## 5. Autopilot: SEO, thumbnails and cleanup without clicking

```
Run once a day per channel inside the scheduled job (and from a "Run now" button):
pick public videos at least 3 days old that do worse than the channel's median views
per day and were not changed in the last 30 days; give the 2 weakest new SEO (from the
SEO Expert), 1 a new thumbnail (from the thumbnail designer, only if it passes the
thumbnail check and its shape fits the video), clean stock filler sentences out of up
to 10 descriptions (no AI), and measure changes that are a week old. Log everything;
show the log on the SEO tab; one daily summary notification. Switch off with an env
setting (all, SEO only, thumbnails only, skip channels). Before enabling, run it on ONE
video live and show me the before/after on YouTube.
```

## 6. Thumbnail Studio + thumbnail verification

```
Thumbnail Studio tab: pick a video, design 1-3 cards in the channel's own style from
its title and an optional direction, "Redraw with my text" (same picture, edited
headline, no new AI image), "Set on YouTube" (refuse if the card fails the check or a
16:9 card would go on a Short or the reverse).
Verification: store every card the bot sets, as made (do NOT resize a 9:16 card to
16:9). Once the video is public, compare what YouTube shows with the stored card: for
Shorts use i.ytimg.com/vi/<id>/sardefault.jpg (what the Shorts shelf shows), for long
videos mqdefault.jpg; if different, set the stored card again after confirming it was
made for this channel and the video is on this login's channel; max 4 tries per video.
A card with no picture (image service down) must never be uploaded: hold the video and
retry later.
```

## 7. Competitor hook analysis

```
From the competitors' best videos of the last 30 days (views per day vs their usual,
title, start of description, tags, all public data) produce: hook patterns and why they
work, title formulas, thumbnail text styles, gaps nobody covers, what underperforms,
and 8 original hooks + titles for us, each addable to the topic bank. Never copy a
title, line or thumbnail; hooks must be true. Store and show the latest analysis.
```

## 8. Sound design

```
Add hits, transitions and an ambient bed under the narration, synthesised with ffmpeg
(lavfi noise, sine sweeps, envelopes) so there is nothing to download or license. A
palette per channel style (e.g. boom + whoosh + machine hum; boom + deep whoosh + wind;
sparkle + pop for cartoons), placed from the real scene timings: a hit on the first
frame, a transition 0.35 s before each cut, a bed at about -32 dB with fades. Mix before
the background music; the narration level must not change by more than ~1 dB. Test on a
synthetic video and show the levels and a waveform.
```

## 9. Motion graphics with Remotion

```
Add a remotion/ project (React) rendering transparent overlays (VP8 WebM,
yuva420p) from JSON props: HookTitle (the hook's words pop in, key word in the
channel's accent colour, top of frame), YearCounter (counts to the year a scene is
about, for future/science channels), Timeline (a marker travelling to a past year,
for history). Choose at most 3 overlays per video, lay them over the scene clips with
ffmpeg before the scenes are joined, and skip silently if Node/Remotion fails. Pin
exact versions, bundle OFL fonts with their licences, add Node + npm ci + `npx remotion
browser ensure` to the CI workflow. Note Remotion's licence (free for individuals and
companies up to 3 people). Show me a frame of each overlay.
```

## 10. Cartoon channels: animate, never stock

```
If a channel is a cartoon/doodle channel, it must never receive real stock footage
(check any "stock footage for all channels" setting) and its scenes should be animated
in layers: cut the character from the picture, move background and character
separately (camera drift, breathing, bob, a squash on landing) with themed floating
sprites. Render one test scene and show me 4 frames.
```

## 11. Phone notifications with Approve / Reject

```
Send Telegram messages (bot token + chat id in .env; dashboard card: save token,
"Connect & test" finds the chat from getUpdates and sends a test message, "Send to
CI"): video uploaded (link), held for review (top issues + Approve / Reject inline
buttons), blocked (reason), daily autopilot summary, /status on request. The scheduled
job reads button presses with getUpdates at its start (offset saved with the bot's
state) so an approval uploads in the same run. Obey only the owner's chat id; a
blocked video cannot be approved. Test with a fake Telegram API: owner approve works,
stranger ignored, blocked refused, /status answers.
```

## 12. Small guards worth copying

```
- Duplicate guard: before every upload read the channel's own upload list once per run
  (private and scheduled included) and block a title that matches an existing one
  (ignore the "| Channel" suffix, hashtags, emoji; same words in another order count).
- Never lose a waiting long video: keep every file name the uploader needs in the CI
  artifact list, and treat a missing thumbnail as "make it again", not "files lost".
- Free image allowance: when a free AI image service charges per request, use the
  cheaper model for scene pictures and the better one for thumbnails; remove retired
  models from the fallback list; send each model only the parameters it accepts.
- Dashboard: tabs in a left sidebar on wide screens; on top of each channel show its
  Gmail, quota project, uploads today / limit, connection and other platforms.
```

---

# Added later (13-18)

## 13. Channel Guardian (an "AI human" that watches every channel)

```
Add a Channel Guardian that runs inside the scheduled job (after uploads) and from a
"Check now" button, and looks at every channel like a person on duty. First read how
this bot stores videos, runs, analytics and comments, and tell me what each watcher
will read before writing code.
Watchers, each producing findings (severity critical / warn / info, channel, title,
detail, what was done), de-duplicated by a key so the same problem is one row that
updates "last seen" and closes itself when it is gone:
- Health: uploads paused by a quota/backoff, a login that stopped working.
- Runs: the last scheduled runs failed (CI API with the run's own token).
- Videos: blocked by QA, stuck "waiting to upload" over 2 days (retry the upload
  once by itself), held for approval over 1 day (remind).
- Thumbnails: YouTube shows a different picture than the stored card (set it again).
- Analytics: a day with zero views, views down to under 40% of the usual, or a
  spike (then add a follow-up topic about that video to the topic bank).
- Comments: new comments only (the first run only records a baseline, at most 5 per
  run), classified by the AI as question / praise / spam / abuse; draft a short,
  true reply.
- Competitors: a video doing 5x their usual within 3 days of publishing.
Small, safe fixes are done alone and logged. Anything public or risky (reply to a
comment, hide a comment as held for review, pause or resume uploads) becomes a
pending action that the owner approves or rejects, on the dashboard or with
Telegram buttons (callback g:approve:<id> / g:reject:<id>, owner's chat only).
New warn/critical findings go to the phone once; a short daily report goes once a
day in the evening. Dashboard tab "Guardian": waiting decisions first, open
findings, resolved ones folded. Switch off with an env setting.
Test with a fake YouTube and a fake Telegram: first run sends no old comments,
a stuck video is retried, a spam comment asks before hiding, approve runs it once.
```

## 14. Thumbnail health check and automatic fix

```
Add a thumbnail health check for every public video of each channel: fetch what
YouTube shows (sardefault.jpg for Shorts, mqdefault.jpg for long videos) and label
it: OK, the auto frame YouTube picked (no custom card), a card of the wrong shape,
a card with no picture (blank or nearly one colour), text cut off, or a different
card than the one we stored. Save the result per video with a time.
Fix: if we stored the card made for this video, set it again; otherwise design a
new one in the channel's style from the video's current title and set it, only if it
passes the card check and its shape fits the video. At most 3 fixes per channel per
day in the scheduled job, plus a "Fix all" button. Show the health as a small table
on the Thumbnail tab (picture, label, Fix button).
```

## 15. Why do competitor videos get views? (one-video analysis)

```
On the Competitors tab, under each competitor video add "Analyse". It reads the
public data (title, description, tags, views, views per day vs that channel's usual,
publish date, length) and the thumbnail image (send the image to a vision model)
and returns: the hook (title + thumbnail together), the curiosity or emotion used,
thumbnail layout (text words, colours, focus, faces present yes/no), the SEO
(keywords in title / first lines / tags), length and timing, and 3 lessons we can
use, plus 3 original title + hook ideas for our channel, each addable to the topic
bank or made into a video with one click.
Rules: never identify a real person from their face (describe only "a person"),
never copy their title, lines or picture, hooks must be true. Use published_at for
age, not a "3d ago" text. Keep the last analysis per video so a reload does not
call the AI again.
```

## 16. Telegram setup when the PC's network blocks Telegram

```
Some owners' networks block api.telegram.org, so the dashboard's "Connect & test"
cannot reach Telegram. Add a CI workflow (manual run) that restores the private
settings, calls getMe, reads getUpdates for private chats (the owner pressed Start
on their own bot) and sends that chat a test message that contains its chat ID.
The CI log is public: print the bot name only, mask the chat ID (::add-mask::) and
never print the token. Dashboard card: "Find my chat from CI" starts it; the owner
reads the ID on the phone and pastes it; "Send to CI" updates the secret. If no
message was found, say exactly: open YOUR bot (not BotFather), press Start, run again.
```

## 17. Simpler, automatic dashboard

```
Make the dashboard say what the bot does by itself instead of asking the owner:
- Every platform's setup (YouTube, TikTok, Facebook, Analytics...) lives inside that
  platform's own tab, not in a separate Setup menu; old links open that tab.
- On the SEO, Thumbnail and Competitors tabs, each automatic job shows a
  "Automatic" label with when it last ran and what it changed, and only a small
  "now" button; remove long explanations and walls of text.
- The SEO Expert picks topics by itself: once a week a channel audit, and each day
  it adds its best new topic (with a first-line hook) to the topic bank, so the
  owner does not have to choose. QA checks and fixes; the owner only approves held
  videos.
- Thumbnail Studio must not reload the whole page for each card: show progress and
  the result in place.
Check every tab on a wide and a phone-sized screen with screenshots.
```

## 18. Small fixes worth copying

```
- Animated hook over the opener: if the video starts with a preview/teaser, put the
  animated hook title over that opener, not on the first scene behind it (and do not
  also burn a static title there).
- Year counter fallback: if no scene names a year, use the year in the title on
  scene 2.
- Keep the scene timings file when cleaning a run folder and in the CI artifact, so
  chapters and QA can be built after a resumed run.
- History channels with "verified facts" on must pick topics from their own genre
  only (filter the source articles by genre before choosing).
```

---

# Added later (19-23)

## 19. Line of next videos (dashboard → CI), filled by the owner and by the SEO Expert

```
Add a "Next videos" line per channel that the scheduled CI job reads, so a topic
chosen on the dashboard (or by the AI SEO Expert) becomes the next video even when
the PC is off. First read how the daily job picks a topic (topic bank, competitor
ideas, trends) and tell me where the line will plug in.
- Owner's items live in a JSON file on the main branch (e.g. data/topic_queue.json:
  id, channel, title, hook, kind short|long|any, source owner|seo|competitor,
  from_title, ratio, added_at, plus a "skip" list). The dashboard writes it through
  the GitHub contents API (gh api PUT with the file's sha), then git pull --ff-only.
  Always re-read GitHub's copy before changing it (another PC may have edited it).
- The SEO Expert's own picks are rows in a table in the bot's state database
  (written by the CI run itself, no git push needed). One pick a day from its
  latest audit's topics, at most 3 waiting per channel.
- Used items are recorded in a state table (id, channel, used_at, kind, our_title)
  only after the script is written, so a failed script leaves the topic in line;
  remember items handed out in this process so one run does not use an item twice.
- Order: owner's items, then SEO picks, then competitor hot topics, then the
  channel's own list. For a fact-checked history channel the queued title must
  still match a Wikipedia article; if not, mark it used with the reason.
- The CI restore step must keep main's copy of the file over the state branch's
  copy (git checkout HEAD -- data/topic_queue.json after unpacking state).
- The prompt brief says who chose the topic; for a competitor's subject reuse the
  "subject only, never copy their title or lines" brief. Our title may improve the
  wording; do not reject our draft for being similar to our own queued title.
- Dashboard card on the Competitors tab: add (topic, hook, Short/Long), list with
  state (waiting #n / made + our title), move up, remove (removing an SEO pick adds
  its id to "skip"). "Add to line" buttons on each competitor video, on the SEO
  audit's topics and on a video analysis.
Test: add a test topic, see it on GitHub, take() it as the CI would, remove it.
```

## 20. "What the SEO Expert did" activity log with results

```
On the SEO tab add a card that shows, day by day, everything the automatic SEO
work did on this channel: new title (old one struck through, new one bold, which
fields changed, views and views/day at that moment), new thumbnail (with the video
picture), filler removed from a description, topic put in the line, audit run,
thumbnail fixes. Each change shows its 7-day result (views/day after vs before:
better / same / worse) or "result on <date>". Totals at the top.
The real work happens in CI, so read CI's state database: download it from the
state branch in a background thread when the local copy is older than an hour
(write to a .part file, then rename) and fall back to the local database.
```

## 21. Guardian: is each channel still making videos?

```
Add a production watcher to the channel Guardian: per channel per UTC day, read the
run log and the videos table; if nothing was made today and at least 2 builds
failed, report "No video made today: N builds failed" with the last error; if
nothing ran or finished by 14:00 UTC, report "No video made today". One finding per
channel per day (key includes the date) so the phone gets it once.
Also: for failed CI runs only count the latest finished run of each workflow (a
failure fixed by a later run is history) and ignore hand-run setup workflows.
Test on real state: the channel that made nothing is reported, the others are quiet.
```

## 22. Hand waiting videos to YouTube Studio when the API quota is the bottleneck

```
YouTube's Data API allows about 5 uploads a day per project; the website has no such
quota. Add a manual CI workflow "Studio export" (input: channel) that, for the video
ids listed in data/studio_manual.json (main branch), gets each video back from the
kept artifacts (download each artifact once, newest first, until all are found),
writes the exact title / description / tags the bot would use plus a suggested
schedule time in the owner's time zone (times between the bot's own release times),
and uploads EACH video as its own small artifact (a matrix job), so a slow or
unstable connection only re-downloads one video. The uploader must skip every id in
data/studio_manual.json (mark it "studio_manual") so the bot never uploads it too;
the export must not touch the bot's state. Keep main's copy of the list when state
is restored.
```

## 23. Fixes worth copying

```
- Cleanup after a render must keep the file a long video uploads from (e.g.
  video_with_end_screen.mp4); deleting it lost every long video that had to wait
  for the next day's upload quota.
- Shared free image allowance (Cloudflare Workers AI 10,000 neurons/day): the
  automatic SEO/thumbnail and Guardian steps run with CLOUDFLARE_OFF=1 so the
  allowance is left for the videos (a cartoon channel cannot render without it).
- Pollinations' keyless endpoint answers 402 when busy and its free images are
  blurry and watermarked: never use them for a channel's scenes.
- An AI thumbnail headline that stays off-style after its size corrections: try the
  headline taken from the video title on the same picture and keep the better card.
- AI titles returned in lower case get Title Case (keep words that already carry a
  capital, like DNA or 2045, and small words like "of", "by").
- The automatic SEO leaves alone any video changed in the last 30 days, whatever
  was changed, so each change can be measured on its own.
- A history channel with no subject list of its own must get a genre brief (e.g.
  "real historical mysteries"), not a default "heroes and sports stars" one.
```
