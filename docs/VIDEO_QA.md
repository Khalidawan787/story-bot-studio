# Video QA

Every video is checked after it is rendered and before it may publish
(`src/video_qa.py`, called from `pipeline.run_pipeline`; videos that were
waiting from before are checked in `pending_uploads` before their upload).

| Verdict | What happens |
|---|---|
| **pass** | uploads as usual |
| **review** | status `awaiting_approval`: nothing is published (YouTube, Facebook, TikTok) until a person approves |
| **blocked** | status `quality_failed`: never published; it has to be fixed and made again |

A video is blocked by any **critical** issue, or by 4 or more **major** ones
(per-scene footage flags excepted, see below).

## Checks

| Check | Finds | Severity |
|---|---|---|
| script | stock filler sentences (`TEMPLATE_PHRASES`), the same sentence narrated in several scenes, near-duplicate scenes, a filler or "to be continued" ending | critical / major |
| facts | history channels (`verified_facts` or a history genre): no traceable source; claims the source does not support (> 30 % of scenes: critical, else review); a future year in history; impossible dates such as February 30 | critical / review |
| storyboard | scene times, narration and the footage actually on screen; stock footage whose description shares nothing with its narration; more than half unrelated is critical | major / critical |
| render | missing video or audio stream, silent audio, wrong orientation, aspect ratio, below 1080p, codecs, a Short over 3 minutes, video shorter than its narration | critical / major |
| subtitles | subtitle text against the final narration (< 85 % match), filler in subtitles | major / critical |
| metadata | filler or repeated sentences in title / description, more than 15 hashtags, chapters not at 0:00 / under 10 s / not at a scene start, Pexels footage without credit, history without a source line | critical / major |

The report (every issue with scene, time in the video, evidence and the fix,
plus the storyboard) is saved as `qa_report.json` in the run folder and in the
`video_qa` table.

## Reviewing

- Dashboard → **Video QA**: this PC's videos, and **Load GitHub reports** for the
  daily runs. *Approve* / *Reject* on a video in review; for a GitHub video this
  starts the **Video QA review** workflow, and the next daily run uploads it.
- Command line: `python -m src.cli qa-list` and
  `python -m src.cli qa-review --id 12 --decision approve --note "checked the dates"`.
- GitHub: Actions → Video QA review → Run workflow.

A blocked video cannot be approved.

## What changed at the source

- Long scripts are no longer padded. `_complete_long_script` used to add
  "Part N" scenes and the same stock sentence to every short scene; short scenes
  are now lengthened by the writer with real detail, and older scripts in the
  topic banks have the stock sentences removed when they are loaded.
- Pastveil Mysteries writes from a researched source (`verified_facts: true`),
  like the other fact channels: a Wikipedia article per video, every line
  checked against it, and the source linked in the description.
- Long-video chapters come from the real scene times (`scene_timings.json`,
  written at render) instead of fixed steps.
