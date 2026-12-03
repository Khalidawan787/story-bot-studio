import React, { useMemo } from "react";
import { ThreeCanvas } from "@remotion/three";
import { useLoader, useThree } from "@react-three/fiber";
import {
  AbsoluteFill, Easing, interpolate, spring, staticFile, useCurrentFrame, useVideoConfig,
} from "remotion";
import * as THREE from "three";
import { mergeVertices } from "three/examples/jsm/utils/BufferGeometryUtils.js";

// A 3D space shot for one scene (src/animation.py writes the props). Every
// motion is driven by the frame number, so each frame renders the same on any
// machine. Textures: public/anim/ (see CREDITS.md there).

export type SpaceKind = "planet" | "starfield" | "galaxy" | "orbit" | "asteroid" | "spaceship" | "blackhole";
export type Body = "earth" | "mars" | "moon" | "jupiter" | "saturn" | "sun";
export type SpaceProps = {
  kind: SpaceKind; body: Body; seconds: number; caption: string; seed: number;
  font: string; color: string; accent: string;
  width?: number; height?: number;
};

const BODIES: Body[] = ["earth", "mars", "moon", "jupiter", "saturn", "sun"];
const FOV = 40;
const SUN_DIR = new THREE.Vector3(-4, 2, 3);

// ------------------------------------------------------------ helpers

const rng = (seed: number) => {
  let a = (seed >>> 0) || 1;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
};

/** 0..1 through the clip, eased: a camera move that settles at the end. */
const useProgress = () => {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();
  return interpolate(frame, [0, durationInFrames - 1], [0, 1], {
    extrapolateLeft: "clamp", extrapolateRight: "clamp", easing: Easing.inOut(Easing.sin),
  });
};

/** Distance at which a sphere of `radius` fills `share` of the frame's width. */
const fitDistance = (radius: number, share: number, aspect: number) =>
  radius / (share * Math.tan(THREE.MathUtils.degToRad(FOV / 2)) * aspect);

const Camera: React.FC<{ from: [number, number, number]; to: [number, number, number]; look?: [number, number, number]; roll?: number }> = ({ from, to, look = [0, 0, 0], roll = 0 }) => {
  const camera = useThree((s) => s.camera);
  const t = useProgress();
  camera.position.set(
    from[0] + (to[0] - from[0]) * t, from[1] + (to[1] - from[1]) * t, from[2] + (to[2] - from[2]) * t,
  );
  camera.up.set(Math.sin(roll * t), Math.cos(roll * t), 0);
  camera.lookAt(...look);
  camera.updateMatrixWorld();
  return null;
};

const useTex = (file: string) => {
  const tex = useLoader(THREE.TextureLoader, staticFile(`anim/${file}`));
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.anisotropy = 8;
  return tex;
};

// ------------------------------------------------------------ backdrop

/** A soft round dot: points are drawn as squares without it. */
const dotTexture = (() => {
  let tex: THREE.DataTexture | null = null;
  return () => {
    if (tex) return tex;
    const n = 64;
    const data = new Uint8Array(n * n * 4);
    for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) {
      const d = Math.hypot(x - n / 2 + 0.5, y - n / 2 + 0.5) / (n / 2);
      const a = Math.max(0, 1 - d);
      data.set([255, 255, 255, Math.round(255 * Math.pow(a, 1.8))], (y * n + x) * 4);
    }
    tex = new THREE.DataTexture(data, n, n);
    tex.needsUpdate = true;
    return tex;
  };
})();

