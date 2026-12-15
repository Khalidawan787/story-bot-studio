# GPU workflows (src/gpu_animation.py)

Off until `ENABLE_GPU_ANIMATION=true` is in `.env`. Then the bot sends the first
scene of each video (on the channels in `GPU_ANIMATION_CHANNELS`) to ComfyUI at
`COMFYUI_URL` and uses the clip it gets back.

## Adding a workflow

1. In ComfyUI, build and test the workflow (for example Wan 2.2 image-to-video,
   or a talking-head workflow such as LivePortrait).
2. Menu -> Workflow -> **Export (API)**. Save the file here, for example
   `wan_i2v.json`.
3. In the saved file, replace the values the bot should fill in with these texts
   (keep the quotes):

| Text           | The bot puts in                                        |
|----------------|--------------------------------------------------------|
| `"{{IMAGE}}"`  | the scene's picture (in the Load Image node)           |
| `"{{AUDIO}}"`  | the scene's voice (in a Load Audio node, lip-sync only)|
| `"{{PROMPT}}"` | what should move, from the scene's narration line      |
| `"{{NEGATIVE}}"` | things to avoid                                      |
| `"{{SEED}}"`   | a new random seed (a number)                           |
| `"{{WIDTH}}"`, `"{{HEIGHT}}"` | 480x832 for Shorts, 832x480 for long videos |
| `"{{FRAMES}}"` | GPU_ANIMATION_FRAMES (default 81, about 5 s at 16 fps)  |

4. Set `GPU_ANIMATION_WORKFLOW=<file name>` if it is not `wan_i2v.json`.

The output node must save a video (mp4, webm, webp or gif); the bot converts it
to mp4. If anything fails, the scene is made the usual way.
