import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { Box3, Vector3 } from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { makeBow } from '../src/twinBow.ts';
import { buildTwinRig, robotPointToWorld } from '../src/twinRig.ts';

const physicalPick = [154, -212.68342510005894, -60.75373458862305, 67];
const tolerance = .000001;

async function station() {
  const glb = await readFile(new URL('../public/twin/station.glb', import.meta.url));
  const {scene} = await new GLTFLoader().parseAsync(glb.buffer.slice(glb.byteOffset, glb.byteOffset + glb.byteLength), '');
  const rig = buildTwinRig(scene);
  const cover = scene.getObjectByName('Equipment-Cover');
  return { rig, cover, bow: makeBow() };
}

function jointsAt([x, y, z, r]) {
  const radial = Math.hypot(x,y) - 109.5;
  const height = z + 53;
  const d = Math.PI / 180;
  const bearing = Math.atan2(height, radial) / d;
  const angle = Math.acos(Math.hypot(radial, height) / 350) / d;
  const yaw = Math.atan2(y,x) / d;
  return [yaw, 90 - bearing - angle, angle - bearing, r - yaw];
}

test('the bow touches the electrical control-box lid and the P15 nozzle without a pickup jump', async () => {
  const {rig, cover, bow} = await station();
  const native = new Box3().setFromObject(cover);
  for (const pick of [physicalPick, [150, -200, -48, 85]]) {
    rig.alignTray({P15: pick});
    rig.placeBow(bow, 'P15');
    const seated = bow.position.clone(), heading = bow.quaternion.clone();
    const lid = new Box3().setFromObject(cover);
    const shape = new Box3().setFromObject(bow, true);
    assert.ok(Math.abs(shape.min.y - lid.max.y) < tolerance);
    assert.ok(Math.abs(shape.max.y - seated.y) < tolerance);
    assert.ok(lid.min.x < shape.min.x && shape.max.x < lid.max.x);
    assert.ok(lid.min.z < shape.min.z && shape.max.z < lid.max.z);
    assert.equal(lid.min.x, native.min.x);
    assert.ok(Math.abs(lid.min.y - native.min.y) < tolerance);
    rig.setJoints(jointsAt(pick));
    rig.placeBow(bow, 'tool');
    assert.ok(bow.position.distanceTo(seated) < tolerance);
    assert.ok(bow.quaternion.angleTo(heading) < tolerance);
    // While held, the bow follows the wrist; after release it returns to the taught spot.
    rig.setJoints([10, 20, 40, -33]);
    rig.placeBow(bow, 'tool');
    assert.ok(bow.position.distanceTo(rig.nozzleTip.getWorldPosition(new Vector3())) < tolerance);
    assert.ok(bow.position.distanceTo(seated) > .01);
    rig.placeBow(bow, 'P15');
    assert.ok(bow.position.distanceTo(seated) < tolerance);
    assert.ok(bow.quaternion.angleTo(heading) < tolerance);
  }
});

test('untaught, uncertain, and separately located P15 keep the enclosure in its authored position', async () => {
  const {rig, cover, bow} = await station();
  const native = new Box3().setFromObject(cover);
  rig.alignTray({P15: physicalPick});
  rig.placeBow(bow, 'unknown');
  assert.equal(bow.visible, false);
  const far = [164, 371, -80, -202];
  rig.alignTray({P15: far});
  rig.placeBow(bow, 'P15');
  assert.ok(new Box3().setFromObject(cover).equals(native));
  assert.equal(bow.visible, true);
  const nozzle = robotPointToWorld(far); nozzle.y -= .048;
  assert.ok(nozzle.distanceTo(bow.position) < tolerance);
  rig.alignTray({P15: null});
  rig.placeBow(bow, 'P15');
  assert.equal(bow.visible, false);
  assert.ok(new Box3().setFromObject(cover).equals(native));
});
