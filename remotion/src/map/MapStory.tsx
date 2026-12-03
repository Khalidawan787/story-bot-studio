import React from "react";
import {
  AbsoluteFill, Composition, Easing, Img, interpolate, spring, staticFile, useCurrentFrame, useVideoConfig,
} from "remotion";

// A history story told on a satellite map (src/map_video.py writes the props).
// Every map layer lives in the basemap's own pixels inside ONE camera div, so
// borders, labels, arrows and icons always stay on the map while the camera moves.
//
// Motion, besides the camera: borders draw themselves on, a new colour spreads
// across a country from where it came from, arrows (armies, ships, journeys)
// draw across the map with a marker riding along them, a year stamp counts up,
// icons pop then float (a ship sails, swords swing), and a battle shakes the frame.

type Word = { w: string; t: number };
type Icon = { at: string; icon: string; file: string };
type Arrow = { from: string; to: string };
type Line = {
  text: string; focus: string[]; fill: Record<string, string>; labels: string[]; icons: Icon[];
  arrows?: Arrow[]; start: number; end: number; words: Word[];
  chapter?: string; chapter_no?: number; // long videos: the first line of each chapter
};
type Cam = { x: number; y: number; s: number };
type Shape = { d: string; label: [number, number]; size: number };
export type MapProps = {
  title: string; seconds: number; lines: Line[]; colors: Record<string, string>;
  basemap: { w: number; h: number }; shapes: Record<string, Shape>; overview: Cam; cams: Cam[];
  clean?: boolean; // map only: no title, captions or year (the thumbnail's background)
  wide?: boolean; // the 1920x1080 long video (MapStoryWide)
};

// Screen layout. TALL is the vertical Short (1080x1920) exactly as it always
// was; WIDE is the long 16:9 video (1920x1080): the subject in the middle,
// captions in the lower band, title/year/chapter cards along the top.
type Layout = {
  w: number; h: number;
  u: number; // size of map marks (labels, icons, arrows) against the Short's
  reach: number; // a compass arrow's length on screen
  keepX: number; keepTop: number; keepBottom: number; // arrows stay this far inside the frame
  caption: React.CSSProperties; captionSize: number; captionStroke: number; captionGap: number; perGroup: number;
  title: React.CSSProperties; titleSize: number;
  year: React.CSSProperties; yearSize: number;
  credit: React.CSSProperties;
  outro: React.CSSProperties; outroSize: number; outroText: string;
};
const TALL: Layout = {
  w: 1080, h: 1920, u: 1, reach: 420, keepX: 120, keepTop: 260, keepBottom: 260,
  caption: { left: 60, right: 60, top: 1380 }, captionSize: 84, captionStroke: 12, captionGap: 12, perGroup: 3,
  title: { left: 70, right: 70, top: 230 }, titleSize: 92,
  year: { left: 0, right: 0, top: 210, justifyContent: "center" }, yearSize: 120,
  credit: { left: 0, right: 0, bottom: 70, textAlign: "center", fontSize: 22 },
  outro: { left: 60, right: 60, top: 1380 }, outroSize: 76, outroText: "FOLLOW FOR MORE MAP STORIES",
};
const WIDE: Layout = {
  w: 1920, h: 1080, u: 0.8, reach: 330, keepX: 150, keepTop: 120, keepBottom: 250,
  caption: { left: 160, right: 160, bottom: 74 }, captionSize: 68, captionStroke: 11, captionGap: 10, perGroup: 4,
  title: { left: 200, right: 200, top: 70 }, titleSize: 84,
  year: { right: 60, top: 44, justifyContent: "flex-end" }, yearSize: 78,
  credit: { right: 26, bottom: 14, textAlign: "right", fontSize: 17 },
  outro: { left: 160, right: 160, bottom: 80 }, outroSize: 64, outroText: "SUBSCRIBE FOR MORE MAP STORIES",
};
const layoutFor = (width: number, height: number): Layout => (width > height ? WIDE : TALL);

const FONT = "ArchivoBlackMap";
const MOVE = 0.75; // seconds a camera move takes
const SPREAD = 0.9; // seconds a new colour takes to cover a country
const ease = Easing.inOut(Easing.cubic);
const clamp = { extrapolateLeft: "clamp", extrapolateRight: "clamp" } as const;
const DIRS: Record<string, [number, number]> = {
  north: [0, -1], south: [0, 1], east: [1, 0], west: [-1, 0],
  northeast: [0.7, -0.7], northwest: [-0.7, -0.7], southeast: [0.7, 0.7], southwest: [-0.7, 0.7],
};
const BATTLE = new Set(["swords", "explosion", "fire", "skull"]);