/** Fixed stars in three sizes, far away, seeded so every render matches. */
const Stars: React.FC<{ seed: number; count?: number; radius?: number }> = ({ seed, count = 2600, radius = 60 }) => {
  const layers = useMemo(() => {
    const rand = rng(seed * 7 + 3);
    return [1.6, 2.6, 4].map((size, li) => {
      const n = Math.round(count / (1 + li * 2.5));
      const pos = new Float32Array(n * 3);
      const col = new Float32Array(n * 3);
      for (let i = 0; i < n; i++) {
        const u = rand() * 2 - 1;
        const th = rand() * Math.PI * 2;
        const r = Math.sqrt(1 - u * u);
        pos.set([radius * r * Math.cos(th), radius * u, radius * r * Math.sin(th)], i * 3);
        const warm = rand();
        const b = 0.55 + rand() * 0.45;
        col.set(warm > 0.8 ? [b, b * 0.85, b * 0.7] : warm < 0.2 ? [b * 0.8, b * 0.9, b] : [b, b, b], i * 3);
      }
      const g = new THREE.BufferGeometry();
      g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
      g.setAttribute("color", new THREE.BufferAttribute(col, 3));
      return { g, size };
    });
  }, [seed, count, radius]);
  return (
    <group>
      {layers.map(({ g, size }, i) => (
        <points key={i} geometry={g}>
          <pointsMaterial size={size * 1.8} sizeAttenuation={false} vertexColors transparent depthWrite={false}
            map={dotTexture()} alphaTest={0.01} />
        </points>
      ))}
    </group>
  );
};

const MilkyWay: React.FC<{ strength?: number; rotation?: [number, number, number] }> = ({ strength = 0.35, rotation = [0.4, 0, 0.6] }) => {
  const tex = useTex("milky_way.jpg");
  return (
    <mesh rotation={rotation}>
      <sphereGeometry args={[80, 48, 32]} />
      <meshBasicMaterial map={tex} side={THREE.BackSide} color={new THREE.Color(strength, strength, strength)} depthWrite={false} toneMapped={false} />
    </mesh>
  );
};

const Lights: React.FC<{ ambient?: number }> = ({ ambient = 0.06 }) => (
  <>
    <ambientLight intensity={ambient} />
    <directionalLight position={SUN_DIR.toArray()} intensity={3.2} />
  </>
);

// ------------------------------------------------------------ bodies

/** A soft rim of light around a planet (Fresnel glow on a slightly larger shell). */
const Atmosphere: React.FC<{ radius: number; color: string; power?: number; strength?: number }> = ({ radius, color, power = 2.4, strength = 1.1 }) => {
  const material = useMemo(() => new THREE.ShaderMaterial({
    uniforms: { glow: { value: new THREE.Color(color) }, power: { value: power }, strength: { value: strength },
      sun: { value: SUN_DIR.clone().normalize() } },
    vertexShader: `varying vec3 vN; varying vec3 vW; varying vec3 vV;
      void main(){ vN = normalize(normalMatrix * normal); vW = normalize(mat3(modelMatrix) * normal);
      vec4 mv = modelViewMatrix * vec4(position,1.0); vV = normalize(-mv.xyz); gl_Position = projectionMatrix * mv; }`,
    fragmentShader: `uniform vec3 glow; uniform float power; uniform float strength; uniform vec3 sun;
      varying vec3 vN; varying vec3 vW; varying vec3 vV;
      void main(){ float rim = pow(1.0 - abs(dot(vN, vV)), power);
      float lit = smoothstep(-0.25, 0.7, dot(vW, sun));
      gl_FragColor = vec4(glow * rim * strength * lit, rim * lit); }`,
    transparent: true, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.FrontSide,
  }), [color, power, strength]);
  return (
    <mesh material={material} scale={radius * 1.018}>
      <sphereGeometry args={[1, 96, 64]} />
    </mesh>
  );
};

const SaturnRing: React.FC = () => {
  const tex = useTex("saturn_ring.png");
  const geometry = useMemo(() => {
    const inner = 1.24, outer = 2.27;
    const g = new THREE.RingGeometry(inner, outer, 160, 1);
    const pos = g.attributes.position as THREE.BufferAttribute;
    const uv = g.attributes.uv as THREE.BufferAttribute;
    const v = new THREE.Vector3();
    for (let i = 0; i < pos.count; i++) {
      v.fromBufferAttribute(pos, i);
      uv.setXY(i, (v.length() - inner) / (outer - inner), 0.5);
    }
    return g;
  }, []);
  return (
    <mesh geometry={geometry} rotation={[-Math.PI / 2, 0, 0]}>
      <meshStandardMaterial map={tex} transparent side={THREE.DoubleSide} roughness={1} metalness={0} depthWrite={false} />
    </mesh>
  );
};

