import React, { useEffect, useState } from "react";
import { Lottie, type LottieAnimationData } from "@remotion/lottie";
import {
  AbsoluteFill, cancelRender, continueRender, delayRender, interpolate, spring, staticFile, useCurrentFrame,
  useVideoConfig,
} from "remotion";

// A doodle character (public/lottie/<name>.json, remotion/tools/make_lottie.py)
// with an optional reaction icon beside it.
//
//   background "gradient" / "plain": a full frame (a scene of its own)
//   background "transparent": a sticker laid over a scene's footage
//     (src/animation.py renders it as VP8 WebM with alpha)

export type LottieProps = {
  animal: string; reaction: string; background: "gradient" | "plain" | "transparent";
  colors: [string, string]; caption: string; seconds: number; font: string; color: string; accent: string;
  // Sticker placement for the transparent overlay, in frame fractions.
  x: number; y: number; size: number;
  width?: number; height?: number;
};

const useAnimation = (name: string) => {
  const [data, setData] = useState<LottieAnimationData | null>(null);
  const [handle] = useState(() => (name ? delayRender(`Loading lottie/${name}.json`) : null));
  useEffect(() => {
    if (!name || handle === null) return;
    fetch(staticFile(`lottie/${name}.json`))
      .then((r) => {
        if (!r.ok) throw new Error(`lottie/${name}.json: ${r.status}`);
        return r.json();
      })
      .then((json) => {
        setData(json);
        continueRender(handle);
      })
      .catch((err) => cancelRender(err));
  }, [name, handle]);
  return data;
};

const fontFace = (file: string) => {
  const family = file.replace(/\.[a-z]+$/i, "");
  return { family, css: `@font-face{font-family:'${family}';src:url('${staticFile(file)}');}` };
};

export const LottieScene: React.FC<LottieProps> = (props) => {
  const { animal, reaction, background, colors, caption, font, color, accent } = props;
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames } = useVideoConfig();
  const main = useAnimation(animal);
  const extra = useAnimation(reaction);
  const sticker = background === "transparent";
  const enter = spring({ frame, fps, config: { damping: 10, stiffness: 130, mass: 0.7 } });
  const pop = spring({ frame: frame - 10, fps, config: { damping: 8, stiffness: 160, mass: 0.5 } });
  const exit = interpolate(frame, [durationInFrames - 10, durationInFrames], [1, 0], {
    extrapolateLeft: "clamp", extrapolateRight: "clamp",
  });
  const size = sticker ? Math.min(width, height) * props.size : Math.min(width, height) * 0.82;
  const cx = sticker ? width * props.x : width / 2;
  const cy = sticker ? height * props.y : height * 0.47;
  const face = fontFace(font);
  const bg = background === "gradient"
    ? `radial-gradient(circle at 50% 42%, ${colors[0]} 0%, ${colors[1]} 78%)`
    : background === "plain" ? colors[0] : "transparent";
  return (
    <AbsoluteFill style={{ background: bg }}>
      <div style={{
        position: "absolute", left: cx - size / 2, top: cy - size / 2, width: size, height: size,
        transform: `scale(${enter * exit}) rotate(${(1 - enter) * -12}deg)`, opacity: Math.min(1, enter * 2),
      }}>
        {sticker ? (
          // A white sticker disc with the doodle's thick outline keeps the
          // character readable over any footage.
          <div style={{ position: "absolute", inset: size * 0.02, borderRadius: "50%", background: "#FFFDF5",
            border: `${Math.round(size * 0.025)}px solid #1A1A1A`, boxShadow: `0 ${size * 0.03}px ${size * 0.06}px rgba(0,0,0,0.45)` }} />
        ) : (
          <div style={{ position: "absolute", left: size * 0.18, right: size * 0.18, bottom: size * 0.02, height: size * 0.08,
            borderRadius: "50%", background: "rgba(0,0,0,0.12)" }} />
        )}
        {main ? <Lottie animationData={main} loop style={{ position: "absolute", inset: sticker ? size * 0.01 : 0 }} /> : null}
        {extra ? (
          <div style={{ position: "absolute", width: size * 0.42, height: size * 0.42,
            ...(sticker && props.x > 0.5 ? { left: -size * 0.2 } : { right: sticker ? -size * 0.2 : 0 }),
            top: sticker ? -size * 0.16 : -size * 0.12,
            transform: `scale(${pop})` }}>
            {sticker ? <div style={{ position: "absolute", inset: size * 0.02, borderRadius: "50%", background: "#FFFDF5",
              border: `${Math.round(size * 0.018)}px solid #1A1A1A` }} /> : null}
            <Lottie animationData={extra} loop style={{ position: "absolute", inset: sticker ? size * 0.05 : 0 }} />
          </div>
        ) : null}
      </div>
      {caption ? (
        <AbsoluteFill style={{ justifyContent: "flex-start", alignItems: "center", paddingTop: height * 0.08, opacity: exit }}>
          <style>{face.css}</style>
          <div style={{ fontFamily: `'${face.family}'`, fontSize: width * 0.08, color, textAlign: "center", maxWidth: width * 0.86,
            transform: `scale(${0.7 + 0.3 * pop})`, opacity: Math.min(1, pop * 1.4),
            WebkitTextStroke: `${width * 0.006}px #1A1A1A`, paintOrder: "stroke fill",
            textShadow: `0 ${width * 0.008}px 0 #1A1A1A` }}>
            {caption.toUpperCase()}
          </div>
          <div style={{ height: width * 0.012, width: width * 0.2 * pop, background: accent, borderRadius: 99, marginTop: width * 0.02 }} />
        </AbsoluteFill>
      ) : null}
    </AbsoluteFill>
  );
};