const lerpCam = (a: Cam, b: Cam, k: number): Cam => {
  const e = ease(Math.min(1, Math.max(0, k)));
  return { x: a.x + (b.x - a.x) * e, y: a.y + (b.y - a.y) * e, s: Math.exp(Math.log(a.s) + (Math.log(b.s) - Math.log(a.s)) * e) };
};

function cameraAt(t: number, p: MapProps): Cam {
  const wide = { ...p.overview, s: p.overview.s * 0.82 };
  let cam = lerpCam(wide, p.cams[0], (t - 0.1) / 1.3);
  for (let i = 1; i < p.lines.length; i++) {
    const at = p.lines[i].start - 0.3;
    if (t >= at) cam = lerpCam(p.cams[i - 1], p.cams[i], (t - at) / MOVE);
  }
  const last = p.lines[p.lines.length - 1];
  if (t > last.end + 0.1) cam = lerpCam(p.cams[p.cams.length - 1], p.overview, (t - last.end - 0.1) / 1.1);
  // Within a line the camera keeps pushing in slowly (Ken Burns), never still.
  const line = [...p.lines].reverse().find((l) => l.start <= t);
  const push = line ? 1 + 0.035 * Math.min(1, (t - line.start) / Math.max(1, line.end - line.start)) : 1;
  return { ...cam, s: cam.s * push };
}

// Where an arrow ends: another place, or a compass direction off the start.
// `cam` is the line's camera: the whole arrow, head included, stays on screen.
function arrowEnds(a: Arrow, p: MapProps, cam: Cam, L: Layout): [number, number, number, number] | null {
  const from = p.shapes[a.from];
  if (!from) return null;
  const [x0, y0] = from.label;
  const to = p.shapes[a.to];
  let x1: number;
  let y1: number;
  if (to) {
    [x1, y1] = to.label;
  } else {
    const dir = DIRS[a.to];
    if (!dir) return null;
    const reach = L.reach / cam.s; // about a third of the screen
    x1 = x0 + dir[0] * reach;
    y1 = y0 + dir[1] * reach;
  }
  const mx = (L.w / 2 - L.keepX) / cam.s;
  const top = (L.h / 2 - L.keepTop) / cam.s;
  const bottom = (L.h / 2 - L.keepBottom) / cam.s;
  const kx = (v: number) => Math.min(cam.x + mx, Math.max(cam.x - mx, v));
  const ky = (v: number) => Math.min(cam.y + bottom, Math.max(cam.y - top, v));
  return [kx(x0), ky(y0), kx(x1), ky(y1)];
}

type FillState = { color: string; prev: string; since: number; origin: [number, number] | null };

function fillsAt(t: number, p: MapProps, L: Layout): Record<string, FillState> {
  const state: Record<string, FillState> = {};
  p.lines.forEach((line, li) => {
    if (line.start > t) return;
    for (const [name, colour] of Object.entries(line.fill)) {
      const before = state[name]?.color ?? "none";
      // The colour spreads from where an arrow into this place starts.
      const arrow = (line.arrows || []).find((a) => a.to === name);
      const ends = arrow ? arrowEnds(arrow, p, p.cams[li], L) : null;
      state[name] = { color: colour, prev: before, since: line.start + (arrow ? 0.6 : 0), origin: ends ? [ends[0], ends[1]] : null };
    }
  });
  return state;
}

const Caption: React.FC<{ line: Line | undefined; t: number; L: Layout }> = ({ line, t, L }) => {
  if (!line || t > line.end + 0.25 || !line.words.length) return null;
  const words = line.words;
  let current = 0;
  words.forEach((w, i) => { if (w.t <= t) current = i; });
  // Even groups of up to 3 words (4 on a wide screen), so no word is left on its own.
  const groups = Math.max(1, Math.ceil(words.length / L.perGroup));
  const per = words.length / groups;
  const g = Math.min(groups - 1, Math.floor(current / per));
  const chunk = Math.round(g * per);
  const shown = words.slice(chunk, Math.round((g + 1) * per));
  const bump = interpolate(t - words[current].t, [0, 0.12], [1.12, 1], clamp);
  return (
    <div style={{
      position: "absolute", ...L.caption, textAlign: "center", fontFamily: FONT,
      fontSize: L.captionSize, lineHeight: 1.1, color: "#FFFFFF", textTransform: "uppercase",
      WebkitTextStroke: `${L.captionStroke}px #000`, paintOrder: "stroke fill", letterSpacing: 1,
    }}>
      {shown.map((w, i) => {
        const on = chunk + i === current;
        return (
          <span key={i} style={{
            display: "inline-block", margin: `0 ${L.captionGap}px`, color: on ? "#FFD23F" : "#FFFFFF",
            transform: on ? `scale(${bump})` : undefined,
          }}>{w.w.replace(/[.,!?;:]+$/, "")}</span>
        );
      })}
    </div>
  );
};

