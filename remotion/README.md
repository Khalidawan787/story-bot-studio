# Motion graphics (Remotion)

Overlays drawn by `src/motion_graphics.py` and laid over scene clips:
`HookTitle` (scene 1), `YearCounter` (future channels), `Timeline` (history channels).
Each renders on a transparent canvas (VP8 WebM with alpha) from JSON props.

    npm ci
    npx remotion studio src/index.ts            # preview and tweak
    npx remotion render src/index.ts HookTitle out.webm --codec=vp8 --pixel-format=yuva420p --image-format=png --props=props.json

Fonts in `public/` are under the SIL Open Font License (OFL-*.txt).
Remotion is free for individuals and companies of up to three people; larger
companies need a Remotion company license (https://www.remotion.dev/license).

## Animated scenes (`src/anim/`, rendered by `src/animation.py`)

A third entry point, switched on per channel with `"animation": ["space"]` and/or
`["animals"]` in channels.json (off when the field is missing):

- `SpaceScene` (Three.js via `@remotion/three`): `kind` = planet (`body` earth, mars,
  moon, jupiter, saturn, sun), starfield, galaxy, orbit, asteroid, spaceship,
  blackhole. Becomes a scene's footage.
- `LottieScene` (`@remotion/lottie`): a doodle animal from `public/lottie/` with a
  reaction icon, on a gradient, or as a transparent sticker over a scene.

    npx remotion render src/anim/index.ts SpaceScene out.mp4 --gl=swangle --props='{"kind":"planet","body":"saturn","seconds":5}'
    npx remotion render src/anim/index.ts LottieScene out.webm --codec=vp8 --pixel-format=yuva420p --image-format=png --props='{"animal":"owl","reaction":"question","background":"transparent","seconds":4}'

`--gl=swangle` (software WebGL) is what works on GitHub's CPU-only runners.
Asset sources and licences: `public/anim/CREDITS.md`. The Lottie files are made by
`python tools/make_lottie.py`.
