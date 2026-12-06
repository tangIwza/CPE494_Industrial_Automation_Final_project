import { useEffect, useRef, useState } from 'react';
import { Crosshair, MapPin, RotateCcw } from 'lucide-react';
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { buildTwinRig, robotPointToWorld } from './twinRig';
import { makePaperBag, paperBagPressFraction, type BagPressStage } from './twinBag';
import { makeBow } from './twinBow';
import type { Pose, StationConfig } from './types';
import type { TwinPayload, TwinReading } from './useTwinTelemetry';

interface Props {
  reading: TwinReading | null;
  live: boolean;
  points: StationConfig['points'];
  payload?: TwinPayload;
  conveyorOn: boolean;
  bagStage: BagPressStage;
}

function disposeObject(root: THREE.Object3D) {
  const materials = new Set<THREE.Material>();
  const geometries = new Set<THREE.BufferGeometry>();
  root.traverse(node => {
    const object = node as THREE.Mesh;
    if (object.geometry) geometries.add(object.geometry);
    if (object.material) {
      const list = Array.isArray(object.material) ? object.material : [object.material];
      list.forEach(material => materials.add(material));
    }
  });
  const textures = new Set<THREE.Texture>();
  for (const material of materials) {
    for (const value of Object.values(material)) if (value instanceof THREE.Texture) textures.add(value);
    material.dispose();
  }
  for (const texture of textures) texture.dispose();
  for (const geometry of geometries) geometry.dispose();
}

// P11 and P17 deliberately share XYZ but have different wrist angles.
function waypointMarkers(points: StationConfig['points']) {
  const group = new THREE.Group();
  const positions = new Map<string, { names: string[]; position: THREE.Vector3 }>();
  for (const [name, pose] of Object.entries(points)) {
    if (!pose) continue;
    const key = pose.slice(0, 3).map(n => n.toFixed(2)).join('/');
    const at = positions.get(key);
    if (at) at.names.push(name);
    else positions.set(key, { names: [name], position: robotPointToWorld(pose) });
  }
  const pinGeometry = new THREE.SphereGeometry(.004, 10, 8);
  const pinMaterial = new THREE.MeshBasicMaterial({ color: 0x2361cf, depthTest: false });
  if (!positions.size) { pinGeometry.dispose(); pinMaterial.dispose(); }
  for (const { names, position } of positions.values()) {
    const pin = new THREE.Mesh(pinGeometry, pinMaterial);
    pin.position.copy(position);
    pin.renderOrder = 5;
    const canvas = document.createElement('canvas');
    canvas.width = names.length > 1 ? 200 : 96;
    canvas.height = 52;
    const ctx = canvas.getContext('2d');
    if (ctx) {
      ctx.fillStyle = '#254684';
      ctx.beginPath();
      ctx.roundRect(1, 1, canvas.width - 2, 50, 14);
      ctx.fill();
      ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
      ctx.fillStyle = 'white'; ctx.font = 'bold 28px system-ui';
      ctx.fillText(names.join(' / '), canvas.width / 2, 27);
      const texture = new THREE.CanvasTexture(canvas);
      texture.colorSpace = THREE.SRGBColorSpace;
      const tag = new THREE.Sprite(new THREE.SpriteMaterial({ map: texture, depthTest: false }));
      tag.scale.set(.023 * canvas.width / canvas.height, .023, 1);
      tag.position.y = .017;
      tag.renderOrder = 6;
      pin.add(tag);
    }
    group.add(pin);
  }
  return group;
}