/** A glow quad that always faces the camera (the Sun's corona, a galaxy core). */
const Glow: React.FC<{ size: number; color: string; strength?: number; position?: [number, number, number] }> = ({ size, color, strength = 1, position = [0, 0, 0] }) => {
  const camera = useThree((s) => s.camera);
  const material = useMemo(() => new THREE.ShaderMaterial({
    uniforms: { c: { value: new THREE.Color(color) }, k: { value: strength } },
    vertexShader: "varying vec2 vUv; void main(){ vUv = uv; gl_Position = projectionMatrix * modelViewMatrix * vec4(position,1.0); }",
    fragmentShader: `uniform vec3 c; uniform float k; varying vec2 vUv;
      void main(){ float d = length(vUv - 0.5) * 2.0; float a = pow(max(0.0, 1.0 - d), 2.6) * k;
      gl_FragColor = vec4(c * a, a); }`,
    transparent: true, blending: THREE.AdditiveBlending, depthWrite: false,
  }), [color, strength]);
  return (
    <mesh material={material} position={position} quaternion={camera.quaternion.clone()} scale={size}>
      <planeGeometry args={[1, 1]} />
    </mesh>
  );
};

const Sun: React.FC<{ spin: number }> = ({ spin }) => {
  const tex = useTex("sun.jpg");
  return (
    <group>
      <Glow size={7.5} color="#ff7a1a" strength={1.6} />
      <Glow size={3.6} color="#ffd27a" strength={1.8} />
      <mesh rotation={[0.1, spin, 0]}>
        <sphereGeometry args={[1, 96, 64]} />
        <meshBasicMaterial map={tex} color={new THREE.Color(1.35, 1.15, 0.9)} />
      </mesh>
    </group>
  );
};

const Planet: React.FC<{ body: Body; spin: number; radius?: number; position?: [number, number, number] }> = ({ body, spin, radius = 1, position = [0, 0, 0] }) => {
  const map = useTex(`${body}.jpg`);
  const clouds = useTex("earth_clouds.jpg");
  if (body === "sun") {
    return <group position={position} scale={radius}><Sun spin={spin} /></group>;
  }
  const tilt = body === "saturn" ? 0.42 : body === "earth" ? 0.41 : body === "mars" ? 0.44 : 0.05;
  const glow = body === "earth" ? "#5aa9ff" : body === "mars" ? "#ff9a6a" : body === "jupiter" ? "#ffd8a8"
    : body === "saturn" ? "#ffe6b0" : "#cfd6e0";
  return (
    <group position={position} scale={radius} rotation={[0, 0, tilt]}>
      <mesh rotation={[0, spin, 0]}>
        <sphereGeometry args={[1, 128, 96]} />
        <meshStandardMaterial map={map} roughness={1} metalness={0} />
      </mesh>
      {body === "earth" ? (
        <mesh rotation={[0, spin * 1.25, 0]} scale={1.012}>
          <sphereGeometry args={[1, 128, 96]} />
          <meshStandardMaterial alphaMap={clouds} color="#ffffff" transparent depthWrite={false} roughness={1} />
        </mesh>
      ) : null}
      {body !== "moon" ? <Atmosphere radius={1} color={glow} strength={body === "earth" ? 1.4 : 0.8} /> : null}
      {body === "saturn" ? <SaturnRing /> : null}
    </group>
  );
};

// ------------------------------------------------------------ scenes

