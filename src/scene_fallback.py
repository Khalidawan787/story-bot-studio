"""Real-picture fallbacks for one scene once every AI image provider failed.

visuals.resolve_scene_image never publishes placeholder artwork, and that rule
stays. But one provider having a bad minute (Pollinations returning a broken
image) used to stop the whole video although other REAL sources could fill the
scene. Before the video is stopped, this module looks for another real picture
of what the scene is about, in an order that suits the channel:

  footage channels (wildlife / stock) and still-image genre channels:
      Pexels photo -> Pixabay photo -> Openverse (CC) -> Wikimedia Commons (CC)
      -> one frame of a different stock clip found with a broader search
      -> the nearest scene's own picture or clip, cropped differently
  cartoon channels (stock photos would change the channel's look):
      only the nearest scene's own picture or clip, cropped differently
  the built-in kids channel: nothing; every scene teaches a different letter,
      number or colour, so a neighbour's picture would teach the wrong thing.

Re-using a neighbour is capped at about one scene in six per video; beyond that
the video still stops, as before. Every pick is logged, and sources that need
credit write the same *.openverse.json / *.wikimedia.json files that
pipeline._append_image_credits adds to the description.
"""
from __future__ import annotations

import dataclasses
import json
import random
import re
import subprocess
import types
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from .models import Scene

MANIFEST = "scene_pictures.json"   # run_dir/gen: the picture each scene got
REUSED = "reused_scenes.json"      # run_dir/gen: scenes that borrowed a neighbour's
_REUSE_SHARE = 6                   # at most ~1 reused scene in this many
_USER_AGENT = "StoryBotStudio/1.0"
_MIN_PHOTO_BYTES = 50_000
_PHOTO_DOWNLOADS = 4               # per provider and scene
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
_AI_NAMES = ("OpenAI", "Cloudflare", "Pollinations", "Google")


# ------------------------------------------------------------------ helpers

def channel_kind(channel) -> str:
    """kids (built-in), cartoon (AI art only), footage (real clips) or still."""
    if channel is None or getattr(channel, "builtin", False):
        return "kids"
    visuals = str(getattr(channel, "visuals", "") or "").lower()
    if visuals == "cartoon":
        return "cartoon"
    if visuals in {"wildlife", "stock"}:
        return "footage"
    from .stock_video import stock_video_wanted

    return "footage" if stock_video_wanted(channel) else "still"


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def record_picture(run_dir: Path, scene_number: int | None, path: Path, fun: bool,
                   reused: bool = False) -> None:
    """Remember which real picture a scene got, so a later scene can borrow it."""
    if not scene_number:
        return
    manifest_path = run_dir / "gen" / MANIFEST
    manifest = _read_json(manifest_path, {})
    manifest[str(scene_number)] = {"path": str(path), "fun": bool(fun), "reused": bool(reused)}
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")


def _plain_scene(scene: Scene, channel) -> Scene:
    """The scene without the channel's style words, which match any picture."""
    prompt = str(scene.image_prompt or "")
    for style in (getattr(channel, "image_style", ""), getattr(channel, "fun_style", "")):
        style = str(style or "").strip()
        if style and style in prompt:
            prompt = prompt.replace(style, " ")
    return dataclasses.replace(scene, image_prompt=prompt)


def _subject_words(scene: Scene) -> list[str]:
    """Concrete words of the picture prompt first (it names the animal or
    thing), then of the title ("Bizarre Head Shape" alone finds nothing)."""
    from .image_assets import _STOCK_STOP_WORDS
    from .stock_video import _FILLER_WORDS

    words: list[str] = []
    for word in re.findall(r"[A-Za-z]{3,}", f"{scene.image_prompt or ''} {scene.label}"):
        word = word.lower()
        if word in _STOCK_STOP_WORDS or word in _FILLER_WORDS or word in words:
            continue
        if word in {"close", "closeup", "shot", "view", "photo", "photograph", "real", "natural",
                    "habitat", "light", "sharp", "detail", "colours", "colors", "text", "frame"}:
            continue
        words.append(word)
    return words


