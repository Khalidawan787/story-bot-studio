// Map story videos (src/map_video.py). A separate entry point, so the
// overlay compositions in ../Root.tsx are untouched.
import { registerRoot } from "remotion";
import { MapRoot } from "./MapStory";

registerRoot(MapRoot);
