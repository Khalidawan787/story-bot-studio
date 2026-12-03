import React from "react";
import { Composition } from "remotion";
import { SpaceScene, type SpaceProps } from "./SpaceScene";
import { LottieScene, type LottieProps } from "./LottieScene";

// Clips are kept short (src/animation.py caps them at ~6 s) because 3D frames
// are drawn in software on GitHub's CPU-only runners.
const MAX_SECONDS = 8;
const frames = (seconds: number) => Math.max(15, Math.round(Math.min(MAX_SECONDS, seconds || 5) * 30));

const space: SpaceProps = {
  kind: "planet", body: "earth", seconds: 5, caption: "", seed: 7,
  font: "Montserrat-ExtraBold.ttf", color: "#FFFFFF", accent: "#FF6A00",
};

const lottie: LottieProps = {
  animal: "owl", reaction: "question", background: "gradient", colors: ["#FFF6D6", "#FFC9A8"], caption: "",
  seconds: 4, font: "ArchivoBlack-Regular.ttf", color: "#FFFFFF", accent: "#FFC928", x: 0.74, y: 0.22, size: 0.36,
};

// Size comes from the props too: 1080x1920 for Shorts, 1920x1080 for long videos.
const meta = ({ props }: { props: { seconds: number; width?: number; height?: number } }) => ({
  durationInFrames: frames(props.seconds), width: props.width || 1080, height: props.height || 1920,
});

export const AnimRoot: React.FC = () => (
  <>
    <Composition id="SpaceScene" component={SpaceScene} defaultProps={space} width={1080} height={1920} fps={30}
      durationInFrames={150} calculateMetadata={meta} />
    <Composition id="LottieScene" component={LottieScene} defaultProps={lottie} width={1080} height={1920} fps={30}
      durationInFrames={120} calculateMetadata={meta} />
  </>
);