def _searches(scene: Scene, run_dir: Path, broad: bool = False) -> list[tuple[str, str]]:
    """(query, must) pairs: the AI-planned clip searches first, then the
    scene's own words. `broad` keeps only one or two words per search."""
    from .stock_video import _planned_shots

    planned = [(str(s.get("q") or ""), str(s.get("must") or "")) for s in _planned_shots(scene, run_dir)]
    words = _subject_words(scene)
    found: list[tuple[str, str]] = []
    if broad:
        found += [(must, must) for _, must in planned if must]
        if len(words) >= 2:
            found.append((" ".join(words[:2]), ""))
        if words:
            found.append((words[0], words[0]))
    else:
        found += [(q, must) for q, must in planned if q]
        for size in (3, 2):
            if len(words) >= size:
                found.append((" ".join(words[:size]), ""))
    unique: list[tuple[str, str]] = []
    for query, must in found:
        if query and query not in [q for q, _ in unique]:
            unique.append((query, must))
    return unique


def _fits(text: str, query: str, must: str) -> bool:
    """The result's own title/tags name what was searched for."""
    from .clip_sources import _names, _words

    words = _words(text)
    if must:
        return _names(words, must)
    # Every word of the search, singular or plural: one shared word let a
    # "hammerhead shark" search bring back a hammerhead worm.
    return all(_names(words, word) for word in _words(query))


def _download(url: str, headers: dict | None = None) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read()
        content_type = response.headers.get("Content-Type", "")
    if "image" not in content_type.lower() or len(data) < _MIN_PHOTO_BYTES:
        raise RuntimeError("download was not a usable photo")
    return data


def _write_credit(out: Path, title: str, creator: str, licence: str, page: str) -> None:
    """Credit row read by pipeline._append_image_credits (*.wikimedia.json)."""
    out.with_suffix(out.suffix + ".wikimedia.json").write_text(json.dumps({
        "title": title[:90], "creator": creator[:80], "license": licence, "source_page": page,
    }, ensure_ascii=False), encoding="utf-8")


def _drop(out: Path) -> None:
    for extra in (out, *out.parent.glob(out.name + ".*")):
        extra.unlink(missing_ok=True)


def _keep(out: Path, scene: Scene, claim: Callable[[Path], bool], no_check: bool = False) -> bool:
    """A downloaded picture is kept when it shows the line and was never used."""
    from .clip_sources import frame_matches

    if not no_check and not frame_matches(out, scene):
        _drop(out)
        return False
    if not claim(out):
        _drop(out)
        return False
    return True


# ------------------------------------------------------------------ stock photos

