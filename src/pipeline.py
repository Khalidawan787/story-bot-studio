from __future__ import annotations

from datetime import datetime
import json

from pathlib import Path

from .config import settings
from .db import active_upload_backoff, apply_upload_error_backoff, approval_mode_enabled, save_video, set_drive_url
from .models import Lesson, RenderedAssets, Scene
from .music import add_background_music
from .quality import inspect_video
from .seo import build_metadata
from .subtitles import generate_subtitles
from .tts import generate_voice, generate_voice_with_marks, prosody_for
from .video import render_video, validate_rendered_video
from .visuals import create_thumbnail, resolve_scene_image


def _cleanup_run(run_dir: Path) -> None:
    """Delete big disposable render files; keep the final video, thumbnail, subtitles."""
    # scene_timings.json gives a video uploaded later its real chapters, and the
    # QA report stays with the video it describes (both a few KB).
    # video_with_end_screen.mp4 is the file a long video uploads from; deleting it
    # lost every long video that had to wait for the next day's quota.
    keep = {"video.mp4", "video_with_end_screen.mp4", "thumbnail.jpg", "subtitles.srt",
            "scene_timings.json", "qa_report.json"}
    try:
        for f in run_dir.iterdir():
            if f.is_file() and f.name not in keep:
                f.unlink(missing_ok=True)
    except OSError:
        pass