const PlanetShot: React.FC<SpaceProps & { aspect: number }> = ({ body, aspect, seed }) => {
  const frame = useCurrentFrame();
  const saturn = body === "saturn";
  const sun = body === "sun";
  // Saturn's rings need room; the Sun's corona too.
  const share = saturn ? 0.46 : sun ? 0.62 : 0.8;
  const d = fitDistance(1, share, aspect);
  return (
    <>
      <Camera from={[d * 0.12, d * (saturn ? 0.28 : 0.1), d * 1.12]} to={[-d * 0.05, d * (saturn ? 0.2 : 0.02), d * 0.95]} look={[0, -0.28, 0]} />
      <Lights ambient={0.05} />
      <MilkyWay strength={0.28} />
      <Stars seed={seed} />
      <Planet body={body} spin={-0.6 + frame * 0.0035} />
    </>
  );
};

const OrbitShot: React.FC<SpaceProps & { aspect: number }> = ({ body, aspect, seed }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const main: Body = body === "moon" || body === "sun" ? "earth" : body;
  const angle = 0.6 + (frame / fps) * 0.55;
  const r = 2.15;
  const moon: [number, number, number] = [Math.cos(angle) * r, 0, Math.sin(angle) * r];
  const d = fitDistance(r + 0.4, 0.92, aspect);
  return (
    <>
      <Camera from={[0, d * 0.32, d * 1.08]} to={[d * 0.12, d * 0.22, d * 0.98]} look={[0, -0.4, 0]} />
      <Lights ambient={0.06} />
      <MilkyWay strength={0.25} />
      <Stars seed={seed} />
      <Planet body={main} spin={frame * 0.004} />
      <mesh rotation={[Math.PI / 2, 0, 0]}>
        <torusGeometry args={[r, 0.006, 6, 256]} />
        <meshBasicMaterial color="#ffffff" transparent opacity={0.35} />
      </mesh>
      <Planet body="moon" spin={angle} radius={0.27} position={moon} />
    </>
  );
};

const rockGeometry = (seed: number, detail: number) => {
  const rand = rng(seed);
  // Big lumps, then smaller bumps, then a few crater dents.
  const waves = Array.from({ length: 14 }, (_, i) => ({
    d: new THREE.Vector3(rand() - 0.5, rand() - 0.5, rand() - 0.5).normalize(),
    f: i < 5 ? 1.5 + rand() * 2.5 : 5 + rand() * 7, p: rand() * 6, a: i < 5 ? 0.05 + rand() * 0.06 : 0.01 + rand() * 0.012,
  }));
  const craters = Array.from({ length: 9 }, () => ({
    c: new THREE.Vector3(rand() - 0.5, rand() - 0.5, rand() - 0.5).normalize(), r: 0.12 + rand() * 0.22, depth: 0.04 + rand() * 0.05,
  }));
  // Indexed, so neighbouring faces share their corners: the surface stays closed and smooth.
  const base = new THREE.IcosahedronGeometry(1, detail);
  base.deleteAttribute("normal");
  base.deleteAttribute("uv");
  const g = mergeVertices(base);
  const pos = g.attributes.position as THREE.BufferAttribute;
  const v = new THREE.Vector3();
  const stretch = new THREE.Vector3(1 + rand() * 0.5, 0.75 + rand() * 0.2, 0.85 + rand() * 0.25);
  for (let i = 0; i < pos.count; i++) {
    v.fromBufferAttribute(pos, i).normalize();
    let k = 1;
    for (const w of waves) k += Math.sin(v.dot(w.d) * w.f + w.p) * w.a;
    for (const c of craters) {
      const x = v.distanceTo(c.c) / c.r;
      if (x < 1.3) k += x < 1 ? -c.depth * (1 - x * x) : c.depth * 0.6 * (1.3 - x) / 0.3 * (x - 1) / 0.3;
    }
    v.multiplyScalar(k).multiply(stretch);
    pos.setXYZ(i, v.x, v.y, v.z);
  }
  // Mottled grey-brown: light dust and dark patches, from the same seeded waves.
  const col = new Float32Array(pos.count * 3);
  for (let i = 0; i < pos.count; i++) {
    v.fromBufferAttribute(pos, i).normalize();
    let b = 0.72;
    for (const w of waves.slice(5)) b += Math.sin(v.dot(w.d) * w.f * 1.7 + w.p) * 0.08;
    for (const c of craters) if (v.distanceTo(c.c) < c.r) b -= 0.18;
    col.set([b * 1.0, b * 0.93, b * 0.85], i * 3);
  }
  g.setAttribute("color", new THREE.BufferAttribute(col, 3));
  g.computeVertexNormals();
  return g;
};

