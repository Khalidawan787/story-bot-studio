"""Real AI video for chosen scenes, made on a GPU running ComfyUI (OFF by default).

For later, when there is a GPU (a cloud GPU such as RunPod, or a PC with an
NVIDIA card) running ComfyUI with a video model such as Wan 2.2 (image to
video) or a talking-head workflow such as LivePortrait. The bot then turns the
first scene(s) of a video into a real moving clip instead of a still with a
camera move; every other scene is made as before.

Switch on in .env:
    ENABLE_GPU_ANIMATION=true
    COMFYUI_URL=http://<the GPU machine>:8188     (shared with the thumbnails)
    GPU_ANIMATION_CHANNELS=crime,whydently       (or "all")
    GPU_ANIMATION_SCENES=1                       (how many opening scenes, default 1)
    GPU_ANIMATION_WORKFLOW=wan_i2v.json          (a file in data/comfy_workflows/)

The workflow is the owner's own ComfyUI workflow, saved with "Export (API)".
Where it should take the bot's values, put these texts instead (see
data/comfy_workflows/README.md):
    "{{IMAGE}}"   the scene's picture (uploaded to ComfyUI first)
    "{{AUDIO}}"   the scene's voice, for talking-head / lip-sync workflows
    "{{PROMPT}}"  what should move, from the scene's line
    "{{NEGATIVE}}" "{{SEED}}" "{{WIDTH}}" "{{HEIGHT}}" "{{FRAMES}}"
Anything that fails (no server, no workflow, a timeout) leaves the scene as before.
"""
from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path

from .config import settings

WORKFLOW_DIR = settings.root / "data" / "comfy_workflows"
NEGATIVE = "blurry, distorted, extra limbs, deformed hands, text, watermark, flicker, low quality"


def _flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def wanted(channel, scene_number: int) -> bool:
    if not _flag("ENABLE_GPU_ANIMATION") or channel is None:
        return False
    chosen = [c.strip().lower() for c in os.getenv("GPU_ANIMATION_CHANNELS", "").split(",") if c.strip()]
    if "all" not in chosen and str(getattr(channel, "id", "")).lower() not in chosen:
        return False
    try:
        scenes = max(0, int(os.getenv("GPU_ANIMATION_SCENES", "1")))
    except ValueError:
        scenes = 1
    return 1 <= scene_number <= scenes


def fill(graph, values: dict):
    """Put the bot's values where the workflow has "{{NAME}}" (whole strings or inside text)."""
    if isinstance(graph, dict):
        return {k: fill(v, values) for k, v in graph.items()}
    if isinstance(graph, list):
        return [fill(v, values) for v in graph]
    if isinstance(graph, str):
        for name, value in values.items():
            mark = "{{" + name + "}}"
            if graph == mark:
                return value  # keeps numbers as numbers
            if mark in graph:
                graph = graph.replace(mark, str(value))
        return graph
    return graph


def _upload(path: Path) -> str:
    import requests

    with path.open("rb") as handle:
        reply = requests.post(f"{settings.comfyui_url}/upload/image", files={"image": (path.name, handle)},
                              data={"overwrite": "true"}, timeout=120)
    reply.raise_for_status()
    data = reply.json()
    return f"{data.get('subfolder')}/{data['name']}" if data.get("subfolder") else data["name"]


def _run(graph: dict, out: Path) -> Path:
    import requests

    reply = requests.post(f"{settings.comfyui_url}/prompt", json={"prompt": graph}, timeout=60)
    reply.raise_for_status()
    prompt_id = reply.json()["prompt_id"]
    deadline = time.time() + int(os.getenv("GPU_ANIMATION_TIMEOUT", "1800"))
    while time.time() < deadline:
        time.sleep(5)
        history = requests.get(f"{settings.comfyui_url}/history/{prompt_id}", timeout=30).json()
        entry = history.get(prompt_id)
        if not entry:
            continue
        if (entry.get("status") or {}).get("status_str") == "error":
            raise RuntimeError("ComfyUI reported an error")
        for node in (entry.get("outputs") or {}).values():
            for key in ("videos", "gifs", "images"):
                for item in node.get(key) or []:
                    name = str(item.get("filename") or "")
                    if name.lower().endswith((".mp4", ".webm", ".webp", ".gif", ".mov")):
                        params = {"filename": name, "subfolder": item.get("subfolder", ""),
                                  "type": item.get("type", "output")}
                        media = requests.get(f"{settings.comfyui_url}/view", params=params, timeout=300)
                        media.raise_for_status()
                        raw = out.with_suffix(Path(name).suffix)
                        raw.write_bytes(media.content)
                        return raw
        if entry.get("outputs"):
            raise RuntimeError("the workflow finished without a video")
    raise TimeoutError("ComfyUI took too long")


def _to_mp4(raw: Path, out: Path) -> Path:
    import subprocess

    from .visuals import ffmpeg_bin

    if raw.suffix.lower() == ".mp4":
        raw.replace(out)
        return out
    subprocess.run([ffmpeg_bin(), "-y", "-v", "error", "-i", str(raw), "-an", "-pix_fmt", "yuv420p",
                    "-c:v", "libx264", "-crf", "18", str(out)], check=True, timeout=600)
    raw.unlink(missing_ok=True)
    return out


def scene_clip(scene, output_path: Path, run_dir: Path, channel, content_type: str) -> Path | None:
    """A real AI clip for this scene, or None (then the scene is made as before)."""
    try:
        number = int(output_path.stem.rsplit("_", 1)[-1])
    except ValueError:
        return None
    if not wanted(channel, number):
        return None
    clip = Path(run_dir) / f"gpu_{output_path.stem}.mp4"
    if clip.exists() and clip.stat().st_size > 50_000:
        return clip
    workflow = WORKFLOW_DIR / os.getenv("GPU_ANIMATION_WORKFLOW", "wan_i2v.json")
    try:
        if not workflow.exists():
            raise FileNotFoundError(f"no workflow {workflow.name} in data/comfy_workflows/")
        from .visuals import resolve_scene_image

        long = content_type == "long"
        image = resolve_scene_image(scene, Path(run_dir), channel, landscape=long, scene_number=number)
        audio = Path(run_dir) / f"voice_{output_path.stem}.mp3"
        values = {
            "IMAGE": _upload(Path(image)),
            "AUDIO": _upload(audio) if audio.exists() else "",
            "PROMPT": f"{scene.image_prompt or scene.line}. Smooth natural motion, cinematic, consistent subject.",
            "NEGATIVE": NEGATIVE,
            "SEED": random.randint(1, 2**31 - 1),
            "WIDTH": 832 if long else 480,
            "HEIGHT": 480 if long else 832,
            "FRAMES": int(os.getenv("GPU_ANIMATION_FRAMES", "81")),
        }
        graph = fill(json.loads(workflow.read_text(encoding="utf-8")), values)
        started = time.time()
        made = _to_mp4(_run(graph, clip), clip)
        print(f"[gpu] {output_path.stem}: AI clip in {time.time() - started:.0f} s")
        return made
    except Exception as exc:
        print(f"[gpu] {output_path.stem}: made as before ({exc})")
        return None