function stationPayload(rig: ReturnType<typeof buildTwinRig>, scene: THREE.Scene) {
  const copies = new Map<string, THREE.Object3D>();
  const bow = makeBow();
  scene.add(bow);
  const bag = makePaperBag();
  scene.add(bag);
  let closure = 0;
  const wristPosition = new THREE.Vector3(), wristDirection = new THREE.Vector3();
  const tip = new THREE.Vector3();
  const heights = new Map<string, number>();
  for (const [point, piece] of rig.pieces) {
    const bounds = new THREE.Box3().setFromObject(piece);
    heights.set(point, (bounds.max.y - bounds.min.y) / 2);
  }
  function copy(key: string, point: string) {
    const existing = copies.get(key);
    if (existing) return existing;
    const source = rig.pieces.get(point);
    if (!source) return;
    source.updateWorldMatrix(true, false);
    const center = new THREE.Box3().setFromObject(source).getCenter(new THREE.Vector3());
    const visual = source.clone(true);
    visual.visible = true;
    visual.matrixAutoUpdate = true;
    source.matrixWorld.decompose(visual.position, visual.quaternion, visual.scale);
    visual.position.sub(center);
    const marker = new THREE.Group();
    marker.add(visual);
    scene.add(marker);
    copies.set(key, marker);
    return marker;
  }
  let lastPayload: TwinPayload | undefined;
  let lastPayloadKey = '';
  let lastOrder: number | null = null;
  const falling = new Map<string, { start: number; from: THREE.Vector3 }>();
  let drops: { key: string; visual: THREE.Object3D; index: number; halfHeight: number }[] = [];
  let held: THREE.Object3D | undefined;
  return function update(payload: TwinPayload | undefined, points: Props['points'], yaw: number,
                         travelSeconds: number, bagStage: BagPressStage) {
    rig.nozzleTip.getWorldPosition(tip);
    const key = payload === lastPayload ? lastPayloadKey : payload ? JSON.stringify([payload.order_seq, payload.held, payload.placements, payload.drops]) : '';
    lastPayload = payload;
    if (key !== lastPayloadKey) {
      lastPayloadKey = key;
      const sameOrder = payload != null && payload.order_seq !== null && payload.order_seq === lastOrder;
      lastOrder = payload?.order_seq ?? null;
      if (!sameOrder) { falling.clear(); closure = 0; }
      const keep = new Set<string>();
      for (const [point, piece] of rig.pieces) piece.visible = !payload?.placements[point];
      held = undefined;
      const heldPoint = payload?.held;
      if (heldPoint && rig.pieces.has(heldPoint)) {
        const id = 'held-' + heldPoint;
        keep.add(id);
        held = copy(id, heldPoint);
      }
      drops = [];
      for (const drop of payload?.drops ?? []) {
        const id = 'drop-' + drop.index + '-' + drop.point;
        const previouslyPlaced = copies.has(id);
        const visual = copy(id, drop.point);
        if (!visual) continue;
        keep.add(id);
        if (sameOrder && !previouslyPlaced && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
          falling.set(id, { start: performance.now(), from: tip.clone() });
        }
        drops.push({ key: id, visual, index: drops.length, halfHeight: heights.get(drop.point)! });
      }
      for (const [id, visual] of copies) {
        if (!keep.has(id)) { scene.remove(visual); copies.delete(id); }
      }
    }
    if (held && payload?.held) {
      held.position.copy(tip);
      held.position.y -= heights.get(payload.held)!;
      held.rotation.y = THREE.MathUtils.degToRad(yaw);
    }
    rig.placeBow(bow, payload?.bow ?? 'P15');
    bag.attachedBow.visible = payload?.bow_on_bag === true;
    if (!points.P10) { bag.visible = false; drops.forEach(d => { d.visual.visible = false; }); return; }
    const deposit = robotPointToWorld(points.P10);
    const parkedX = THREE.MathUtils.clamp(deposit.x, rig.belt.startX + .030, rig.belt.endX - .030);
    bag.position.set(parkedX, rig.belt.surfaceY, rig.belt.centerZ);
    if (bagStage === 'pressing') {
      rig.wrist.getWorldPosition(wristPosition);
      rig.wrist.getWorldDirection(wristDirection);
      const toolR = THREE.MathUtils.radToDeg(Math.atan2(wristDirection.x, wristDirection.z));
      closure = Math.max(closure, paperBagPressFraction(bag.position, wristPosition, toolR));
    } else if (bagStage === 'passed' && points.P12) {
      closure = Math.max(closure, paperBagPressFraction(bag.position, robotPointToWorld(points.P12), points.P12[3]));
    }
    bag.setClosure(closure);
    bag.position.x += travelSeconds * .055;
    bag.visible = bag.position.x <= rig.belt.endX + .030;
    for (const drop of drops) {
      drop.visual.visible = bag.visible;
      const x = drop.index % 2 === 0 ? -.012 : .012;
      const y = Math.min(.053, .002 + drop.halfHeight * (1 + 2 * Math.floor(drop.index / 2)));
      drop.visual.position.copy(bag.position);
      drop.visual.position.x += x;
      drop.visual.position.y += y;
      const release = falling.get(drop.key);
      if (release) {
        const t = Math.min(1, (performance.now() - release.start) / 320);
        drop.visual.position.lerp(release.from, 1 - t * t);
        if (t >= 1) falling.delete(drop.key);
      }
    }
  };
}