// A big year that counts up to the year the line names ("In 1580, ...").
const YearStamp: React.FC<{ line: Line | undefined; t: number; fps: number; frame: number; L: Layout }> = ({ line, t, fps, frame, L }) => {
  if (!line) return null;
  const m = line.text.match(/\b(1[0-9]{3}|20[0-2][0-9])\b/);
  if (!m) return null;
  const year = Number(m[1]);
  const since = t - line.start;
  if (since > line.end - line.start + 0.2) return null;
  const shown = Math.round(interpolate(since, [0, 0.7], [year - 60, year], { ...clamp, easing: Easing.out(Easing.cubic) }));
  const pop = spring({ frame: frame - Math.round(line.start * fps), fps, config: { damping: 9, stiffness: 160 } });
  const fade = interpolate(since, [line.end - line.start - 0.1, line.end - line.start + 0.2], [1, 0], clamp);
  return (
    <div style={{
      position: "absolute", ...L.year, display: "flex", opacity: fade,
    }}>
      <div style={{
        transform: `scale(${pop}) rotate(-4deg)`, padding: `${6 * L.u}px ${36 * L.u}px`, borderRadius: 18 * L.u,
        background: "#FFD23F", border: `${8 * L.u}px solid #111`, boxShadow: `0 ${10 * L.u}px 0 rgba(0,0,0,0.45)`,
        fontFamily: FONT, fontSize: L.yearSize, color: "#111", letterSpacing: 4,
      }}>{shown}</div>
    </div>
  );
};

// Long videos: "CHAPTER 2" and its title slide in at the top left when a
// chapter starts (after the opening title has gone), and slide out again.
const ChapterCard: React.FC<{ lines: Line[]; t: number }> = ({ lines, t }) => {
  const head = [...lines].reverse().find((l) => l.chapter && l.start - 0.9 <= t);
  if (!head || !head.chapter) return null;
  const from = Math.max(head.start - 0.9, 3.2);
  const since = t - from;
  const stay = 4.2;
  if (since < 0 || since > stay) return null;
  const inK = interpolate(since, [0, 0.45], [0, 1], { ...clamp, easing: Easing.out(Easing.cubic) });
  const outK = interpolate(since, [stay - 0.4, stay], [1, 0], clamp);
  const bar = interpolate(since, [0.15, 0.7], [0, 1], { ...clamp, easing: Easing.out(Easing.cubic) });
  return (
    <div style={{
      position: "absolute", left: 60, top: 56, opacity: outK,
      transform: `translateX(${(1 - inK) * -80}px)`,
    }}>
      <div style={{
        display: "inline-block", fontFamily: FONT, fontSize: 30, letterSpacing: 6, color: "#111",
        background: "#FFD23F", padding: "6px 18px", borderRadius: 8, border: "4px solid #111",
      }}>CHAPTER {head.chapter_no ?? ""}</div>
      <div style={{
        marginTop: 10, fontFamily: FONT, fontSize: 60, lineHeight: 1.05, color: "#FFFFFF", maxWidth: 1100,
        WebkitTextStroke: "10px #000", paintOrder: "stroke fill", textTransform: "uppercase",
      }}>{head.chapter}</div>
      <div style={{ marginTop: 12, height: 8, width: 420 * bar, background: "#FFD23F", borderRadius: 4,
        boxShadow: "0 4px 0 rgba(0,0,0,0.5)" }} />
    </div>
  );
};