const AsteroidShot: React.FC<SpaceProps & { aspect: number }> = ({ aspect, seed }) => {
  const frame = useCurrentFrame();
  const big = useMemo(() => rockGeometry(seed + 11, 5), [seed]);
  const small = useMemo(() => {
    const rand = rng(seed + 99);
    return Array.from({ length: 26 }, (_, i) => ({
      g: rockGeometry(seed + i * 13, 2), s: 0.05 + rand() * 0.16,
      p: [(rand() - 0.5) * 9, (rand() - 0.5) * 14, -2 - rand() * 12] as [number, number, number],
      r: [rand() * 6, rand() * 6, rand() * 6] as [number, number, number], v: 0.002 + rand() * 0.01,
    }));
  }, [seed]);
  const d = fitDistance(1.3, 0.85, aspect);
  return (
    <>
      <Camera from={[d * 0.15, 0.4, d * 1.15]} to={[-d * 0.1, -0.2, d * 0.92]} />
      <ambientLight intensity={0.18} />
      <directionalLight position={SUN_DIR.toArray()} intensity={3.4} />
      {/* A dim fill from the viewer's side, so the shadowed side keeps its shape. */}
      <directionalLight position={[2, -1, 6]} intensity={0.45} color="#9fb4ff" />
      <MilkyWay strength={0.22} />
      <Stars seed={seed} />
      <Planet body="jupiter" spin={0.3} radius={2.4} position={[-7, 10, -34]} />
      <mesh geometry={big} rotation={[frame * 0.004, frame * 0.007, 0.3]}>
        <meshStandardMaterial vertexColors color="#b3a595" roughness={1} metalness={0} flatShading />
      </mesh>
      {small.map((rock, i) => (
        <mesh key={i} geometry={rock.g} position={[rock.p[0] + frame * rock.v, rock.p[1], rock.p[2]]} scale={rock.s}
          rotation={[rock.r[0] + frame * rock.v * 3, rock.r[1], rock.r[2] + frame * rock.v * 2]}>
          <meshStandardMaterial vertexColors color="#a89884" roughness={1} flatShading />
        </mesh>
      ))}
    </>
  );
};

