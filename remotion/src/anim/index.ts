// Animated scenes (src/animation.py): 3D space shots and doodle Lottie
// characters. A separate entry point, so the overlays (../Root.tsx) and the
// map videos (../map) are untouched.
import { registerRoot } from "remotion";
import { AnimRoot } from "./AnimRoot";

registerRoot(AnimRoot);