export const MapStory: React.FC<MapProps> = (p) => {
  const frame = useCurrentFrame();
  const { fps, width, height } = useVideoConfig();
  const L = layoutFor(width, height);
  const W = L.w;
  const H = L.h;
  const u = L.u;
  const t = frame / fps;
  const cam = cameraAt(t, p);
  const s = cam.s;
  const fills = fillsAt(t, p, L);
  const lineIndex = p.lines.reduce((acc, l, i) => (l.start - 0.05 <= t ? i : acc), -1);
  const line = lineIndex >= 0 ? p.lines[lineIndex] : undefined;
  const focus = new Set(line?.focus ?? p.lines[0].focus);
  const font = `@font-face{font-family:'${FONT}';src:url('${staticFile("ArchivoBlack-Regular.ttf")}');}`;

  // Battle lines shake the frame for a moment.
  let shakeX = 0;
  let shakeY = 0;
  if (line && line.icons.some((i) => BATTLE.has(i.icon))) {
    const since = t - line.start - 0.15;
    const amp = since > 0 ? 14 * u * Math.exp(-since * 5) : 0;
    shakeX = amp * Math.sin(frame * 2.3);
    shakeY = amp * Math.cos(frame * 3.1);
  }

  const defs: React.ReactNode[] = [];
  const fillLayers: React.ReactNode[] = [];
  for (const [name, st] of Object.entries(fills)) {
    const shape = p.shapes[name];
    if (!shape) continue;
    const k = interpolate(t - st.since, [0, SPREAD], [0, 1], { ...clamp, easing: Easing.out(Easing.quad) });
    const id = `clip-${name.replace(/\W/g, "")}`;
    const origin = st.origin ?? shape.label;
    defs.push(
      <clipPath key={id} id={id}>
        <circle cx={origin[0]} cy={origin[1]} r={Math.max(0.01, k * shape.size * 1.6)} />
      </clipPath>,
    );
    if (st.prev !== "none" && p.colors[st.prev]) {
      fillLayers.push(<path key={`${name}-p`} d={shape.d} fill={p.colors[st.prev]} fillOpacity={st.color === "none" ? 0.8 * (1 - k) : 0.8} />);
    }
    if (st.color !== "none" && p.colors[st.color]) {
      fillLayers.push(<path key={`${name}-c`} d={shape.d} fill={p.colors[st.color]} fillOpacity={0.82} clipPath={`url(#${id})`} />);
      // The leading edge of the spreading colour glows for a moment.
      if (k > 0 && k < 1) {
        fillLayers.push(
          <g key={`${name}-edge`} clipPath={`url(#clipshape-${name.replace(/\W/g, "")})`}>
            <circle cx={origin[0]} cy={origin[1]} r={k * shape.size * 1.6} fill="none"
              stroke="#FFFFFF" strokeOpacity={0.7 * (1 - k)} strokeWidth={14 / s} />
          </g>,
        );
        defs.push(<clipPath key={`cs-${name}`} id={`clipshape-${name.replace(/\W/g, "")}`}><path d={shape.d} /></clipPath>);
      }
    }
  }

  // Borders draw themselves on the first time a place matters.
  const firstSeen: Record<string, number> = {};
  for (const l of p.lines) {
    for (const n of [...l.focus, ...Object.keys(l.fill)]) if (firstSeen[n] === undefined) firstSeen[n] = l.start;
  }
  const outlined = [...new Set([...Object.keys(fills).filter((n) => fills[n].color !== "none"), ...focus])]
    .filter((n) => p.shapes[n]);

  // Arrows of the current line: drawn on, with a marker riding the tip.
  const arrows: React.ReactNode[] = [];
  if (line) {
    (line.arrows || []).forEach((a, i) => {
      const ends = arrowEnds(a, p, p.cams[lineIndex], L);
      if (!ends) return;
      const [x0, y0, x1, y1] = ends;
      const mx = (x0 + x1) / 2;
      const my = (y0 + y1) / 2;
      const len = Math.hypot(x1 - x0, y1 - y0);
      // Bend the arrow to one side, so two opposite arrows do not overlap.
      const cx = mx + ((y0 - y1) / len) * len * 0.22;
      const cy = my + ((x1 - x0) / len) * len * 0.22;
      const k = interpolate(t - line.start - 0.1 - i * 0.3, [0, 1.0], [0, 1], { ...clamp, easing: Easing.inOut(Easing.quad) });
      if (k <= 0) return;
      const d = `M${x0} ${y0} Q${cx} ${cy} ${x1} ${y1}`;
      // The tip: point on the curve at k, and its direction.
      const bx = (1 - k) * (1 - k) * x0 + 2 * (1 - k) * k * cx + k * k * x1;
      const by = (1 - k) * (1 - k) * y0 + 2 * (1 - k) * k * cy + k * k * y1;
      const tx = 2 * (1 - k) * (cx - x0) + 2 * k * (x1 - cx);
      const ty = 2 * (1 - k) * (cy - y0) + 2 * k * (y1 - cy);
      const angle = (Math.atan2(ty, tx) * 180) / Math.PI;
      const width = (28 * u) / s;
      const head = (62 * u) / s;
      arrows.push(
        <g key={`a-${i}`}>
          <path d={d} fill="none" stroke="#000" strokeOpacity={0.35} strokeWidth={width + 10 / s}
            strokeLinecap="round" pathLength={1} strokeDasharray={1} strokeDashoffset={1 - k}
            transform={`translate(${4 / s} ${6 / s})`} />
          <path d={d} fill="none" stroke="#FFD23F" strokeWidth={width} strokeLinecap="round"
            pathLength={1} strokeDasharray={1} strokeDashoffset={1 - k} />
          <polygon points={`${head},0 ${-head * 0.55},${head * 0.7} ${-head * 0.55},${-head * 0.7}`}
            fill="#FFD23F" stroke="#111" strokeWidth={5 / s} transform={`translate(${bx} ${by}) rotate(${angle})`} />
        </g>,
      );
    });
  }

  // Labels and icons of the current line.
  const marks: React.ReactNode[] = [];
  if (line) {
    const since = t - line.start;
    for (const name of line.labels) {
      const shape = p.shapes[name];
      if (!shape) continue;
      const o = interpolate(since, [0, 0.25], [0, 1], clamp);
      const rise = interpolate(since, [0, 0.35], [20, 0], { ...clamp, easing: Easing.out(Easing.cubic) });
      marks.push(
        <text key={`l-${name}`} x={shape.label[0]} y={shape.label[1] - ((70 - rise) * u) / s} textAnchor="middle"
          fontFamily={FONT} fontSize={(54 * u) / s} fill="#FFFFFF" stroke="#111" strokeWidth={(9 * u) / s}
          paintOrder="stroke" opacity={o}>{name}</text>,
      );
    }
    const byPlace: Record<string, Icon[]> = {};
    line.icons.forEach((icon) => { (byPlace[icon.at] = byPlace[icon.at] || []).push(icon); });
    let order = 0;
    for (const [place, icons] of Object.entries(byPlace)) {
      const shape = p.shapes[place];
      if (!shape) continue;
      icons.forEach((icon, i) => {
        const startAt = line.start + 0.12 + order * 0.25;
        const pop = spring({ frame: frame - Math.round(startAt * fps), fps, config: { damping: 11, stiffness: 170 } });
        const life = Math.max(0, t - startAt);
        order += 1;
        const size = (170 * u) / s;
        let x = shape.label[0] + (i - (icons.length - 1) / 2) * size * 1.15;
        let y = shape.label[1] + (40 * u) / s + (Math.sin(life * 3 + i) * 6 * u) / s; // gentle float
        let rot = 0;
        if (icon.icon === "ship" || icon.icon === "anchor") x -= (life * 70) / s; // sails out to sea
        if (icon.icon === "swords") rot = Math.sin(life * 9) * 14 * Math.exp(-life * 1.2);
        if (icon.icon === "horse" || icon.icon === "people") x += (life * 45) / s;
        if (icon.icon === "crown") y -= (Math.abs(Math.sin(life * 4)) * 10) / s;
        // Fade out with the line, so the next line's icons own the stage.
        const out = interpolate(t, [line.end + 0.05, line.end + 0.3], [1, 0], clamp);
        marks.push(
          <g key={`i-${place}-${i}`} transform={`translate(${x} ${y}) rotate(${rot}) scale(${pop})`} opacity={out}>
            <circle r={size * 0.62} fill="#FFFFFF" fillOpacity={0.92} stroke="#111" strokeOpacity={0.35} strokeWidth={4 / s} />
            <image href={staticFile(icon.file)} x={-size * 0.42} y={-size * 0.42} width={size * 0.84} height={size * 0.84} />
          </g>,
        );
      });
    }
  }

  const titleOpacity = interpolate(t, [0.2, 0.6, 2.6, 3.1], [0, 1, 1, 0], clamp);
  const outro = p.lines[p.lines.length - 1].end;

  return (
    <AbsoluteFill style={{ backgroundColor: "#0B2545", overflow: "hidden" }}>
      <style>{font}</style>
      <div style={{
        position: "absolute", left: 0, top: 0, width: p.basemap.w, height: p.basemap.h,
        transformOrigin: "0 0", willChange: "transform",
        transform: `translate(${W / 2 - cam.x * s + shakeX}px, ${H / 2 - cam.y * s + shakeY}px) scale(${s})`,
      }}>
        <Img src={staticFile("basemap.jpg")} style={{ width: p.basemap.w, height: p.basemap.h, display: "block" }} />
        <svg width={p.basemap.w} height={p.basemap.h} style={{ position: "absolute", left: 0, top: 0 }}>
          <defs>{defs}</defs>
          {/* Fake shadow under the filled countries (no SVG filters: too slow). */}
          {Object.keys(fills).filter((n) => fills[n].color !== "none" && p.shapes[n]).map((n) => (
            <path key={`s-${n}`} d={p.shapes[n].d} fill="#000" fillOpacity={0.22} transform={`translate(${5 / s} ${7 / s})`} />
          ))}
          {fillLayers}
          {outlined.map((n) => {
            const k = interpolate(t - (firstSeen[n] ?? 0), [0, 1.1], [0, 1], { ...clamp, easing: Easing.inOut(Easing.quad) });
            const glow = focus.has(n) ? 0.25 + 0.2 * Math.sin(t * 4) : 0;
            return (
              <g key={`o-${n}`}>
                {glow > 0 && <path d={p.shapes[n].d} fill="none" stroke="#FFFFFF" strokeOpacity={glow}
                  strokeWidth={12 / s} strokeLinejoin="round" pathLength={1} strokeDasharray={1} strokeDashoffset={1 - k} />}
                <path d={p.shapes[n].d} fill="none" stroke="#FFFFFF" strokeOpacity={0.95}
                  strokeWidth={3.5 / s} strokeLinejoin="round" pathLength={1} strokeDasharray={1} strokeDashoffset={1 - k} />
              </g>
            );
          })}
          {arrows}
          {marks}
        </svg>
      </div>
      {/* Soft vignette keeps the eye in the middle and the captions readable. */}
      <AbsoluteFill style={{ background: "radial-gradient(ellipse at 50% 42%, rgba(0,0,0,0) 45%, rgba(0,0,0,0.55) 100%)" }} />
      <div style={{
        position: "absolute", ...L.title, textAlign: "center", fontFamily: FONT,
        fontSize: L.titleSize, lineHeight: 1.05, color: "#FFFFFF", WebkitTextStroke: "12px #000",
        paintOrder: "stroke fill", opacity: p.clean ? 0 : titleOpacity,
        transform: `translateY(${interpolate(titleOpacity, [0, 1], [-30, 0])}px)`,
      }}>{p.title}</div>
      {!p.clean && t > 3.1 && <YearStamp line={line} t={t} fps={fps} frame={frame} L={L} />}
      {!p.clean && <ChapterCard lines={p.lines} t={t} />}
      {!p.clean && <Caption line={line} t={t} L={L} />}
      <div style={{
        position: "absolute", ...L.credit, fontFamily: "sans-serif",
        color: "rgba(255,255,255,0.55)",
      }}>Imagery: NASA Blue Marble</div>
      {!p.clean && t > outro + 0.3 && (
        <div style={{
          position: "absolute", ...L.outro, textAlign: "center", fontFamily: FONT,
          fontSize: L.outroSize, color: "#FFD23F", WebkitTextStroke: "11px #000", paintOrder: "stroke fill",
          opacity: interpolate(t, [outro + 0.3, outro + 0.6], [0, 1], { extrapolateRight: "clamp" }),
        }}>{L.outroText}</div>
      )}
    </AbsoluteFill>
  );
};

const empty: MapProps = {
  title: "", seconds: 5, lines: [], colors: {}, basemap: { w: 1080, h: 1920 }, shapes: {},
  overview: { x: 540, y: 960, s: 1 }, cams: [],
};

const duration = ({ props }: { props: MapProps }) => ({ durationInFrames: Math.max(30, Math.round(props.seconds * 30)) });

// MapStory: the vertical Short. MapStoryWide: the same story as a 16:9 long video.
export const MapRoot: React.FC = () => (
  <>
    <Composition id="MapStory" component={MapStory} defaultProps={empty} width={TALL.w} height={TALL.h} fps={30}
      durationInFrames={150} calculateMetadata={duration} />
    <Composition id="MapStoryWide" component={MapStory} defaultProps={{ ...empty, wide: true }}
      width={WIDE.w} height={WIDE.h} fps={30} durationInFrames={150} calculateMetadata={duration} />
  </>
);