def _append_image_credits(metadata: dict, run_dir: Path) -> None:
    """Add required attribution for free CC images to the upload description."""
    credits: list[str] = []
    for path in sorted((run_dir / "gen").glob("*.openverse.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            title = str(row.get("title") or "Image").strip()
            creator = str(row.get("creator") or "Unknown creator").strip()
            license_name = str(row.get("license") or "CC").upper()
            source = str(row.get("source_page") or row.get("license_url") or "").strip()
            credit = f"- {title} — {creator} ({license_name})"
            if source:
                credit += f": {source}"
            if credit not in credits:
                credits.append(credit)
        except Exception:
            continue
    for path in sorted((run_dir / "gen").glob("*.wikimedia.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            title = str(row.get("title") or "Image").strip()
            creator = str(row.get("creator") or "Wikimedia contributor").strip()
            license_name = str(row.get("license") or "CC").strip()
            source = str(row.get("source_page") or row.get("license_url") or "").strip()
            credit = f"- {title} — {creator} ({license_name})"
            if source:
                credit += f": {source}"
            if credit not in credits:
                credits.append(credit)
        except Exception:
            continue
    # Pexels does not require attribution, but the photographer is credited anyway.
    for path in sorted(run_dir.glob("thumbnail_art.*.pexels.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            creator = str(row.get("creator") or "").strip()
            source = str(row.get("source_page") or "").strip()
            if creator:
                credit = f"- Thumbnail photo — {creator} (Pexels)"
                if source:
                    credit += f": {source}"
                if credit not in credits:
                    credits.append(credit)
        except Exception:
            continue
    for path in sorted(run_dir.glob("clip_scene_*.pexels.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            creator = str(row.get("creator") or "").strip()
            if creator:
                credit = f"- Stock footage — {creator} (Pexels)"
                if credit not in credits:
                    credits.append(credit)
        except Exception:
            continue
    if credits:
        base = str(metadata.get("description") or "")
        block = "\n\nCredits:\n" + "\n".join(credits)
        metadata["description"] = (base + block)[:5000]


def _interactive_kids_lesson(lesson: Lesson) -> Lesson:
    """Turn passive Kids Shorts into a quick question-and-answer game."""
    import dataclasses

    scenes: list[Scene] = []
    for index, scene in enumerate(lesson.scenes):
        if index == 0:
            line = f"Quick! Can you find {scene.label}? Yes! {scene.line}"
        elif index % 2:
            line = f"What do you see? {scene.label}! {scene.line}"
        else:
            line = f"Say {scene.label} with me! {scene.line}"
        scenes.append(Scene(
            label=scene.label, line=line, image=scene.image,
            image_prompt=scene.image_prompt,
        ))
    # A bank lesson alone runs about 20 seconds. Quiz rounds over the same
    # pictures bring the Short to a minute, and repetition is how small
    # children learn the words.
    rounds = (
        lambda s: f"Do you remember this one? Think... Yes! It is {s.label}! {s.line}",
        lambda s: f"One more time, say it loud with me: {s.label}! Great job!",
    )
    first = list(scenes)
    for make in rounds:
        if sum(len(s.line.split()) for s in scenes) >= 150:
            break
        scenes += [Scene(label=s.label, line=make(s), image=s.image, image_prompt=s.image_prompt)
                   for s in lesson.scenes]
    if len(scenes) > len(first):
        scenes[len(first)] = dataclasses.replace(
            scenes[len(first)], line="Now let's play a memory game! " + scenes[len(first)].line,
        )
    return Lesson(
        topic_key=lesson.topic_key, title=lesson.title, category=lesson.category,
        intro=lesson.intro, outro=lesson.outro, scenes=scenes,
    )


def _needs_interactive_rewrite(lesson: Lesson, channel) -> bool:
    """True only for the built-in kids bank, whose scenes are bare words.

    Those entries carry a label ("Red") and a stub line, so the pipeline turns
    them into spoken question-and-answer. A written script — an AI-generated
    kids topic, for instance — already has real narration; rewriting it would
    flatten every video back into the same four sentences, which is exactly the
    sameness that makes a channel look mass-produced.
    """
    if channel is not None and not getattr(channel, "builtin", False):
        return False
    words = [len(str(scene.line or "").split()) for scene in lesson.scenes]
    return not words or max(words) <= 8


def _topic_thumbnail(lesson, channel, run_dir: Path, fallback: Path | None,
                     content_type: str = "long") -> Path | None:
    """The thumbnail of a topic channel with a look of its own (thumbnail_style).

    One AI call turns the title into a short headline with its key words
    marked and names the Wikipedia article whose free photo shows the subject;
    the scene picture stands in when there is none. None (the ordinary
    thumbnail is made) for other channels or when anything fails.
    """
    style = str(getattr(channel, "thumbnail_style", "") or "")
    if style == "map":
        from .map_thumbnail import for_lesson

        return for_lesson(lesson, run_dir, content_type, channel)
    if style not in ("space", "earth", "money", "ocean"):
        return None
    # A channel with a design spec of its own (data/brand/<id>/thumbnail_spec.json,
    # the studio bot's cosmic headline and earth poster); any failure falls
    # back to the style's usual card below. No spec file = as before.
    try:
        from .cinematic_thumbnail import load_spec

        spec = load_spec(str(getattr(channel, "id", "") or ""))
        designs = {"cosmic_headline": "cosmic_thumbnail", "earth_poster": "earth_poster_thumbnail"}
        if spec and spec.get("design") in designs:
            import importlib

            from .thumbnails import manual_thumbnail_for

            if not manual_thumbnail_for(lesson):
                module = importlib.import_module(f".{designs[spec['design']]}", __package__)
                return module.compose(lesson.title, run_dir / "thumbnail.jpg", channel,
                                      vertical=content_type == "short")
    except Exception as exc:
        print(f"[thumbnail] designed card failed, using the usual {style} card: {exc}")
    try:
        from .genre_topics import _script_json
        from .page_posts import real_photo
        from .thumbnails import manual_thumbnail_for

        if manual_thumbnail_for(lesson):
            return None
        # A money card shows a stock photo of the topic (Wikipedia's finance
        # pictures are charts); the others the subject's own photo on a backdrop.
        scene_brief = (
            "- scene: 2 to 4 words to search a stock photo site for ONE realistic money object or "
            "scene that shows the topic (e.g. \"glass jar dollar bills\", \"credit card close up\", "
            "\"calculator and bills\"), no faces.") if style == "money" else (
            "- scene: 2 or 3 words to search a stock photo site for the water or place behind it "
            "(e.g. \"deep ocean underwater\", \"underwater light rays\", \"dark cave\"), no animals "
            "or people.") if style == "ocean" else (
            "- scene: 2 or 3 words to search a stock photo site for the landscape or sky behind "
            "it (e.g. \"snowy tundra\", \"purple nebula\", \"jungle river\"), no animals or people.")
        plan = _script_json(
            "Write the text for a YouTube documentary thumbnail.\n"
            f"Video title: {lesson.title}\n"
            'Return ONLY JSON: {"headline": str, "wikipedia": str, "scene": str}.\n'
            "- headline: 3 to 7 words, a gripping hook, with the 1 to 3 most striking words "
            "wrapped in *stars* (e.g. \"Black Holes: *Gates of Time?*\", "
            "\"When giants *ruled the Ice Age*\"). No claim the title does not make.\n"
            "- wikipedia: the exact title of the English Wikipedia article about the thing the "
            "video is about (a planet, an animal, a site), whose photo would show it.\n"
            + scene_brief
            + ("\n- kind: \"giants\" when the video is about an animal, else \"dossier\" (a place, "
               "an expedition, a wreck, an event). For giants the starred words are the one or two "
               "huge words after a short banner; for dossier the plain words name the subject and "
               "the starred ones are a 2-3 word stamp under it. Write words for THIS video's subject "
               "(the animal's name or what makes it strange); never reuse an example's words.\n"
               'Add "kind" to the JSON.' if style == "ocean" else "")
        )
        headline = str(plan.get("headline") or "").strip() or lesson.title
        scene = str(plan.get("scene") or "").strip()[:40]
        if style == "money":
            from .money_thumbnail import compose_money_thumbnail

            return compose_money_thumbnail(headline, fallback, run_dir / "thumbnail.jpg", channel,
                                           scene=scene, vertical=content_type == "short")
        photo = fallback
        wiki = str(plan.get("wikipedia") or "").strip()
        from .verified_facts import _bank_rows, is_verified_channel

        if is_verified_channel(channel):
            # The script came from one article; its photo is the right one.
            wiki = _bank_rows(channel).get(lesson.topic_key, {}).get("source_title") or wiki
        try:
            if wiki and real_photo(wiki, run_dir):
                photo = run_dir / "article_photo.jpg"
                print(f"[thumbnail] real photo of {wiki}")
        except Exception as exc:
            print(f"[thumbnail] no photo of {wiki}, using the scene picture: {exc}")
        if not photo or not Path(photo).is_file():
            return None
        extra = {}
        if style == "ocean":
            # Abyssoryn's two styles: Ocean Giants for animals, Expedition Dossier
            # for places, expeditions and wrecks (ocean_thumbnail.py).
            from .ocean_thumbnail import compose_ocean_thumbnail as compose

            extra["kind"] = "dossier" if str(plan.get("kind") or "").lower() == "dossier" else "giants"
        elif style == "space":
            from .space_thumbnail import compose_space_thumbnail as compose
        else:
            from .earth_thumbnail import compose_earth_thumbnail as compose
        return compose(headline, Path(photo), run_dir / "thumbnail.jpg", channel, **extra,
                       scene=scene,
                       vertical=content_type == "short")
    except Exception as exc:
        print(f"[thumbnail] {style} layout skipped: {exc}")
        return None


def _real_subject_thumbnail(lesson, channel, run_dir: Path, content_type: str) -> Path | None:
    """The thumbnail of a true story about a real person: that person's own photo.

    AI or stock artwork under a real name would show a stranger as that
    person. Returns None (the ordinary thumbnail is made) for other channels,
    when you dropped in a thumbnail of your own, or when the article has no
    photo that is free to reuse.
    """
    try:
        from .page_posts import real_photo
        from .thumbnails import compose_thumbnail, manual_thumbnail_for
        from .verified_facts import _bank_rows, is_verified_channel

        if channel is None or not is_verified_channel(channel) or manual_thumbnail_for(lesson):
            return None
        if getattr(channel, "thumbnail_style", ""):
            return None  # a space or prehistory card instead (_topic_thumbnail)
        subject = _bank_rows(channel).get(lesson.topic_key, {}).get("source_title")
        if not subject:
            return None
        found = real_photo(subject, run_dir)
        if not found:
            # No photo of them that may be reused: the name on a plain card,
            # rather than artwork of somebody else.
            print(f"[thumbnail] no free photo of {subject}; plain title card")
            return compose_thumbnail(lesson, None, run_dir / "thumbnail.jpg", channel, content_type)
        print(f"[thumbnail] real photo of {subject}. {found[1]}")
        from .thumbnails import kids_bot_style

        if kids_bot_style(channel):
            # The kids/stories bot's layouts (crime case file, history poster)
            # take the photo themselves, not this bot's true-story card.
            return compose_thumbnail(lesson, found[0], run_dir / "thumbnail.jpg", channel, content_type)
        try:
            from .story_thumbnail import compose_story_thumbnail

            # The uncropped photo real_photo saved: the story card places it itself.
            return compose_story_thumbnail(subject, lesson.title, run_dir / "article_photo.jpg",
                                           run_dir / "thumbnail.jpg", channel,
                                           vertical=content_type == "short")
        except Exception as exc:
            print(f"[thumbnail] story layout failed, using the plain one: {exc}")
        return compose_thumbnail(lesson, found[0], run_dir / "thumbnail.jpg", channel, content_type)
    except Exception as exc:
        print(f"[thumbnail] real photo skipped: {exc}")
        return None


def _connected(channel) -> bool:
    """True when this channel/account already has a saved YouTube login."""
    try:
        return bool(channel is not None and channel.token_path.is_file())
    except Exception:
        return False


_END_CALL = {
    "en": "If you enjoyed this, hit like, share it with a friend, subscribe for more, "
          "and tell us in the comments what you think.",
    "sleep": "If this story helped you rest, like it, share it with someone who needs sleep, subscribe, "
             "and tell us in the comments "
             "which story you want next. Sleep well.",
}
_END_CALL_UR = (
    "Video achi lagi ho to like karein, share karein, channel subscribe karein, aur comment mein apni raye zaroor batayein.",
    "ویڈیو اچھی لگی ہو تو لائک کریں، شیئر کریں، چینل سبسکرائب کریں، اور کمنٹ میں اپنی رائے ضرور بتائیں۔",
)


def _with_end_call(lesson: Lesson, channel) -> Lesson:
    """The narrator closes by asking for a like, a subscribe and a comment.

    Not on made-for-kids channels (comments are off there).
    """
    import dataclasses

    from .language import is_urdu

    if channel is None or getattr(channel, "made_for_kids", False) or not lesson.scenes:
        return lesson
    last = lesson.scenes[-1]
    if "subscribe" in f"{last.line} {last.speech}".lower():
        return lesson
    if is_urdu(channel):
        line, speech = f"{last.line} {_END_CALL_UR[0]}", f"{last.speech or last.line} {_END_CALL_UR[1]}"
    else:
        sleepy = "sleep" in f"{channel.id} {getattr(channel, 'genre', '')}".lower() or "snuggle" in channel.id
        call = _END_CALL["sleep" if sleepy else "en"]
        line, speech = f"{last.line} {call}", (f"{last.speech} {call}" if last.speech else "")
    scenes = [*lesson.scenes[:-1], dataclasses.replace(last, line=line, speech=speech)]
    return dataclasses.replace(lesson, scenes=scenes)


class QualityFailed(RuntimeError):
    """The finished video failed its checks; it is kept as quality_failed."""

    def __init__(self, message: str, job_id: str, run_dir: Path):
        super().__init__(message)
        self.job_id, self.run_dir = job_id, Path(run_dir)


EARLY_CALL = "If stories like this move you, subscribe so you never miss one."


def _with_early_call(lesson: Lesson, channel) -> Lesson:
    """A short subscribe line at the end of scene 2, about 10-15 seconds in, for a
    channel with `early_subscribe_call` (the kids/stories bot's World Valor).
    Scene 1, the hook, is left alone; never on made-for-kids channels."""
    import dataclasses

    if (not getattr(channel, "early_subscribe_call", False) or getattr(channel, "made_for_kids", False)
            or len(lesson.scenes) < 3):
        return lesson
    second = lesson.scenes[1]
    if EARLY_CALL in second.line:
        return lesson
    speech = f"{second.speech} {EARLY_CALL}" if second.speech else ""
    scenes = [lesson.scenes[0], dataclasses.replace(second, line=f"{second.line} {EARLY_CALL}", speech=speech),
              *lesson.scenes[2:]]
    return dataclasses.replace(lesson, scenes=scenes)


def run_pipeline(
    lesson: Lesson, upload: bool = False, channel=None, content_type: str = "short",
    queue: bool | None = None, resume_run_dir: Path | None = None,
    is_daily: bool = False, second_chance: bool = True,
) -> RenderedAssets:
    """Make (and upload) one video. A video that fails its checks is not just
    set aside: it is fixed once, the way its failure calls for (_remake_plan),
    and the fixed copy goes through every check again. The failed copy stays in
    the library as quality_failed, noting the copy that replaced it."""
    try:
        return _run_pipeline_once(lesson, upload, channel, content_type, queue, resume_run_dir, is_daily)
    except QualityFailed as failed:
        if not second_chance:
            raise
        try:
            plan = _remake_plan(failed.run_dir, lesson, channel, content_type)
        except Exception as exc:
            print(f"[qa] could not plan a fix: {exc}")
            plan = None
        if plan is None:
            raise
        new_lesson, resume, how = plan
        print(f"[qa] {failed.job_id} failed its checks; {how} and checking it again")
        assets = run_pipeline(new_lesson, upload=upload, channel=channel, content_type=content_type,
                              queue=queue, resume_run_dir=resume, is_daily=is_daily, second_chance=False)
        try:
            import sqlite3

            with sqlite3.connect(settings.db_path, timeout=30) as conn:
                conn.execute("UPDATE videos SET error = COALESCE(error, '') || ? WHERE job_id = ? "
                             "AND status = 'quality_failed'",
                             (f" | Fixed automatically ({how}): new copy {assets.job_id}", failed.job_id))
        except Exception:
            pass
        return assets


def _remake_plan(run_dir: Path, lesson: Lesson, channel, content_type: str):
    """(lesson, resume_run_dir or None, what was done) for the second try, or None.

    - only the render failed: the same script is rendered again;
    - the map channel: its map script is written again from its source;
    - anything else (script, facts, subtitles, title): a new script on the same
      subject, told exactly which checks failed.
    Footage problems never get here: the re-edit inside the run fixes those."""
    try:
        report = json.loads((Path(run_dir) / "qa_report.json").read_text(encoding="utf-8"))
    except Exception:
        report = {}
    issues = [i for i in report.get("issues", []) if i.get("severity") in ("critical", "major")]
    critical = {i.get("check") for i in issues if i.get("severity") == "critical"}
    from .auto_review import remembered

    policy_notes = remembered(run_dir)
    notes = "; ".join([*(f"[{i.get('severity')}] {i.get('message', '')} {i.get('fix', '')}".strip()
                         for i in issues),
                       *(f"[YouTube policy] {why}" for why in policy_notes)])[:1500] \
        or "the video did not pass its quality checks"
    if policy_notes:
        notes += (" Keep it original and honest: every claim must be real and checkable, the title must "
                  "promise only what the narration delivers, and the script must not repeat an earlier video.")
    run_dir = Path(run_dir)
    if critical and critical <= {"render"}:
        for leftover in run_dir.glob("*.mp4"):
            leftover.unlink(missing_ok=True)
        return lesson, run_dir, "rendered the same script again"
    from .map_video import is_map_channel

    if channel is not None and is_map_channel(channel):
        (run_dir / "qa_notes.txt").write_text(notes, encoding="utf-8")
        for name in ("story.json", "voice.wav", "map_silent.mp4", "video.mp4", "props.json", "props_clean.json"):
            (run_dir / name).unlink(missing_ok=True)
        for leftover in run_dir.glob("line_*.mp3"):
            leftover.unlink(missing_ok=True)
        return lesson, run_dir, "wrote the map script again from its source"
    if channel is None or getattr(channel, "builtin", False):
        return None
    from .genre_topics import generate_from_prompt
    from .lessons import load_lesson_for

    prompt = (f"{lesson.title}\n\nThe last script on this subject failed the video checks: {notes}\n"
              "Write it again on the same subject, with a new title, and fix every problem listed.")
    key = generate_from_prompt(channel, prompt, scenes=max(8, len(lesson.scenes) or 12),
                               long_form=content_type == "long")
    return load_lesson_for(channel, key), None, "wrote the script again"


def _run_pipeline_once(
    lesson: Lesson, upload: bool = False, channel=None, content_type: str = "short",
    queue: bool | None = None, resume_run_dir: Path | None = None,
    is_daily: bool = False,
) -> RenderedAssets:
    # queue: None = use the channel's auto-upload-queue setting (default for the
    # kids/other flows). True = force the timed drip queue. False = upload
    # immediately now (skip the queue). Only matters when upload is True.
    # channel=None keeps the original kids behavior (voice/seo/upload unchanged).
    from .language import display_marks, voice_for

    voice = voice_for(channel) if channel is not None else None
    prosody = prosody_for(channel)
    channel_id = channel.id if channel is not None else "kids"
    # Which of the channel's connected YouTube accounts this video is for. The
    # caller passes an account-specific channel object, so the upload below
    # already uses that account's token.
    account_id = str(getattr(channel, "account", "main") or "main")

    if content_type not in {"short", "long"}:
        raise ValueError(f"Unsupported content type: {content_type}")
    if content_type == "short" and _needs_interactive_rewrite(lesson, channel):
        lesson = _interactive_kids_lesson(lesson)
    lesson = _with_end_call(lesson, channel)
    lesson = _with_early_call(lesson, channel)
    run_dir = Path(resume_run_dir).resolve() if resume_run_dir else settings.runs_dir / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    job_id = run_dir.name
    run_dir.mkdir(parents=True, exist_ok=True)
    if channel is not None:
        from .verified_facts import is_verified_channel, source_url

        if is_verified_channel(channel):
            from urllib.parse import unquote

            from .stock_video import write_subject

            article = source_url(channel, lesson.topic_key)
            write_subject(run_dir, unquote(article.rsplit("/", 1)[-1]).replace("_", " ") if article else "")

    from .map_video import build_for_pipeline, is_map_channel

    map_channel = is_map_channel(channel)
    if map_channel:
        # The map channel (map_video.py): its own script, map animation, voice
        # and music; everything after this (thumbnail, SEO, QA, upload) is shared.
        # A long video is an 8-10 minute 16:9 documentary in chapters (MapStoryWide).
        lesson, video_path, audio_path, scene_audio_paths = build_for_pipeline(
            lesson, channel, run_dir, content_type=content_type)
    else:
        scene_audio_paths = []
        scene_marks: list = []
        for index, scene in enumerate(lesson.scenes, start=1):
            out = run_dir / f"voice_scene_{index:02}.mp3"
            completed_clip = run_dir / f"scene_{index:02}.mp4"
            if out.exists() and completed_clip.exists() and completed_clip.stat().st_size > 100_000:
                path, marks = out, None
            elif settings.enable_karaoke_captions:
                path, marks = generate_voice_with_marks(scene.speech or scene.line, out, voice=voice, **prosody)
                if scene.speech and scene.speech != scene.line:
                    # The voice read Urdu script; the caption shows Roman Urdu.
                    marks = display_marks(marks, scene.line)
            else:
                path, marks = generate_voice(scene.speech or scene.line, out, voice=voice, **prosody), None
            if not completed_clip.exists():
                # Long pauses in the voice are shortened; the word times move with them.
                from .premium_edit import tighten_voice

                marks = tighten_voice(path, marks)
            scene_audio_paths.append(path)
            scene_marks.append(marks)
        full_voice = run_dir / "voice.mp3"
        audio_path = full_voice if full_voice.exists() and full_voice.stat().st_size > 10_000 else generate_voice(lesson.spoken_narration, full_voice, voice=voice, **prosody)
        # A channel with anchor_lipsync (and Kaggle keys): Kaggle lip-syncs the
        # news anchor while the video renders (anchor_lipsync.py). None otherwise.
        from .anchor_lipsync import finish_anchor_job, start_anchor_job

        anchor_job = start_anchor_job(channel, run_dir, scene_audio_paths, content_type)
        video_path = render_video(
            lesson, audio_path, run_dir / "video.mp4", run_dir,
            scene_audio_paths=scene_audio_paths, channel=channel,
            scene_marks=scene_marks, content_type=content_type,
        )
        if anchor_job:
            try:
                video_path = finish_anchor_job(anchor_job, video_path, run_dir, lesson, scene_audio_paths)
            except Exception as exc:
                print(f"[anchor] left out of this video: {exc}")
        from .presenter import add_presenter, presenter_enabled

        if presenter_enabled(channel):
            try:
                video_path = add_presenter(video_path, run_dir, channel, content_type)
            except Exception as exc:
                print(f"[presenter] left out of this video: {exc}")
        # Punch-ins, callouts and, on long videos, chapter cards and a progress
        # bar (premium_edit.py); before the outro so they stay on the story.
        from .premium_edit import apply as premium_edit

        video_path = premium_edit(video_path, run_dir, lesson, scene_marks, content_type, channel)
        if content_type == "long":
            from .end_screen import add_end_screen

            # Before the music, so the music plays under the outro too.
            video_path = add_end_screen(video_path, run_dir, channel)
        # Hits, whooshes and an ambient bed from the real scene times
        # (sound_design.py); the music goes on top and ducks under the voice.
        from .sound_design import add_sound_design

        video_path = add_sound_design(video_path, run_dir, channel)
        video_path = add_background_music(
            video_path, run_dir, seed_text=lesson.topic_key, channel=channel, lesson=lesson,
        )
    validate_rendered_video(video_path, content_type=content_type)
    quality_report = inspect_video(video_path, content_type)
    subtitle_path = generate_subtitles(audio_path, run_dir / "subtitles.srt", lesson.narration)
    first_stem = Path(lesson.scenes[0].image).stem
    generated_first_scene = [
        path for path in sorted((run_dir / "gen").glob(f"{first_stem}_fresh_*"))
        if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
    ]
    if generated_first_scene:
        thumbnail_source = generated_first_scene[0]
    else:
        # Only a fallback now — the thumbnail's own AI artwork comes first — so a
        # missing scene image must not fail an otherwise finished video.
        try:
            thumbnail_source = resolve_scene_image(
                lesson.scenes[0], run_dir, channel, require_real_image=True,
                landscape=content_type == "long",
            )
        except Exception as exc:
            print(f"[thumbnail] no scene image available as fallback: {exc}")
            thumbnail_source = None
    thumbnail_path = (
        _real_subject_thumbnail(lesson, channel, run_dir, content_type)
        or _topic_thumbnail(lesson, channel, run_dir, thumbnail_source, content_type)
        or create_thumbnail(lesson, thumbnail_source, run_dir / "thumbnail.jpg", channel, content_type)
    )
    # Check the thumbnail now (remaking it once if it fails); a video whose
    # thumbnail is still not good enough is kept back from upload below.
    from .thumbnail_check import ThumbnailNotReady, ensure_ready, thumbnail_required

    thumbnail_problem = None
    try:
        thumbnail_path = ensure_ready(
            thumbnail_path,
            regenerate=lambda: create_thumbnail(
                lesson, thumbnail_source, run_dir / "thumbnail_remade.jpg", channel, content_type,
            ),
            channel=channel,
        )
    except ThumbnailNotReady as exc:
        thumbnail_problem = str(exc)
        print(f"[thumbnail] not ready: {thumbnail_problem}")
    ab_variant = None
    if content_type == "long" and thumbnail_problem is None:
        # A second card for the thumbnail A/B test (ab_thumbnails.py); never blocks the video.
        try:
            from .ab_thumbnails import prepare_variant

            ab_variant = prepare_variant(lesson, channel, run_dir, thumbnail_path, content_type="long")
        except Exception as exc:
            print(f"[ab] no B thumbnail: {exc}")
    metadata = build_metadata(lesson, channel, content_type=content_type, run_dir=run_dir)
    _append_image_credits(metadata, run_dir)
    from .end_screen import watch_next_block

    footer = str(getattr(channel, "description_footer", "") or "").strip()
    metadata["description"] = (str(metadata.get("description") or "") + watch_next_block(channel)
                               + (f"\n\n{footer}" if footer else ""))[:5000]
    if channel is not None:
        from .verified_facts import source_url

        source = source_url(channel, lesson.topic_key)
        if source:
            metadata["description"] = f"{metadata['description']}\n\nSource: Wikipedia — {source}"

    # Video QA (video_qa.py): every check on the finished video. A critical
    # failure blocks publishing; an uncertain claim waits for a person.
    from .video import _audio_duration
    from .video_qa import run_qa, save as save_qa, summary_line

    try:
        narration_seconds = sum(_audio_duration(p) for p in scene_audio_paths) or _audio_duration(audio_path)
    except Exception:
        narration_seconds = None
    qa = run_qa(lesson, channel, content_type, video_path, run_dir, metadata, subtitle_path, narration_seconds)
    qa_id = save_qa(qa, job_id)
    # Re-edit instead of giving up: when only the footage failed, those scenes
    # are made again with their own picture and the video is checked again
    # (at most video_qa.REEDIT_LIMIT times). Voice and the other scenes are kept.
    if qa.verdict == "blocked" and not map_channel:
        from .video_qa import REEDIT_LIMIT, reedit_plan

        scenes = reedit_plan(qa)
        state_file = run_dir / "reedit.json"
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            state = {"attempts": 0, "no_stock": []}
        if scenes and state["attempts"] < REEDIT_LIMIT:
            stems = [f"scene_{n:02}" for n in scenes]
            state["attempts"] += 1
            state["no_stock"] = sorted(set(state["no_stock"]) | set(stems))
            state_file.write_text(json.dumps(state), encoding="utf-8")
            (run_dir / "no_stock_scenes.json").write_text(json.dumps(state["no_stock"]), encoding="utf-8")
            for stem in stems:
                for leftover in [run_dir / f"{stem}.mp4", run_dir / "motion" / f"{stem}.done",
                                 *run_dir.glob(f"clip_{stem}*")]:
                    leftover.unlink(missing_ok=True)
            print(f"[qa] re-edit {state['attempts']}/{REEDIT_LIMIT}: scenes {', '.join(map(str, scenes))} "
                  "get their own pictures instead of unrelated footage")
            return _run_pipeline_once(lesson, upload=upload, channel=channel, content_type=content_type,
                                      queue=queue, resume_run_dir=run_dir, is_daily=is_daily)
    if qa.verdict == "blocked":
        quality_report = {**quality_report, "passed": False,
                          "issues": [*quality_report.get("issues", []), summary_line(qa)]}
    if qa.verdict == "review":
        # No video waits for a person (auto_review.py): the bot decides here.
        from .auto_review import WHO, qa_rejects
        from .video_qa import decide as qa_decide

        qa_why = qa_rejects(qa.issues)
        try:
            qa_decide(qa_id, "reject" if qa_why else "approve", who=WHO,
                      note="; ".join(qa_why)[:300] or "passed the bot's policy rules")
        except Exception as exc:
            print(f"[auto-review] QA decision not saved: {exc}")
        print(f"[auto-review] QA review -> {'rejected: ' + '; '.join(qa_why)[:200] if qa_why else 'approved'}")
        if qa_why:
            from .auto_review import remember

            remember(run_dir, ["Claims that could not be checked against a source: " + w for w in qa_why])
            quality_report = {**quality_report, "passed": False, "issues": [
                *quality_report.get("issues", []),
                "Rejected by the bot (unverified claims): " + "; ".join(qa_why)[:400]]}

    try:
        from .learning import record_visuals

        record_visuals(run_dir, job_id, channel_id)
    except Exception as exc:
        print(f"[learning] visuals not recorded: {exc}")
    # YouTube Partner Program check (policy_check.py): templated or misleading
    # videos are what gets a channel refused, so the bot rejects the serious cases itself.
    policy_hold = False
    if channel is not None:
        try:
            from .policy_check import check_video

            policy = check_video(lesson, channel, content_type, run_dir=run_dir, metadata=metadata,
                                 thumbnail_path=thumbnail_path, narration_seconds=narration_seconds, job_id=job_id)
            metadata["contains_synthetic_media"] = policy["contains_synthetic_media"]
            from .auto_review import policy_rejects

            serious = policy_rejects(policy["reasons"])
            print(f"[policy] {policy['verdict']}: "
                  + "; ".join(r["text"] for r in policy["reasons"] if r["level"] != "note")[:300])
            # Re-edit before rejecting (auto_review.py): a title problem gets
            # a new honest title and the check runs again, in this same run.
            from .auto_review import TITLE_TRIES, honest_title, remember, title_fixable

            for attempt in range(TITLE_TRIES):
                if not serious or not title_fixable(policy["reasons"]):
                    break
                script_text = " ".join(str(getattr(s, "line", "") or "") for s in lesson.scenes)
                new_title = honest_title(str(metadata.get("title", "")), script_text, channel, serious)
                if not new_title:
                    break
                print(f"[auto-review] re-edit {attempt + 1}/{TITLE_TRIES}: title "
                      f"'{metadata.get('title')}' -> '{new_title}'")
                metadata["title"] = new_title
                policy = check_video(lesson, channel, content_type, run_dir=run_dir, metadata=metadata,
                                     thumbnail_path=thumbnail_path, narration_seconds=narration_seconds,
                                     job_id=job_id)
                metadata["contains_synthetic_media"] = policy["contains_synthetic_media"]
                serious = policy_rejects(policy["reasons"])
            # Strict and automatic (auto_review.py): every serious policy
            # finding left rejects this copy; run_pipeline then remakes it once.
            if serious:
                remember(run_dir, serious)
                quality_report = {**quality_report, "passed": False, "issues": [
                    *quality_report.get("issues", []),
                    "Rejected by the bot (YouTube policy): " + "; ".join(serious)[:400]]}
                print("[auto-review] policy -> rejected: " + "; ".join(serious)[:200])
            policy_hold = False
        except Exception as exc:
            print(f"[policy] check skipped: {exc}")

    # A QA "review" item does not hold the video: it goes up and the owner is told
    # (Story Bot Studio, the owner's decision 2026-12-02). Policy holds stay.
    if qa.verdict == "review":
        print("[qa] review items: the video still goes up (owner's rule); see the QA report")
    # The owner's rule (15 Dec 2026): no approval step. The bot has already
    # uploaded-or-rejected above (auto_review.py), so nothing is held.
    approval_required = False
    # There is no timed upload queue: a rendered video uploads straight away,
    # limited only by this channel's own daily budget. YouTube then keeps it
    # private until its scheduled publish time. The `queue` argument is kept so
    # older callers and saved scripts still work, but it no longer holds videos
    # back.
    status = (
        "quality_failed" if not quality_report["passed"]
        else "awaiting_approval" if approval_required
        else "daily_upload_pending" if is_daily
        else "rendered"
    )
    video_url = None
    error = None if quality_report["passed"] else "; ".join(quality_report["issues"])
    publish_at = None
    reservation_key = f"job:{job_id}"
    if upload and quality_report["passed"] and not approval_required and not _connected(channel):
        # Rendered fine, but this YouTube account was never authorized. Keep the
        # video and say so, instead of opening a sign-in nobody may be there to
        # answer (which is what hangs an unattended run).
        from .social_accounts import facebook_auto_ready

        if facebook_auto_ready(channel_id):
            # A Facebook-only channel: the video is finished once it is on the
            # Page, so it must not wait in the YouTube upload queue. Videos
            # built after YouTube is connected go to both.
            status = "facebook_only"
        else:
            status = "daily_upload_pending" if is_daily else "rendered"
            error = (f"{getattr(channel, 'name', channel_id)} is not connected to YouTube. "
                     f"Connect it in the dashboard, then this video uploads by itself.")
    elif upload and quality_report["passed"] and not approval_required \
            and thumbnail_problem and thumbnail_required():
        status = "daily_upload_pending" if is_daily else "rendered"
        error = (f"Held: thumbnail not ready ({thumbnail_problem}). Press 'Remake thumbnail' "
                 f"on the dashboard; the video uploads once its thumbnail passes the check.")
    elif upload and quality_report["passed"] and not approval_required:
        backoff = active_upload_backoff(channel_id)
        if backoff:
            reason, retry_after = backoff
            error = f"Upload paused until {retry_after}: {reason}"
            if is_daily:
                status = "daily_upload_pending"
        else:
            try:
                from .youtube_upload import ThumbnailUploadError, upload_video
                from .schedule import next_publish_at
                from .pending_uploads import (
                    _UPLOAD_GATE, daily_upload_cap_reached, upload_limit_for_channel, find_uploaded_duplicate,
                    disable_thumbnail_upload, thumbnail_permission_denied, thumbnail_upload_allowed,
                )

                with _UPLOAD_GATE:
                    duplicate = find_uploaded_duplicate(
                        channel_id, lesson.topic_key, content_type, Path(video_path),
                    )
                    if not duplicate:
                        from .youtube_upload import find_youtube_title_duplicate

                        on_channel = find_youtube_title_duplicate(channel, str(metadata["title"]))
                        if on_channel:
                            duplicate = (0, on_channel, "same title already on the YouTube channel")
                    if duplicate:
                        status = "duplicate_blocked"
                        error = (
                            f"Duplicate upload blocked ({duplicate[2]}); "
                            f"existing video #{duplicate[0]}: {duplicate[1]}"
                        )
                    elif daily_upload_cap_reached(channel_id, account_id):
                        # This channel already used its own daily budget. The
                        # video waits as pending and the worker uploads it as
                        # soon as the quota day resets.
                        status = "daily_upload_pending"
                        error = (
                            f"{channel.name} app upload cap reached "
                            f"({upload_limit_for_channel(channel_id, account_id)}/day "
                            "for this YouTube account); "
                            "automatic upload resumes after the YouTube quota day resets"
                        )
                    else:
                        publish_at = next_publish_at(channel_id, reservation_key=reservation_key,
                                                     content_type=content_type)
                        video_url = upload_video(
                            video_path, thumbnail_path, metadata, channel=channel,
                            publish_at=publish_at,
                            # Tried even on a channel marked as unable: one refused
                            # call costs little, and once the owner verifies the
                            # channel the first success turns thumbnails back on
                            # without anyone editing the saved state.
                            # With REQUIRE_THUMBNAIL the video waits instead: an
                            # upload that cannot get its thumbnail is not made.
                            upload_thumbnail=(thumbnail_upload_allowed(channel_id)
                                              if thumbnail_required() else True),
                        )
                        status = "scheduled" if publish_at else "uploaded"
                        if content_type == "long" and video_url and "v=" in video_url:
                            try:
                                from .ab_thumbnails import start as ab_start

                                print("[ab]", ab_start(video_url.split("v=", 1)[1].split("&", 1)[0], channel_id,
                                                       thumbnail_path, ab_variant, account_id))
                            except Exception as exc:
                                print(f"[ab] test not started: {exc}")
                        if not thumbnail_upload_allowed(channel_id):
                            from .pending_uploads import enable_thumbnail_upload

                            enable_thumbnail_upload(channel_id)
                            print(f"[thumbnail] {channel_id}: thumbnails work again; switched back on")
            except ThumbnailUploadError as exc:
                video_url = exc.video_url
                error = str(exc)
                if thumbnail_permission_denied(error) and thumbnail_required():
                    disable_thumbnail_upload(channel_id)
                    status = "thumbnail_pending"
                    error = ("Video is on YouTube but kept PRIVATE: this channel cannot set custom "
                             "thumbnails yet. Verify it at youtube.com/verify, then press 'Thumbnails "
                             "Are Verified'. " + error)
                elif thumbnail_permission_denied(error):
                    disable_thumbnail_upload(channel_id)
                    status = "scheduled" if publish_at else "uploaded"
                    error = "Video uploaded; custom thumbnail skipped because this channel does not have thumbnail permission."
                else:
                    status = "thumbnail_pending"
                    apply_upload_error_backoff(channel_id, error)
            except ThumbnailNotReady as exc:
                # Nothing reached YouTube: wait, without pausing the channel's other uploads.
                from .schedule import cancel_publish_at

                cancel_publish_at(reservation_key)
                status = "daily_upload_pending" if is_daily else "rendered"
                error = f"Held: {exc}"
                publish_at = None
            except Exception as exc:
                from .schedule import cancel_publish_at

                cancel_publish_at(reservation_key)
                status = "daily_upload_pending" if is_daily else "upload_failed"
                error = str(exc)
                apply_upload_error_backoff(channel_id, error)
                publish_at = None  # nothing reached YouTube, so release the slot

    if video_url and channel is not None and getattr(channel, "focus_country", ""):
        try:
            from .playlists import add_to_playlist

            note = add_to_playlist(channel, video_url, lesson.topic_key)
            if note:
                print(f"[playlist] {note}")
        except Exception as exc:
            print(f"[playlist] skipped ({exc})")

    video_db_id = save_video(
        job_id=job_id,
        topic=lesson.topic_key,
        title=str(metadata["title"]),
        video_path=video_path,
        thumbnail_path=thumbnail_path,
        status=status,
        video_url=video_url,
        error=error,
        channel=channel_id,
        publish_at=publish_at.isoformat() if publish_at else None,
        content_type=content_type,
        quality_report=str(quality_report),
        is_daily=is_daily,
        account=account_id,
        )

    # Cross-platform publishing is independent from YouTube. A social failure
    # is recorded per platform and never marks a valid rendered video failed.
    facebook_video = facebook_title = None
    if channel is not None and status not in {"quality_failed", "duplicate_blocked"}:
        try:
            from .dual_language import build_copy, facebook_language

            target = facebook_language(channel)
            if target:
                facebook_video, facebook_title = build_copy(lesson, channel, run_dir, content_type, target)
                print(f"[social] {target} copy for Facebook: {facebook_title}")
        except Exception as exc:
            print(f"[social] second-language copy failed ({exc}); Facebook gets the original")
    try:
        from .video_qa import link_video

        link_video(qa_id, int(video_db_id))
    except Exception as exc:
        print(f"[qa] report not linked to the video: {exc}")
    try:
        from .notifier import video_event

        video_event(getattr(channel, "name", channel_id), str(metadata["title"]), status, video_url,
                    qa=qa, qa_id=qa_id)
    except Exception as exc:
        print(f"[notify] skipped: {exc}")
    # Cross-posting follows the same rule as YouTube: a build-only run, a video
    # held for approval, or one that failed its checks is never posted anywhere.
    if upload and quality_report["passed"] and not approval_required \
            and status not in {"quality_failed", "duplicate_blocked"}:
        try:
            from .social_publish import auto_publish_video
            social_messages = auto_publish_video(
                video_db_id, channel_id, facebook_video=facebook_video, facebook_title=facebook_title,
            )
            for message in social_messages:
                print(f"[social] {message}")
        except Exception as exc:
            print(f"[social] automatic publish skipped: {exc}")
    else:
        print("[social] not posted: this run does not upload")
    # Optional: push the final video to Google Drive and free the local copy.
    if settings.enable_drive_storage and status not in {"daily_upload_pending", "duplicate_blocked", "quality_failed"}:
        try:
            from .drive_storage import upload_file
            link = upload_file(Path(video_path))
            set_drive_url(video_db_id, link)
            Path(video_path).unlink(missing_ok=True)
        except Exception as exc:
            print(f"[drive] backup failed: {exc}")

    # Always delete the big disposable intermediates to keep the app small.
    if settings.enable_run_cleanup:
        _cleanup_run(run_dir)
        if facebook_video:
            import shutil

            shutil.rmtree(Path(facebook_video).parent, ignore_errors=True)

    if status == "quality_failed":
        raise QualityFailed(
            f"Quality check failed for {job_id}: {error}. "
            "The video was kept for review and was not added to the upload queue.",
            job_id, run_dir,
        )

    return RenderedAssets(
        job_id=job_id,
        run_dir=run_dir,
        audio_path=audio_path,
        video_path=video_path,
        subtitle_path=subtitle_path,
        thumbnail_path=thumbnail_path,
    )
