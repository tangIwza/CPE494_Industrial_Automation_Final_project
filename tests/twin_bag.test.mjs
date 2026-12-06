import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { Raycaster, Vector3 } from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { BAG_SIZE, bagPressStage, makePaperBag, paperBagPressFraction } from '../src/twinBag.ts';
import { buildTwinRig, robotPointToWorld } from '../src/twinRig.ts';

const bagOrigin = robotPointToWorld([360.58, 69.997, 112.94, -36]);
bagOrigin.y = .147; // top surface of the belt
const tcp = x => robotPointToWorld([x, 72, 0, -119]);

test('only the bag stroke in the current order can close it, including after a tab remount', () => {
  const payload = {order_seq:12, held:'bow', uncertain:false, belt_elapsed_s:0};
  const active = {order_id:'ORD-001', seq:12, point:'P12', step:'MovJ P12 · 30%'};
  const wait = {message:'ORD-001 · Wait 1 s · P12'};
  const boundary = {message:'ORD-001 · completed'};
  assert.equal(bagPressStage(payload,active,[]),'pressing');
  assert.equal(bagPressStage(payload,{...active,step:'Wait 1 s · P12'},[]),'passed');
  assert.equal(bagPressStage(payload,{...active,point:'P11'},[wait,boundary]),'passed');
  assert.equal(bagPressStage(payload,{...active,point:'P11'},[boundary,wait]),'inactive');
  assert.equal(bagPressStage({...payload,held:'P1'},active,[wait]),'inactive');
  assert.equal(bagPressStage(payload,{...active,seq:13},[wait]),'inactive');
  assert.equal(bagPressStage(payload,null,[wait]),'inactive');
  assert.equal(bagPressStage({...payload,held:null,belt_elapsed_s:1},null,[]),'passed');
  assert.equal(bagPressStage({...payload,uncertain:true,belt_elapsed_s:1},null,[]),'inactive');
});

test('the paper rim and handles pinch above the contents while the footprint stays fixed', () => {
  const bag = makePaperBag();
  const [body, handleA, handleB] = bag.children;
  const folds = [body, handleA, handleB];
  assert.equal(BAG_SIZE.height, .090);
  assert.ok(folds.every(mesh => mesh.morphTargetInfluences[0] === 0));
  bag.setClosure(1);
  assert.ok(folds.every(mesh => mesh.morphTargetInfluences[0] === 1));
  const point = new Vector3();
  for (let i=0; i<body.geometry.attributes.position.count; i++) {
    const open = new Vector3().fromBufferAttribute(body.geometry.attributes.position, i);
    body.getVertexPosition(i, point);
    if (open.y < .062) assert.ok(open.distanceTo(point) < 1e-7);
    if (open.y > .089) assert.ok(Math.abs(point.z - .005) < .0011);
  }
  const openGap = Math.abs(handleB.geometry.attributes.position.getZ(0) - handleA.geometry.attributes.position.getZ(0));
  const closedGap = Math.abs(handleB.getVertexPosition(0, point).z - handleA.getVertexPosition(0, point).z);
  assert.ok(closedGap < openGap / 3);
  bag.setClosure(0);
  assert.ok(folds.every(mesh => mesh.morphTargetInfluences[0] === 0));
});

test('the bow touches the bag panel through the closing stroke and travels with it on the belt', () => {
  const bag = makePaperBag();
  const bow = bag.attachedBow;
  assert.equal(bow.visible, false);
  bow.visible = true;
  const body = bag.getObjectByName('Open folded paper');
  const anchor = new Vector3();
  for (const closure of [0, .25, .5, .75, 1]) {
    bag.setClosure(closure);
    bag.updateMatrixWorld(true);
    bow.getWorldPosition(anchor);
    const ray = new Raycaster(anchor.clone().add(new Vector3(0,0,.05)), new Vector3(0,0,-1));
    const hit = ray.intersectObject(body)[0];
    assert.ok(hit && hit.point.distanceTo(anchor) < 1e-7, 'knot anchor contacts the creasing paper');
    const outward = new Vector3(0,-1,0).transformDirection(bow.matrixWorld);
    assert.ok(outward.z > 0 && Math.abs(outward.dot(hit.face.normal)) > .99999,
      'loops face out parallel to the panel');
  }
  const beltTravel = .34;
  bag.position.x += beltTravel;
  const displacement = bow.getWorldPosition(new Vector3()).sub(anchor);
  assert.ok(displacement.distanceTo(new Vector3(beltTravel,0,0)) < 1e-7);
  bag.visible = false;
  const rendered = [];
  bag.traverseVisible(node => rendered.push(node));
  assert.ok(!rendered.includes(bow));
});

test('the taught closing stroke engages the 90 mm rim with the actual CAD face', async () => {
  const bytes = await readFile(new URL('../public/twin/station.glb', import.meta.url));
  const {scene} = await new GLTFLoader().parseAsync(
    bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength), '');
  const rig = buildTwinRig(scene);
  const x=297, y=72, z=0, r=-119;
  const deg = 180 / Math.PI, yaw = deg * Math.atan2(y,x);
  const horizontal = Math.hypot(x,y)-109.5, vertical=z+53;
  const direction = deg * Math.atan2(vertical,horizontal);
  const half = deg * Math.acos(Math.hypot(horizontal,vertical)/350);
  rig.setJoints([yaw,90-direction-half,half-direction,r-yaw]);
  scene.updateMatrixWorld(true);
  const ray = new Raycaster(new Vector3(bagOrigin.x,bagOrigin.y+BAG_SIZE.height,bagOrigin.z+.10),
    new Vector3(0,0,-1));
  const hit = ray.intersectObject(scene.getObjectByName('Part1'))[0];
  assert.ok(hit && Math.abs(hit.point.z - (tcp(x).z + .070)) < .00001, 'plate covers the centre of the rim');
  ray.ray.origin.y = bagOrigin.y + .060;
  assert.equal(ray.intersectObject(scene.getObjectByName('Part1')).length, 0, 'old bag was below the plate');
  assert.equal(paperBagPressFraction(bagOrigin, tcp(220), r), 0);
  const halfway = paperBagPressFraction(bagOrigin, tcp(283), r);
  assert.ok(halfway > 0 && halfway < 1);
  assert.equal(paperBagPressFraction(bagOrigin, tcp(297), r), 1);
  for (const miss of [new Vector3(.12,0,0), new Vector3(0,.15,0), new Vector3(0,0,.12)]) {
    assert.equal(paperBagPressFraction(bagOrigin,tcp(297).add(miss),r),0);
  }
  assert.equal(paperBagPressFraction(bagOrigin,tcp(297),r+180),0);
});