const Ship: React.FC<{ frame: number }> = ({ frame }) => {
  const flicker = 1 + 0.12 * Math.sin(frame * 1.7) + 0.06 * Math.sin(frame * 3.1);
  const flame = useMemo(() => new THREE.ShaderMaterial({
    uniforms: {},
    vertexShader: "varying vec2 vUv; void main(){ vUv = uv; gl_Position = projectionMatrix * modelViewMatrix * vec4(position,1.0); }",
    fragmentShader: `varying vec2 vUv; void main(){ float y = 1.0 - vUv.y; float a = pow(y, 1.6);
      vec3 c = mix(vec3(1.0,0.35,0.05), vec3(1.0,0.95,0.7), pow(y, 3.0));
      gl_FragColor = vec4(c * a, a); }`,
    transparent: true, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide,
  }), []);
  // A swept fin: a flat outline, extruded thin and bevelled.
  const fin = useMemo(() => {
    const shape = new THREE.Shape();
    shape.moveTo(0, 0); shape.lineTo(0.42, -0.12); shape.lineTo(0.42, 0.18); shape.lineTo(0, 0.85); shape.lineTo(0, 0);
    return new THREE.ExtrudeGeometry(shape, { depth: 0.06, bevelEnabled: true, bevelSize: 0.015, bevelThickness: 0.015, bevelSegments: 2 });
  }, []);
  const hull = <meshStandardMaterial color="#e9edf2" roughness={0.45} metalness={0.35} />;
  const accent = <meshStandardMaterial color="#FF6A00" roughness={0.5} metalness={0.2} />;
  return (
    <group>
      <mesh>{hull}<cylinderGeometry args={[0.34, 0.4, 2.0, 48]} /></mesh>
      <mesh position={[0, 1.38, 0]}>{hull}<coneGeometry args={[0.34, 0.76, 48]} /></mesh>
      <mesh position={[0, 1.0, 0]}>{accent}<cylinderGeometry args={[0.345, 0.345, 0.12, 48]} /></mesh>
      <mesh position={[0, 0.55, 0.3]} scale={[1, 1.3, 0.55]}>
        <sphereGeometry args={[0.15, 32, 16]} />
        <meshStandardMaterial color="#2a5d8a" roughness={0.1} metalness={0.6} />
      </mesh>
      {[0, 1, 2].map((i) => (
        <group key={i} rotation={[0, (i * Math.PI * 2) / 3 + 0.5, 0]}>
          <mesh geometry={fin} position={[0.3, -1.12, -0.03]}>{accent}</mesh>
        </group>
      ))}
      <mesh position={[0, -1.12, 0]}>
        <cylinderGeometry args={[0.24, 0.32, 0.26, 32]} />
        <meshStandardMaterial color="#3a3f47" roughness={0.6} metalness={0.7} />
      </mesh>
      <mesh position={[0, -1.25 - 0.55 * flicker, 0]} rotation={[Math.PI, 0, 0]} scale={[1, flicker, 1]} material={flame}>
        <coneGeometry args={[0.22, 1.1, 32, 1, true]} />
      </mesh>
      <pointLight position={[0, -1.6, 0]} color="#ff8a3a" intensity={2.5 * flicker} distance={4} />
    </group>
  );
};

const ShipShot: React.FC<SpaceProps & { aspect: number }> = ({ aspect, seed }) => {
  const frame = useCurrentFrame();
  const t = useProgress();
  const d = fitDistance(1.6, 0.8, aspect);
  return (
    <>
      <Camera from={[d * 0.35, -0.6, d * 1.05]} to={[d * 0.1, 0.6, d * 0.9]} look={[0, 0.3 + t * 0.6, 0]} />
      <Lights ambient={0.12} />
      <MilkyWay strength={0.3} />
      <Stars seed={seed} />
      <Planet body="mars" spin={0.8 + frame * 0.002} radius={6} position={[-5, -11, -16]} />
      <group position={[0, t * 0.9, 0]} rotation={[0.15, frame * 0.01, -0.35]}>
        <Ship frame={frame} />
      </group>
    </>
  );
};

/** A spiral galaxy of seeded particles. */
const GalaxyShot: React.FC<SpaceProps & { aspect: number }> = ({ seed, aspect }) => {
  const frame = useCurrentFrame();
  const geometry = useMemo(() => {
    const rand = rng(seed + 5);
    const n = 42000, arms = 3, R = 5;
    const pos = new Float32Array(n * 3);
    const col = new Float32Array(n * 3);
    const inner = new THREE.Color("#ffe0b0");
    const outer = new THREE.Color("#5b7cff");
    const pink = new THREE.Color("#ff6fb0");
    for (let i = 0; i < n; i++) {
      const r = Math.pow(rand(), 1.7) * R;
      const branch = ((i % arms) / arms) * Math.PI * 2;
      const spin = r * 1.15;
      const spread = 0.35 + r * 0.08;
      const off = () => Math.pow(rand(), 2.6) * (rand() < 0.5 ? -1 : 1) * spread;
      pos.set([Math.cos(branch + spin) * r + off(), off() * 0.35, Math.sin(branch + spin) * r + off()], i * 3);
      const c = inner.clone().lerp(outer, Math.min(1, r / R * 1.3));
      if (rand() < 0.06) c.lerp(pink, 0.7);
      const b = 0.55 + rand() * 0.45;
      col.set([c.r * b, c.g * b, c.b * b], i * 3);
    }
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    g.setAttribute("color", new THREE.BufferAttribute(col, 3));
    return g;
  }, [seed]);
  const d = fitDistance(5, 1.05, aspect);
  return (
    <>
      <Camera from={[0, d * 0.75, d * 0.8]} to={[d * 0.2, d * 0.45, d * 0.62]} roll={0.15} />
      <Stars seed={seed} count={3400} />
      <group rotation={[0.25, -frame * 0.0045, 0.1]}>
        <points geometry={geometry}>
          <pointsMaterial size={3.2} sizeAttenuation={false} vertexColors transparent opacity={0.95} map={dotTexture()}
            blending={THREE.AdditiveBlending} depthWrite={false} />
        </points>
        <Glow size={4.2} color="#ffd7a0" strength={0.9} />
        <Glow size={1.6} color="#fff3dc" strength={1} />
      </group>
    </>
  );
};

