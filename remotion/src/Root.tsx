import React from "react";
import { Composition } from "remotion";
import { HookTitle, Timeline, YearCounter, type OverlayProps } from "./Overlays";

// Every overlay is drawn on a transparent canvas and laid over a scene by
// src/motion_graphics.py. Size and length come from the props, so one
// composition serves Shorts (1080x1920) and long videos (1920x1080).
const defaults: OverlayProps = {
  width: 1080, height: 1920, seconds: 3, text: "WHAT HAPPENS NEXT?", font: "Montserrat-ExtraBold.ttf",
  color: "#FFFFFF", accent: "#FF6A00", from: 2026, to: 2050, label: "", year: 1742,
};

const meta = ({ props }: { props: OverlayProps }) => ({
  width: props.width, height: props.height, durationInFrames: Math.round(props.seconds * 30), fps: 30,
});

export const Root: React.FC = () => (
  <>
    <Composition id="HookTitle" component={HookTitle} defaultProps={defaults}
      width={1080} height={1920} fps={30} durationInFrames={90} calculateMetadata={meta} />
    <Composition id="YearCounter" component={YearCounter} defaultProps={defaults}
      width={1080} height={1920} fps={30} durationInFrames={75} calculateMetadata={meta} />
    <Composition id="Timeline" component={Timeline} defaultProps={defaults}
      width={1080} height={1920} fps={30} durationInFrames={75} calculateMetadata={meta} />
  </>
);
