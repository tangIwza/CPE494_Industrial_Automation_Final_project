import {
  BufferGeometry, CatmullRomCurve3, DataTexture, DoubleSide, Float32BufferAttribute,
  Group, Mesh, MeshStandardMaterial, RepeatWrapping, RGBAFormat, TubeGeometry, Vector3,
} from 'three';
import type { StationOrder, StationState } from './types';
import type { TwinPayload } from './useTwinTelemetry';
import { makeBow } from './twinBow.ts';

// Display model in metres. The origin is the centre of the bag's footprint on the belt.
export const BAG_SIZE = { width: 0.059, depth: 0.040, height: 0.090 } as const;
const lipDepth = BAG_SIZE.depth * 0.91 / 2;
const seamZ = 0.005;
const foldStartY = BAG_SIZE.height * .70;
const closedFrontLip = seamZ + lipDepth * .05;

export type BagPressStage = 'inactive' | 'pressing' | 'passed';

export function bagPressStage(payload: TwinPayload | undefined, active: StationOrder | null | undefined,
                             events: StationState['events']): BagPressStage {
  if (payload?.order_seq == null || payload.uncertain) return 'inactive';
  if (payload.belt_elapsed_s > 0) return 'passed';
  if (!active || active.seq !== payload.order_seq || payload.held !== 'bow') return 'inactive';
  if (active.point === 'P12') return active.step === 'Wait 1 s · P12' ? 'passed' : 'pressing';
  // Events are newest first. Wait is published only after the P12 move completed.
  // Stop at a previous run's terminal event because Firebase order IDs can repeat.
  const prefix = active.order_id + ' · ';
  for (const {message} of events) {
    if (!message.startsWith(prefix)) continue;
    const step = message.slice(prefix.length);
    if (step === 'Wait 1 s · P12') return 'passed';
    if (['completed', 'interrupted', 'failed'].includes(step)) break;
  }
  return 'inactive';
}

// The outer face of the fitted Part1 is 65 mm wide, 70 mm in front of Tool 0
// and ends 53 mm below it. Its face points along station +Z during the closing
// stroke (R = −119°). Intersect the face with the centre of the receiving lip.
// bagOrigin is the footprint on the stationary belt; all coordinates are metres.
export function paperBagPressFraction(bagOrigin: Vector3, tcpWorld: Vector3, toolR: number) {
  const rim = bagOrigin.y + BAG_SIZE.height;
  if (rim < tcpWorld.y - .053 || rim > tcpWorld.y - .003) return 0;
  const rotation = (toolR + 119) * Math.PI / 180;
  const sin = Math.sin(rotation), cos = Math.cos(rotation);
  if (cos <= 0) return 0;
  const faceX = tcpWorld.x + .070 * sin, faceZ = tcpWorld.z + .070 * cos;
  const acrossFace = (bagOrigin.x - faceX) / cos;
  if (Math.abs(acrossFace) > .0325) return 0;
  const faceDepth = faceZ - acrossFace * sin - bagOrigin.z;
  if (faceDepth > lipDepth + .003) return 0;
  const penetration = faceDepth + lipDepth;
  return Math.max(0, Math.min(1, penetration / (lipDepth + seamZ)));
}

function paperGrain() {
  const size = 96;
  const pixels = new Uint8Array(size * size * 4);
  let seed = 141;
  for (let i = 0; i < pixels.length; i += 4) {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    const value = 211 + (seed >>> 27);
    pixels.set([value, value, value, 255], i);
  }
  const texture = new DataTexture(pixels, size, size, RGBAFormat);
  texture.wrapS = texture.wrapT = RepeatWrapping;
  texture.needsUpdate = true;
  return texture;
}

