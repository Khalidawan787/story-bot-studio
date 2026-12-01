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
