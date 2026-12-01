import React from "react";
import {
  AbsoluteFill, Easing, interpolate, spring, staticFile, useCurrentFrame, useVideoConfig,
} from "remotion";

export type OverlayProps = {
  width: number; height: number; seconds: number;
  text: string; font: string; color: string; accent: string;
  from: number; to: number; label: string; year: number;
};

const fontFace = (file: string) => {
  const family = file.replace(/\.[a-z]+$/i, "");
  return { family, css: `@font-face{font-family:'${family}';src:url('${staticFile(file)}');}` };
};

// Fades every overlay out over its last 12 frames so it leaves the scene softly.
const useExit = () => {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();
  return interpolate(frame, [durationInFrames - 12, durationInFrames], [1, 0], {
    extrapolateLeft: "clamp", extrapolateRight: "clamp",
  });
};

/** The hook: its words pop in one by one, the key word in the accent colour. */
export const HookTitle: React.FC<OverlayProps> = ({ text, font, color, accent, width, height }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const face = fontFace(font);
  const exit = useExit();
  const words = text.toUpperCase().split(/\s+/).filter(Boolean).slice(0, 8);
  const key = words.reduce((best, w, i) => (w.replace(/\W/g, "").length > words[best].replace(/\W/g, "").length ? i : best), 0);
  const portrait = height > width;
  const size = Math.round((portrait ? width * 0.088 : height * 0.1) * (words.length > 5 ? 0.82 : 1));
  return (
    <AbsoluteFill style={{ justifyContent: "flex-start", alignItems: "center", paddingTop: portrait ? height * 0.055 : height * 0.06, opacity: exit }}>
      <style>{face.css}</style>
      <div style={{
        display: "flex", flexWrap: "wrap", justifyContent: "center", gap: `${size * 0.12}px ${size * 0.28}px`,
        maxWidth: width * (portrait ? 0.86 : 0.7), fontFamily: `'${face.family}'`, fontSize: size, lineHeight: 1.05,
        textAlign: "center",
      }}>
        {words.map((word, i) => {
          const s = spring({ frame: frame - 3 - i * 4, fps, config: { damping: 11, stiffness: 140, mass: 0.6 } });
          return (
            <span key={i} style={{
              display: "inline-block", color: i === key ? accent : color,
              transform: `translateY(${(1 - s) * size * 0.9}px) scale(${0.6 + 0.4 * s})`, opacity: Math.min(1, s * 1.4),
              textShadow: `0 ${size * 0.06}px ${size * 0.18}px rgba(0,0,0,0.75), 0 0 ${size * 0.04}px rgba(0,0,0,0.9)`,
            }}>{word}</span>
          );
        })}
      </div>
    </AbsoluteFill>
  );
};

/** A year counting up (or down) to the year the scene is about. */
export const YearCounter: React.FC<OverlayProps> = ({ from, to, label, font, color, accent, width, height }) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const face = fontFace(font);
  const exit = useExit();
  const t = interpolate(frame, [4, durationInFrames * 0.6], [0, 1], {
    extrapolateLeft: "clamp", extrapolateRight: "clamp", easing: Easing.out(Easing.cubic),
  });
  const value = Math.round(from + (to - from) * t);
  const pop = spring({ frame: frame - Math.round(durationInFrames * 0.6), fps, config: { damping: 8, stiffness: 160 } });
  const portrait = height > width;
  const size = portrait ? width * 0.26 : height * 0.3;
  const barWidth = (portrait ? width * 0.62 : width * 0.36) * t;
  return (
    <AbsoluteFill style={{ justifyContent: "flex-start", alignItems: "center", paddingTop: portrait ? height * 0.14 : height * 0.12, opacity: exit }}>
      <style>{face.css}</style>
      <div style={{ fontFamily: `'${face.family}'`, fontSize: size, color: t >= 1 ? accent : color, lineHeight: 1,
        transform: `scale(${1 + 0.12 * pop * (t >= 1 ? 1 : 0)})`,
        textShadow: `0 ${size * 0.05}px ${size * 0.15}px rgba(0,0,0,0.7)` }}>{value}</div>
      <div style={{ height: size * 0.06, width: barWidth, background: accent, borderRadius: 99, marginTop: size * 0.08,
        boxShadow: `0 0 ${size * 0.12}px ${accent}` }} />
      {label ? <div style={{ fontFamily: `'${face.family}'`, fontSize: size * 0.2, color, marginTop: size * 0.12,
        letterSpacing: "0.08em", textShadow: "0 4px 14px rgba(0,0,0,0.8)" }}>{label.toUpperCase()}</div> : null}
    </AbsoluteFill>
  );
};

/** A timeline sliding in, with a marker travelling to the year of the scene. */
export const Timeline: React.FC<OverlayProps> = ({ year, label, font, color, accent, width, height }) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const face = fontFace(font);
  const exit = useExit();
  const portrait = height > width;
  const lineW = portrait ? width * 0.8 : width * 0.6;
  const unit = portrait ? width * 0.05 : height * 0.05;
  const grow = interpolate(frame, [0, 18], [0, 1], { extrapolateRight: "clamp", easing: Easing.out(Easing.cubic) });
  const start = Math.floor((year - 150) / 100) * 100;
  const end = start + 400;
  const ticks = [0, 1, 2, 3, 4].map((i) => start + i * 100);
  const travel = interpolate(frame, [14, durationInFrames * 0.65], [0, (year - start) / (end - start)], {
    extrapolateLeft: "clamp", extrapolateRight: "clamp", easing: Easing.inOut(Easing.cubic),
  });
  const land = spring({ frame: frame - Math.round(durationInFrames * 0.65), fps, config: { damping: 9 } });
  return (
    <AbsoluteFill style={{ justifyContent: "flex-start", alignItems: "center", paddingTop: portrait ? height * 0.16 : height * 0.14, opacity: exit }}>
      <style>{face.css}</style>
      <div style={{ position: "relative", width: lineW, height: unit * 5 }}>
        <div style={{ position: "absolute", top: unit * 2.4, left: 0, height: unit * 0.16, width: lineW * grow,
          background: color, opacity: 0.9, boxShadow: "0 2px 10px rgba(0,0,0,0.7)" }} />
        {ticks.map((t, i) => (
          <div key={t} style={{ position: "absolute", left: (lineW * i) / 4 - unit * 1.5, top: unit * 2.9, width: unit * 3,
            textAlign: "center", fontFamily: `'${face.family}'`, fontSize: unit * 0.55, color,
            opacity: grow * 0.85, textShadow: "0 2px 8px rgba(0,0,0,0.9)" }}>{t}</div>
        ))}
        <div style={{ position: "absolute", left: lineW * travel - unit * 2, top: 0, width: unit * 4, textAlign: "center",
          fontFamily: `'${face.family}'`, color: accent, fontSize: unit * (1.1 + 0.25 * land),
          textShadow: "0 3px 12px rgba(0,0,0,0.9)" }}>{year}</div>
        <div style={{ position: "absolute", left: lineW * travel - unit * 0.35, top: unit * 2.1, width: unit * 0.7,
          height: unit * 0.7, borderRadius: "50%", background: accent, boxShadow: `0 0 ${unit}px ${accent}` }} />
      </div>
      {label ? <div style={{ fontFamily: `'${face.family}'`, fontSize: unit * 0.9, color, marginTop: unit * 0.6,
        maxWidth: lineW, textAlign: "center", opacity: land, textShadow: "0 3px 12px rgba(0,0,0,0.9)" }}>{label}</div> : null}
    </AbsoluteFill>
  );
};