const StarfieldShot: React.FC<SpaceProps & { aspect: number }> = ({ seed }) => {
  // Drifting through deep space: near stars slide past far ones.
  return (
    <>
      <Camera from={[0, 0, 8]} to={[0.6, 0.3, -6]} look={[0.3, 0.15, -40]} roll={0.12} />
      {/* No Milky Way map here: it is too coarse this close up. Soft nebulae instead. */}
      <Glow size={60} color="#5a34d6" strength={1.0} position={[-10, 8, -44]} />
      <Glow size={52} color="#d63f8a" strength={0.75} position={[12, -10, -48]} />
      <Glow size={40} color="#2f8fd6" strength={0.8} position={[6, 14, -40]} />
      <Stars seed={seed} count={5200} />
      <Stars seed={seed + 1} count={1400} radius={14} />
      <Stars seed={seed + 2} count={600} radius={7} />
    </>
  );
};

/** A black hole: a dark shadow, a glowing accretion disk swirling with the
 * frame, and the disk's far side bent by gravity into a ring around the shadow. */
const diskMaterial = (inner: number, outer: number, strength: number) => new THREE.ShaderMaterial({
  uniforms: { time: { value: 0 }, inner: { value: inner }, outer: { value: outer }, k: { value: strength } },
  vertexShader: "varying vec2 vP; void main(){ vP = position.xy; gl_Position = projectionMatrix * modelViewMatrix * vec4(position,1.0); }",
  fragmentShader: `uniform float time; uniform float inner; uniform float outer; uniform float k; varying vec2 vP;
    float h(vec2 p){ return fract(sin(dot(p, vec2(12.9898,78.233))) * 43758.5453); }
    float n(vec2 p){ vec2 i = floor(p), f = fract(p); f = f*f*(3.0-2.0*f);
      return mix(mix(h(i), h(i+vec2(1,0)), f.x), mix(h(i+vec2(0,1)), h(i+vec2(1,1)), f.x), f.y); }
    void main(){ float r = length(vP); float a = atan(vP.y, vP.x);
      float t = (r - inner) / (outer - inner); if (t < 0.0 || t > 1.0) discard;
      // Noise sampled on a circle, so there is no seam where the angle wraps.
      float swirl = a + time * (0.9 / (r*r)) + r * 0.7;
      vec2 q = vec2(cos(swirl), sin(swirl));
      float streaks = 0.5 + 0.5 * n(q * 6.0 + vec2(r * 9.0)) * (0.6 + 0.4 * n(q * 15.0 + vec2(r * 3.0, 0.0)));
      float fall = pow(1.0 - t, 2.0) * smoothstep(0.0, 0.08, t);
      vec3 col = mix(vec3(1.0, 0.42, 0.08), vec3(1.0, 0.93, 0.78), pow(1.0 - t, 3.0));
      float a2 = fall * streaks * k;
      gl_FragColor = vec4(col * a2, a2); }`,
  transparent: true, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide,
});

