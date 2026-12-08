import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { Vector3 } from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { buildTwinRig, robotPointToWorld } from '../src/twinRig.ts';

async function station() {
  const glb = await readFile(new URL('../public/twin/station.glb', import.meta.url));
  const { scene } = await new GLTFLoader().parseAsync(glb.buffer.slice(glb.byteOffset, glb.byteOffset + glb.byteLength), '');
  return { scene, rig: buildTwinRig(scene) };
}

test('the exported wrist follows MG400 encoder FK and the suction tip remains down', async () => {
  const { scene, rig } = await station();
  const d = Math.PI / 180;
  for (const q of [[0,0,0,0], [30,25,50,-40], [-30,10,25,90], [-85,25,50,13], [70,10,75,-100]]) {
    rig.setJoints(q);
    scene.updateMatrixWorld(true);
    const radius = 109.5 + 175 * Math.sin(q[1]*d) + 175 * Math.cos(q[2]*d);
    const height = 175 * Math.cos(q[1]*d) - 175 * Math.sin(q[2]*d) - 53;
    const tcp = [radius*Math.cos(q[0]*d), radius*Math.sin(q[0]*d), height, q[0] + q[3]];
    const expected = robotPointToWorld(tcp);
    assert.ok(rig.wrist.getWorldPosition(new Vector3()).distanceTo(expected) < 0.00001);
    expected.y -= 0.048;
    assert.ok(rig.nozzleTip.getWorldPosition(new Vector3()).distanceTo(expected) < 0.00001);
    const forward = rig.wrist.localToWorld(new Vector3(0,0,1)).sub(rig.wrist.getWorldPosition(new Vector3()));
    assert.ok(Math.abs(forward.x - Math.sin((q[0]+q[3])*d)) < 1e-8);
  }
});

test('all nine stock nodes stay on one rigid tray registered to measured pick poses', async () => {
  const {scene, rig} = await station();
  assert.ok(scene.getObjectByName('Part1'));
  assert.equal(rig.pieces.size, 9);
  const p1 = rig.pieces.get('P1');
  const p2 = rig.pieces.get('P2');
  const originalP1 = p1.getWorldPosition(new Vector3());
  const spacing = originalP1.distanceTo(p2.getWorldPosition(new Vector3()));
  const points = { P1: [241,252,-59,0], P2: [201,252,-59,0], P10: [360,70,113,0] };
  rig.alignTray(points);
  const pos1 = p1.getWorldPosition(new Vector3());
  assert.ok(Math.abs(pos1.distanceTo(p2.getWorldPosition(new Vector3())) - spacing) < 1e-8);
  assert.ok(Math.abs(pos1.y + 0.063 - robotPointToWorld(points.P1).y) < 1e-8);
  assert.equal(rig.belt.centerZ, robotPointToWorld(points.P10).z);
  rig.alignTray({});
  assert.ok(p1.getWorldPosition(new Vector3()).distanceTo(originalP1) < 1e-8);
  assert.equal(rig.belt.centerZ, 0.150);
});

test('pickup points use the taught gemstone colours and round or square profiles', async () => {
  const { rig } = await station();
  const sapphire = '1565df', ruby = 'ec3c50', emerald = '0eae6b';
  for (const [point, colour, round] of [
    ['P1', sapphire, true], ['P2', sapphire, true], ['P3', ruby, true],
    ['P4', emerald, true], ['P5', emerald, true], ['P6', sapphire, false],
    ['P7', sapphire, false], ['P8', ruby, false], ['P9', emerald, false],
  ]) {
    const piece = rig.pieces.get(point);
    assert.equal(piece.material.color.getHexString(), colour, point);
    const vertices = piece.geometry.getAttribute('position');
    let maxRadius = 0, halfWidth = 0;
    for (let i = 0; i < vertices.count; i++) {
      const x = vertices.getX(i), z = vertices.getZ(i);
      maxRadius = Math.max(maxRadius, Math.hypot(x, z));
      halfWidth = Math.max(halfWidth, Math.abs(x), Math.abs(z));
    }
    // The corner of a square is sqrt(2) half-widths from its centre.
    assert.ok(Math.abs(maxRadius / halfWidth - (round ? 1 : Math.SQRT2)) < .01, point);
  }
});