export default function TwinScene(props: Props) {
  const mount = useRef<HTMLDivElement>(null);
  const current = useRef(props);
  current.current = props;
  const [showPoints, setShowPoints] = useState(false);
  const showPointsRef = useRef(false);
  showPointsRef.current = showPoints;
  const reset = useRef<(() => void) | null>(null);
  const [error, setError] = useState('');
  const [loaded, setLoaded] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const host = mount.current;
    if (!host) return;
    let ended = false;
    let renderer: THREE.WebGLRenderer;
    setError(''); setLoaded(false);
    try { renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, powerPreference: 'high-performance' }); }
    catch { setError('เบราว์เซอร์เปิด WebGL ไม่สำเร็จ'); return; }
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.75));
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    host.appendChild(renderer.domElement);
    renderer.domElement.setAttribute('aria-label', 'ภาพสามมิติของสถานี Dobot MG400');
    renderer.domElement.style.touchAction = 'none';
    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(35, 1, .007, 8);
    const orbit = new OrbitControls(camera, renderer.domElement);
    orbit.enableDamping = true; orbit.dampingFactor = .1;
    orbit.minDistance = .22; orbit.maxDistance = 3;
    orbit.maxPolarAngle = Math.PI * .488;
    let model: THREE.Object3D | undefined;
    let automaticFit = true;
    const eyeDirection = new THREE.Vector3(.86, .68, 1.04).normalize();
    function fit() {
      const aspect = Math.max(.55, host!.clientWidth / Math.max(1, host!.clientHeight));
      let distance = Math.max(1.6, 1.4 / aspect);
      orbit.target.set(0, .3, 0);
      if (model) {
        const overall = new THREE.Box3().setFromObject(model);
        overall.getCenter(orbit.target);
        const right = new THREE.Vector3().crossVectors(camera.up, eyeDirection).normalize();
        const up = new THREE.Vector3().crossVectors(eyeDirection, right);
        const tanY = Math.tan(THREE.MathUtils.degToRad(camera.fov) / 2) / 1.12;
        const tanX = tanY * aspect;
        const vertex = new THREE.Vector3();
        let left = Infinity, rightEdge = -Infinity, bottom = Infinity, top = -Infinity;
        model.traverse(node => {
          if (!(node instanceof THREE.Mesh)) return;
          const positions = node.geometry.getAttribute('position');
          for (let i = 0; i < positions.count; i++) {
            vertex.fromBufferAttribute(positions, i).applyMatrix4(node.matrixWorld).sub(orbit.target);
            const z = vertex.dot(eyeDirection), x = vertex.dot(right), y = vertex.dot(up);
            // Each vertex constrains which side of the camera frustum can reach it.
            left = Math.min(left, x - tanX * z); rightEdge = Math.max(rightEdge, x + tanX * z);
            bottom = Math.min(bottom, y - tanY * z); top = Math.max(top, y + tanY * z);
          }
        });
        distance = Math.max(.4, (rightEdge - left) / (2 * tanX), (top - bottom) / (2 * tanY));
        orbit.target.addScaledVector(right, (rightEdge + left) / 2).addScaledVector(up, (top + bottom) / 2);
      }
      camera.position.copy(eyeDirection).multiplyScalar(distance).add(orbit.target);
      orbit.update();
      automaticFit = true;
    }
    reset.current = fit;
    orbit.addEventListener('start', () => { automaticFit = false; });
    scene.add(new THREE.HemisphereLight(0xfffcf6, 0x98a6b8, 2.35));
    const keyLight = new THREE.DirectionalLight(0xffffff, 2.1);
    keyLight.position.set(-1.4, 2.5, 1.8);
    scene.add(keyLight);
    const fill = new THREE.DirectionalLight(0xdae6ff, 1);
    fill.position.set(1.5, .8, -1.5); scene.add(fill);
    const grid = new THREE.GridHelper(2.4, 48, 0x98a8ba, 0xc3ceda);
    grid.position.y = -.002;
    grid.material.transparent = true; grid.material.opacity = .5;
    scene.add(grid);
    const resize = new ResizeObserver(() => {
      const w = host.clientWidth, h = host.clientHeight;
      if (w && h) { renderer.setSize(w, h); camera.aspect = w / h; camera.updateProjectionMatrix(); if (automaticFit) fit(); }
    });
    resize.observe(host);
    fit();
    let rig: ReturnType<typeof buildTwinRig> | undefined;
    let applyPayload: ReturnType<typeof stationPayload> | undefined;
    let markers = new THREE.Group();
    let markerKey = '';
    const request = new AbortController();
    const loader = new GLTFLoader();
    (async () => {
      const response = await fetch('/twin/station.glb', { signal: request.signal });
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const gltf = await loader.parseAsync(await response.arrayBuffer(), '/twin/');
      if (ended) { disposeObject(gltf.scene); return; }
      scene.add(gltf.scene);
      rig = buildTwinRig(gltf.scene);
      model = gltf.scene;
      rig.alignTray(current.current.points);
      scene.updateMatrixWorld(true);
      applyPayload = stationPayload(rig, scene);
      if (automaticFit) fit();
      setLoaded(true);
    })().catch(() => { if (!ended) setError('โหลดโมเดล CAD ของสถานีไม่สำเร็จ'); });
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');
    let displayed: Pose | null = null;
    let lastFrameTime = 0;
    let prevSample = -Infinity;
    let prevMarkerPoints: Props['points'] | undefined;
    let prevBelt = 0, beltUpdated = 0;
    const onContextLost = (event: Event) => { event.preventDefault(); setError('การแสดงผล WebGL ถูกพัก'); };
    renderer.domElement.addEventListener('webglcontextlost', onContextLost);
    renderer.setAnimationLoop(() => {
      if (ended || document.hidden) return;
      const now = performance.now();
      const { reading, live, points, payload, conveyorOn, bagStage } = current.current;
      const joint = reading?.frame.joints;
      if (rig && joint && reading) {
        const time = reading.measuredAt;
        if (!displayed || !live || reduced.matches || time - prevSample > 500) displayed = [...joint];
        else {
          const weight = 1 - Math.exp(-Math.min(150, now - lastFrameTime) / 34);
          for (let i=0; i<4; i++) {
            const gap = ((joint[i] - displayed[i] + 540) % 360 + 360) % 360 - 180;
            displayed[i] += gap * weight;
          }
        }
        rig.setJoints(displayed);
        prevSample = time;
      }
      lastFrameTime = now;
      if (prevMarkerPoints !== points) {
        prevMarkerPoints = points;
        const key = JSON.stringify(points);
        if (key !== markerKey) {
          markerKey = key; scene.remove(markers); disposeObject(markers);
          markers = waypointMarkers(points); scene.add(markers);
          rig?.alignTray(points);
        }
      }
      markers.visible = showPointsRef.current;
      const beltTime = payload?.belt_elapsed_s ?? 0;
      if (beltTime !== prevBelt) { prevBelt = beltTime; beltUpdated = now; }
      const travel = beltTime + (live && conveyorOn && beltUpdated ? Math.min(.15, (now - beltUpdated) / 1000) : 0);
      applyPayload?.(payload, points, reading?.frame.pose?.[3] ?? 0, travel,
        !live && bagStage === 'pressing' ? 'inactive' : bagStage);
      orbit.update();
      renderer.render(scene, camera);
    });
    return () => {
      ended = true;
      request.abort();
      reset.current = null;
      renderer.setAnimationLoop(null);
      renderer.domElement.removeEventListener('webglcontextlost', onContextLost);
      resize.disconnect(); orbit.dispose(); disposeObject(scene);
      renderer.dispose(); renderer.forceContextLoss(); renderer.domElement.remove();
    };
  }, [attempt]);

  const tool = 'inline-flex min-h-8 items-center justify-center gap-1.5 rounded-md border px-2.5 text-xs font-semibold shadow-sm focus-visible:outline-blue-500';
  return <div className="relative overflow-hidden rounded-lg border border-slate-200 bg-gradient-to-b from-slate-50 to-slate-200/80">
    <div ref={mount} className="h-[320px] w-full sm:h-[410px] xl:h-[470px]" />
    <div className="absolute left-2 top-2 flex flex-wrap gap-1.5 sm:left-3 sm:top-3">
      <button type="button" aria-pressed={showPoints} onClick={() => setShowPoints(value => !value)}
        className={tool + (showPoints ? ' border-blue-700 bg-blue-800 text-white' : ' border-slate-200 bg-white/95 text-slate-700')}>
        <MapPin size={14} /> P1–P17
      </button>
      <button type="button" onClick={() => reset.current?.()} className={tool + ' border-slate-200 bg-white/95 text-slate-700'}>
        <RotateCcw size={14} /> คืนมุมกล้อง
      </button>
    </div>
    {(!loaded || error) && <div className="pointer-events-none absolute inset-0 flex items-center justify-center">
      <div role="status" className="rounded-lg border border-slate-200 bg-white px-4 py-2 text-center text-sm shadow-sm">{error || 'กำลังโหลดโมเดลสถานี…'}
        {error && <button type="button" onClick={() => setAttempt(n => n + 1)} className="pointer-events-auto ml-2 font-semibold text-blue-700 underline">ลองอีกครั้ง</button>}
      </div>
    </div>}
    <span className="pointer-events-none absolute bottom-2 left-2 inline-flex items-center gap-1.5 rounded bg-white/90 px-2 py-1 text-[11px] text-slate-600">
      <Crosshair size={12} /> User 0 / Tool 0
    </span>
  </div>;
}