const BlackHoleShot: React.FC<SpaceProps & { aspect: number }> = ({ seed, aspect }) => {
  const frame = useCurrentFrame();
  const camera = useThree((s) => s.camera);
  const disk = useMemo(() => diskMaterial(1.3, 4.2, 1.7), []);
  const halo = useMemo(() => diskMaterial(1.02, 1.9, 1.2), []);
  disk.uniforms.time.value = frame / 30;
  halo.uniforms.time.value = frame / 30;
  const d = fitDistance(4.2, 0.98, aspect);
  return (
    <>
      <Camera from={[0, d * 0.2, d * 1.1]} to={[d * 0.06, d * 0.12, d * 0.9]} look={[0, -0.35, 0]} />
      <MilkyWay strength={0.35} />
      <Stars seed={seed} />
      <Glow size={6.5} color="#ff8a35" strength={0.35} />
      {/* The far side of the disk, lensed into a ring that faces the viewer. */}
      <mesh quaternion={camera.quaternion.clone()} material={halo} renderOrder={1}>
        <ringGeometry args={[1.02, 1.9, 256, 4]} />
      </mesh>
      <mesh renderOrder={2}>
        <sphereGeometry args={[1, 64, 48]} />
        <meshBasicMaterial color="#000000" />
      </mesh>
      <mesh rotation={[-Math.PI / 2 + 0.16, 0, 0.12]} material={disk} renderOrder={3}>
        <ringGeometry args={[1.3, 4.2, 256, 8]} />
      </mesh>
    </>
  );
};

// ------------------------------------------------------------ the composition

const fontFace = (file: string) => {
  const family = file.replace(/\.[a-z]+$/i, "");
  return { family, css: `@font-face{font-family:'${family}';src:url('${staticFile(file)}');}` };
};

/** A short label near the top, in the style of Overlays.tsx's titles. */
const Caption: React.FC<{ text: string; font: string; color: string; accent: string }> = ({ text, font, color, accent }) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames } = useVideoConfig();
  const face = fontFace(font);
  const s = spring({ frame: frame - 8, fps, config: { damping: 12, stiffness: 120 } });
  const exit = interpolate(frame, [durationInFrames - 12, durationInFrames], [1, 0], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  const size = Math.round(width * 0.07);
  return (
    <AbsoluteFill style={{ justifyContent: "flex-start", alignItems: "center", paddingTop: height * 0.11, opacity: exit }}>
      <style>{face.css}</style>
      <div style={{ fontFamily: `'${face.family}'`, fontSize: size, color, letterSpacing: "0.12em", textAlign: "center",
        maxWidth: width * 0.86, transform: `translateY(${(1 - s) * size}px)`, opacity: Math.min(1, s * 1.4),
        textShadow: `0 ${size * 0.06}px ${size * 0.2}px rgba(0,0,0,0.85)` }}>{text.toUpperCase()}</div>
      <div style={{ height: size * 0.08, width: width * 0.22 * s, background: accent, borderRadius: 99, marginTop: size * 0.25,
        boxShadow: `0 0 ${size * 0.3}px ${accent}` }} />
    </AbsoluteFill>
  );
};

export const SpaceScene: React.FC<SpaceProps> = (props) => {
  const { width, height } = useVideoConfig();
  const aspect = width / height;
  const body = BODIES.includes(props.body) ? props.body : "earth";
  const shot = { ...props, body, aspect };
  const Shot = {
    planet: PlanetShot, orbit: OrbitShot, asteroid: AsteroidShot, spaceship: ShipShot,
    galaxy: GalaxyShot, starfield: StarfieldShot, blackhole: BlackHoleShot,
  }[props.kind] ?? PlanetShot;
  return (
    <AbsoluteFill style={{ backgroundColor: "#000" }}>
      <ThreeCanvas width={width} height={height} camera={{ fov: FOV, near: 0.05, far: 400, position: [0, 0, 10] }}
        gl={{ antialias: true, preserveDrawingBuffer: true }}>
        <Shot {...shot} />
      </ThreeCanvas>
      {props.caption ? <Caption text={props.caption} font={props.font} color={props.color} accent={props.accent} /> : null}
    </AbsoluteFill>
  );
};