def _pexels_photo(scene, run_dir, out, landscape, claim, channel) -> str:
    from .clip_sources import _mark_used, _used
    from .thumbnails import pexels_api_key

    key = pexels_api_key()
    if not key:
        raise RuntimeError("no Pexels key")
    used, tries, errors = _used(run_dir), 0, []
    for query, must in _searches(scene, run_dir):
        params = urllib.parse.urlencode({"query": query, "per_page": "40", "size": "large",
                                         "orientation": "landscape" if landscape else "portrait"})
        request = urllib.request.Request(f"https://api.pexels.com/v1/search?{params}",
                                         headers={"Authorization": key, "User-Agent": _USER_AGENT})
        with urllib.request.urlopen(request, timeout=30) as response:
            photos = list(json.loads(response.read().decode("utf-8")).get("photos") or [])
        fitting = [p for p in photos if f"pexelsphoto:{p.get('id')}" not in used
                   and _fits(f"{p.get('alt')} {p.get('url')}".replace("-", " "), query, must)]
        random.shuffle(fitting)
        for photo in fitting[:_PHOTO_DOWNLOADS]:
            if tries >= _PHOTO_DOWNLOADS * 2:
                break
            tries += 1
            source = photo.get("src") or {}
            try:
                data = _download(str(source.get("large2x") or source.get("original") or ""))
            except Exception as exc:
                errors.append(str(exc))
                continue
            _mark_used(run_dir, f"pexelsphoto:{photo.get('id')}")
            out.write_bytes(data)
            if not _keep(out, scene, claim):
                continue
            out.with_suffix(out.suffix + ".pexels.json").write_text(json.dumps({
                "provider": "pexels", "query": query, "creator": photo.get("photographer"),
                "creator_url": photo.get("photographer_url"), "source_page": photo.get("url"),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            return f"Pexels photo '{query}'"
    raise RuntimeError("no fitting photo" + (f" ({errors[-1]})" if errors else ""))


def _pixabay_photo(scene, run_dir, out, landscape, claim, channel) -> str:
    from .clip_sources import _mark_used, _used, pixabay_api_key

    key = pixabay_api_key()
    if not key:
        raise RuntimeError("no Pixabay key (PIXABAY_API_KEY)")
    used, tries = _used(run_dir), 0
    for query, must in _searches(scene, run_dir):
        params = urllib.parse.urlencode({"key": key, "q": query[:100], "image_type": "photo",
                                         "orientation": "horizontal" if landscape else "vertical",
                                         "safesearch": "true", "per_page": "50"})
        request = urllib.request.Request(f"https://pixabay.com/api/?{params}",
                                         headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(request, timeout=30) as response:
            hits = list(json.loads(response.read().decode("utf-8")).get("hits") or [])
        fitting = [h for h in hits if f"pixabayphoto:{h.get('id')}" not in used
                   and _fits(str(h.get("tags") or ""), query, must)]
        random.shuffle(fitting)
        for hit in fitting[:_PHOTO_DOWNLOADS]:
            if tries >= _PHOTO_DOWNLOADS * 2:
                break
            tries += 1
            try:
                data = _download(str(hit.get("largeImageURL") or hit.get("webformatURL") or ""))
            except Exception:
                continue
            _mark_used(run_dir, f"pixabayphoto:{hit.get('id')}")
            out.write_bytes(data)
            if not _keep(out, scene, claim):
                continue
            _write_credit(out, str(hit.get("tags") or "Photo"), str(hit.get("user") or "Pixabay"),
                          "Pixabay Content License", str(hit.get("pageURL") or ""))
            return f"Pixabay photo '{query}'"
    raise RuntimeError("no fitting photo")


def _open_licence(generate, name: str):
    """Openverse / Wikimedia search (image_assets) run on the scene's subject
    words instead of its styled prompt; they write their own credit file."""
    def step(scene, run_dir, out, landscape, claim, channel) -> str:
        # A plain stand-in channel: no genre words appended to the search, and
        # relevance judged against the search words themselves.
        plain = types.SimpleNamespace(builtin=False, genre="", image_style="", visuals="still")
        errors: list[str] = []
        for query, _must in _searches(scene, run_dir)[:3]:
            probe = dataclasses.replace(scene, label=query, image_prompt=query)
            try:
                generate(probe, out, plain, landscape=landscape, attempts=4)
            except Exception as exc:
                errors.append(str(exc))
                continue
            if _keep(out, scene, claim):
                return f"{name} image '{query}'"
        raise RuntimeError(errors[-1] if errors else "no fitting image")
    return step


# ------------------------------------------------------------------ clip frame

def _grab_frame(source: str, out: Path, at: float, landscape: bool, zoom: float = 1.0,
                fx: float = 0.5, fy: float = 0.5) -> bool:
    """One frame of a video (or a still) at `at` seconds, cropped/zoomed and fitted."""
    from .visuals import ffmpeg_bin

    width, height = (1920, 1080) if landscape else (1080, 1920)
    crop = (f"crop=iw/{zoom:.3f}:ih/{zoom:.3f}:(iw-iw/{zoom:.3f})*{fx:.2f}:(ih-ih/{zoom:.3f})*{fy:.2f},"
            if zoom > 1.0 else "")
    seek = ["-ss", f"{at:.2f}"] if at > 0 else []
    done = subprocess.run([
        ffmpeg_bin(), "-y", "-v", "error", *seek, "-i", source, "-frames:v", "1",
        "-vf", f"{crop}scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}",
        "-q:v", "2", str(out),
    ], capture_output=True, timeout=180)
    return done.returncode == 0 and out.exists() and out.stat().st_size > 20_000


def _clip_frame(scene, run_dir, out, landscape, claim, channel) -> str:
    """A frame of a DIFFERENT stock clip of the same subject, searched more
    broadly than the scene's own clip search (which already found nothing)."""
    from .clip_sources import _duration, _mark_used, _pixabay_file, _pixabay_search, _used, pixabay_api_key
    from .stock_video import _banned, _best_file, _names_must, _search, _used_ids
    from .thumbnails import pexels_api_key

    searches = _searches(scene, run_dir, broad=True)
    errors: list[str] = []
    key = pexels_api_key()
    if key:
        taken, rejected = _used_ids(run_dir), _used(run_dir)
        for query, must in searches:
            try:
                videos = _search(query, landscape, key)
            except Exception as exc:
                errors.append(f"Pexels: {exc}")
                break
            fitting = [v for v in videos if int(v.get("id") or 0) not in taken
                       and f"pexels:{v.get('id')}" not in rejected and not _banned(v)
                       and _best_file(v, landscape)
                       and (_names_must(v, must) if must else _fits(str(v.get("url")).replace("-", " "), query, ""))]
            random.shuffle(fitting)
            for video in fitting[:2]:
                link = str(_best_file(video, landscape)["link"])
                at = float(video.get("duration") or 4) * random.uniform(0.3, 0.7)
                _mark_used(run_dir, f"pexels:{video.get('id')}")
                if not _grab_frame(link, out, at, landscape) or not _keep(out, scene, claim):
                    _drop(out)
                    continue
                user = video.get("user") or {}
                out.with_suffix(out.suffix + ".pexels.json").write_text(json.dumps({
                    "provider": "pexels", "id": video.get("id"), "query": query,
                    "creator": user.get("name"), "source_page": video.get("url"),
                }, ensure_ascii=False, indent=2), encoding="utf-8")
                return f"frame of Pexels clip '{query}'"
    pix_key = pixabay_api_key()
    if pix_key:
        rejected = _used(run_dir)
        for query, must in searches:
            try:
                hits = _pixabay_search(query, pix_key)
            except Exception as exc:
                errors.append(f"Pixabay: {exc}")
                break
            fitting = [h for h in hits if f"pixabay:{h.get('id')}" not in rejected
                       and _pixabay_file(h, landscape) and _fits(str(h.get("tags") or ""), query, must)]
            random.shuffle(fitting)
            for hit in fitting[:2]:
                link = str(_pixabay_file(hit, landscape)["url"])
                seconds = float(hit.get("duration") or 0) or _duration(link)
                _mark_used(run_dir, f"pixabay:{hit.get('id')}")
                if not _grab_frame(link, out, seconds * random.uniform(0.3, 0.7), landscape) \
                        or not _keep(out, scene, claim):
                    _drop(out)
                    continue
                _write_credit(out, str(hit.get("tags") or "Video")[:60], str(hit.get("user") or "Pixabay"),
                              "Pixabay Content License", str(hit.get("pageURL") or ""))
                return f"frame of Pixabay clip '{query}'"
    if not key and not pix_key:
        raise RuntimeError("no Pexels or Pixabay key")
    raise RuntimeError(errors[-1] if errors else f"no clip for {', '.join(q for q, _ in searches) or 'this scene'}")


# ------------------------------------------------------------------ neighbour

def _scene_count(run_dir: Path, scene_number: int) -> int:
    starts = (_read_json(run_dir / "scene_timings.json", {}) or {}).get("starts") or []
    return max(len(starts), scene_number)


def _neighbour(scene, run_dir, out, landscape, claim, channel, scene_number=None, fun=False) -> str:
    """The nearest scene's own real picture or clip, zoomed into a different
    part so it is not an identical repeat. Capped at ~1 scene in 6."""
    if not scene_number:
        raise RuntimeError("scene number unknown")
    total = _scene_count(run_dir, scene_number)
    reused_path = run_dir / "gen" / REUSED
    reused = set(_read_json(reused_path, []))
    allowed = max(1, total // _REUSE_SHARE)
    if str(scene_number) not in reused and len(reused) >= allowed:
        raise RuntimeError(f"{len(reused)} of {total} scenes already reuse a neighbour's picture "
                           f"(limit {allowed})")
    manifest = _read_json(run_dir / "gen" / MANIFEST, {})
    for distance in range(1, total + 1):
        for number in (scene_number - distance, scene_number + distance):
            if number < 1 or number > total:
                continue
            row = manifest.get(str(number)) or {}
            picture = Path(row["path"]) if row.get("path") else None
            usable_picture = (picture is not None and picture.exists() and not row.get("reused")
                              and picture.suffix.lower() in _IMAGE_SUFFIXES
                              and (fun or not row.get("fun")))
            clips = [run_dir / f"clip_scene_{number:02}.mp4",
                     *sorted(run_dir.glob(f"clip_scene_{number:02}_*.mp4"))]
            clip = next((c for c in clips if c.exists() and c.stat().st_size > 100_000), None)
            if not usable_picture and clip is None:
                continue
            # A zoom into a corner the original framing barely showed; another
            # corner when that crop was already used by an earlier scene.
            corners = [(0.15, 0.25), (0.85, 0.25), (0.2, 0.75), (0.8, 0.75)]
            random.shuffle(corners)
            for fx, fy in corners:
                if usable_picture:
                    if not _grab_frame(str(picture), out, 0.0, landscape, 1.4, fx, fy):
                        break
                    source, what = picture, f"scene {number}'s picture"
                else:
                    from .clip_sources import _duration

                    seconds = _duration(str(clip)) or 4.0
                    if not _grab_frame(str(clip), out, seconds * 0.7, landscape, 1.3, fx, fy):
                        break
                    source, what = clip, f"a frame of scene {number}'s clip"
                if not _keep(out, scene, claim, no_check=True):
                    continue
                if usable_picture:
                    for credit in ("openverse.json", "wikimedia.json", "pexels.json"):
                        sibling = picture.with_suffix(picture.suffix + "." + credit)
                        if sibling.exists():
                            out.with_suffix(out.suffix + "." + credit).write_bytes(sibling.read_bytes())
                reused.add(str(scene_number))
                reused_path.write_text(json.dumps(sorted(reused, key=int)), encoding="utf-8")
                return f"{what} ({source.name}), zoomed into another part ({len(reused)}/{allowed} reused)"
    raise RuntimeError("no neighbouring scene has a real picture yet")


# ------------------------------------------------------------------ entry point

def _failed_names(errors: list[str]) -> str:
    text = " ".join(errors)
    names = [name for name in (*_AI_NAMES, "Pexels", "Openverse", "Wikimedia") if f"{name}:" in text]
    if "duplicate image rejected" in text:
        names.append("duplicate check")
    return ", ".join(names) or "AI image providers"


def fallback_scene_image(
    scene: Scene,
    run_dir: Path,
    channel,
    landscape: bool,
    errors: list[str],
    claim: Callable[[Path], bool],
    scene_number: int | None = None,
) -> Path | None:
    """Another REAL picture for this scene, or None (the caller then stops the video)."""
    kind = channel_kind(channel)
    if kind == "kids":
        return None
    from .stock_video import is_fun_scene

    fun = is_fun_scene(scene, run_dir)
    plain = _plain_scene(scene, channel)
    base = Path(scene.image).name or "scene.jpg"
    stem, suffix = Path(base).stem, Path(base).suffix or ".jpg"
    # "_fresh_" so the thumbnail fallback and dual-language re-use find it too.
    out = run_dir / "gen" / f"{stem}_fresh_alt{suffix}"
    out.parent.mkdir(parents=True, exist_ok=True)
    from .image_assets import generate_openverse_scene_image, generate_wikimedia_scene_image

    steps: list[tuple[str, Callable]] = []
    if kind in {"footage", "still"}:
        steps += [
            ("Pexels photo", _pexels_photo),
            ("Pixabay photo", _pixabay_photo),
            ("Openverse", _open_licence(generate_openverse_scene_image, "Openverse")),
            ("Wikimedia", _open_licence(generate_wikimedia_scene_image, "Wikimedia")),
            ("stock clip frame", _clip_frame),
        ]
    steps.append(("neighbour scene", lambda *a: _neighbour(*a, scene_number=scene_number, fun=fun)))
    where = f"scene {scene_number}" if scene_number else f"scene '{scene.label}'"
    failed = _failed_names(errors)
    for name, step in steps:
        _drop(out)
        try:
            what = step(plain, run_dir, out, landscape, claim, channel)
        except Exception as exc:
            print(f"[visuals] {where}: {name} fallback failed: {exc}")
            errors.append(f"{name}: {exc}")
            continue
        print(f"[visuals] {where}: {failed} failed; used {what}")
        record_picture(run_dir, scene_number, out, fun, reused=name == "neighbour scene")
        return out
    return None
