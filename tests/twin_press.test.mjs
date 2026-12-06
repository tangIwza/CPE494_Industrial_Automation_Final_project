import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { Vector3 } from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { buildTwinRig, robotPointToWorld } from '../src/twinRig.ts';

const radians = Math.PI / 180;

function jointsFor([x,y,z,r]) {
  const radial = Math.hypot(x,y) - 109.5;
  const vertical = z + 53;
  const bearing = Math.atan2(vertical,radial);
  const halfAngle = Math.acos(Math.hypot(radial,vertical)/350);
  const j1 = Math.atan2(y,x)/radians;
  return [j1, 90-(bearing+halfAngle)/radians, (halfAngle-bearing)/radians, r-j1];
}

// Probe triangles on the actual CAD face 70 mm from the J4 axis in the GLB.
// The mounting plate underneath the flange and the thin edge are separate faces.
function pressingFace(part) {
  let total = 0;
  let bottom = Infinity;
  const normal = new Vector3(), center = new Vector3();
  part.traverse(mesh => {
    if (!mesh.isMesh) return;
    const geometry = mesh.geometry;
    const positions = geometry.getAttribute('position');
    const indices = geometry.getIndex();
    for (let i = 0; i < indices.count; i += 3) {
      const tri = [0,1,2].map(k => new Vector3().fromBufferAttribute(positions,indices.getX(i+k)));
      if (!tri.every(v => Math.abs(v.z - .070) < 1e-6)) continue;
      const [a,b,c] = tri.map(v => mesh.localToWorld(v));
      bottom = Math.min(bottom, a.y, b.y, c.y);
      const areaNormal = b.clone().sub(a).cross(c.clone().sub(a));
      const area = areaNormal.length()/2;
      normal.add(areaNormal);
      center.addScaledVector(a.add(b).add(c), area/3);
      total += area;
    }
  });
  assert.ok(Math.abs(total - .003445) < 1e-6, 'expected 65 × 53 mm outer CAD face');
  return {normal: normal.normalize(), center: center.divideScalar(total), bottom};
}

test('Part1 leads the P11→P12 closing stroke and stays keyed to J4 throughout the cycle', async () => {
  const path = new URL('../public/twin/station.glb', import.meta.url);
  const data = await readFile(path);
  const {scene} = await new GLTFLoader().parseAsync(data.buffer.slice(data.byteOffset,data.byteOffset+data.byteLength),'');
  const rig = buildTwinRig(scene);
  const part = scene.getObjectByName('Part1');
  const p11 = [220,72,0,-119], p12 = [297,72,0,-119], p10 = [360.58,69.997,112.94,-36];
  const closing = robotPointToWorld(p12).sub(robotPointToWorld(p11)).normalize();
  let firstCenter;
  for (const pose of [p11,p12,[340,51.45,83.43,66.04]]) {
    rig.setJoints(jointsFor(pose));
    scene.updateMatrixWorld(true);
    const flange = rig.wrist.getWorldPosition(new Vector3());
    const face = pressingFace(part);
    const rotationFromClosing = (pose[3] - p11[3]) * radians;
    const expected = closing.clone().applyAxisAngle(new Vector3(0,1,0),rotationFromClosing);
    assert.ok(face.normal.dot(expected) > .99999);
    assert.ok(Math.abs(face.center.clone().sub(flange).dot(expected)-.070) < 1e-5);
    assert.ok(Math.abs(flange.y-face.bottom-.053) < 1e-5);
    const nozzle = rig.nozzleTip.getWorldPosition(new Vector3());
    assert.ok(nozzle.distanceTo(robotPointToWorld(pose).add(new Vector3(0,-.048,0))) < 1e-5);
    if (pose === p11) firstCenter = face.center;
    if (pose === p12) {
      assert.ok(Math.abs(face.center.clone().sub(firstCenter).dot(closing)-.077) < 1e-5);
      const bag = robotPointToWorld(p10);
      assert.ok(Math.abs(face.center.z-bag.z)<.020 && Math.abs(face.center.x-bag.x)<.030);
    }
  }
});