export function makePaperBag() {
  const bag = new Group();
  bag.name = 'Kraft paper bag';
  const { width, depth, height } = BAG_SIZE;
  const w = width / 2, d = depth / 2;
  const grain = paperGrain();
  const kraft = new MeshStandardMaterial({
    color: 0xc69a60, map: grain, side: DoubleSide, roughness: 0.97, flatShading: true,
  });
  const folds: Mesh[] = [];
  function makeFold(geometry: BufferGeometry, material: MeshStandardMaterial, handleSide = 0) {
    const open = geometry.getAttribute('position');
    const closed = new Float32BufferAttribute(new Float32Array(open.count * 3), 3);
    for (let i = 0; i < open.count; i++) {
      const x = open.getX(i), y = open.getY(i), z = open.getZ(i);
      const t = Math.min(1, Math.max(0, (y / height - .70) / .30));
      const weight = t * t * (3 - 2 * t);
      const closedZ = handleSide ? z + seamZ - handleSide * (d * .87 - .0014) : seamZ + z * .05;
      closed.setXYZ(i, x, y, z + weight * (closedZ - z));
    }
    geometry.morphAttributes.position = [closed];
    const mesh = new Mesh(geometry, material);
    folds.push(mesh);
    return mesh;
  }
  const parts: number[] = [];
  const uvs: number[] = [];
  function triangle(a: Vector3, b: Vector3, c: Vector3) {
    for (const p of [a, b, c]) {
      parts.push(p.x, p.y, p.z);
      uvs.push((p.x + p.z) / width, (p.y + p.z * 0.25) / height);
    }
  }
  // Six vertices per horizontal ring. The side panels fold inward along their centre crease.
  function ring(y: number, halfW: number, halfD: number, tuck: number) {
    return [[-halfW, -halfD], [-halfW + tuck, 0], [-halfW, halfD],
      [halfW, halfD], [halfW - tuck, 0], [halfW, -halfD]]
      .map(([x, z]) => new Vector3(x, y, z));
  }
  const rings = [
    ring(0, w * 0.95, d * 0.92, 0),
    ring(0.009, w * 0.97, d, 0.002),
    ring(foldStartY, w, d, 0.004),
    ring(height, w * 0.98, lipDepth, 0.007),
  ];
  for (let row = 0; row < rings.length - 1; row++) {
    for (let i = 0; i < 6; i++) {
      const j = (i + 1) % 6;
      triangle(rings[row][i], rings[row][j], rings[row + 1][j]);
      triangle(rings[row][i], rings[row + 1][j], rings[row + 1][i]);
    }
  }
  for (let i = 0; i < 6; i++) {
    triangle(new Vector3(0, 0, 0), rings[0][(i + 1) % 6], rings[0][i]);
  }
  const paper = new BufferGeometry();
  paper.setAttribute('position', new Float32BufferAttribute(parts, 3));
  paper.setAttribute('uv', new Float32BufferAttribute(uvs, 2));
  paper.computeVertexNormals();
  const body = makeFold(paper, kraft);
  body.name = 'Open folded paper';
  body.castShadow = body.receiveShadow = true;
  bag.add(body);

  const cord = new MeshStandardMaterial({color: 0xad8149, roughness: 1});
  for (const side of [-1, 1]) {
    const path = new CatmullRomCurve3([
      [-0.012, height - 0.004, side * d * 0.87],
      [-0.013, height + 0.013, side * d * 0.96],
      [-0.008, height + 0.023, side * d * 1.01],
      [0, height + 0.026, side * d * 1.02],
      [0.008, height + 0.023, side * d * 1.01],
      [0.013, height + 0.013, side * d * 0.96],
      [0.012, height - 0.004, side * d * 0.87],
    ].map(([x, y, z]) => new Vector3(x, y, z)));
    const handle = makeFold(new TubeGeometry(path, 28, 0.00085, 6, false), cord, side);
    handle.name = 'Twisted paper handle';
    handle.castShadow = true;
    bag.add(handle);
  }
  const attachedBow = makeBow();
  attachedBow.name = 'Ribbon on the bag';
  attachedBow.visible = false;
  attachedBow.position.y = height * .85;
  bag.add(attachedBow);

  function setClosure(amount: number) {
    const weight = Math.min(1, Math.max(0, amount));
    for (const mesh of folds) mesh.morphTargetInfluences![0] = weight;
    // Follow the planar front panel between the stationary crease and moving lip.
    const frontLip = lipDepth + (closedFrontLip - lipDepth) * weight;
    const slope = (frontLip - d) / (height - foldStartY);
    attachedBow.position.z = d + (attachedBow.position.y - foldStartY) * slope;
    attachedBow.rotation.x = Math.atan2(-1, slope); // the ribbon projects out along local −Y
  }
  setClosure(0);
  return Object.assign(bag, { attachedBow, setClosure });
}
