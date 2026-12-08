import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToString } from 'react-dom/server';
import { firebaseHandFeedback, isUrgentLocalInput, useMaintenanceHardware } from '../src/useMaintenanceHardware.ts';
import { handCoordinates, initialFeed, presentQuestFeed, readQuestFeed } from '../src/maintenanceFeed.ts';

const zero = { x: 0, y: 0, z: 0, r: 0 };
const center = { mode: 'jog', clutch: true, home: false, estop: false, jog: zero };
const right = { ...center, jog: { ...zero, x: 1 } };
const left = { ...center, jog: { ...zero, x: -1 } };
const almostCenter = { ...center, jog: { ...zero, x: 0.08 } };

const hand = { ...center, mode: 'hand', hand_mm: { ...zero, calibrated: true } };
const readyHand = { status: 'ready', age_ms: 10, max_age_ms: 900, input_format: 'quest_sticks',
  control: { ...hand, seq: 20, timestamp_ms: 1000, suction: true, speed_pct: 20 } };

test('a sender counter is optional for raw Quest telemetry while the capture still expires', () => {
  const raw = { ...readyHand, control: { ...readyHand.control, seq: null } };
  assert.equal(readQuestFeed(raw, 1050).control, raw.control);
  assert.equal(readQuestFeed(raw, 1900).control, null);
  assert.throws(() => readQuestFeed({ ...raw, input_format: undefined }, 1050), SyntaxError);
});

test('only a fresh parsed Quest command changes the panel mode or can reach the simulator', () => {
  let state = presentQuestFeed(initialFeed, readQuestFeed(readyHand, 1010));
  assert.deepEqual(state.panel, { mode: 'hand', raw: true });
  assert.equal(state.control, readyHand.control);
  for (const status of ['clock_ahead', 'empty', 'untracked', 'loading', 'unavailable', 'invalid', 'stale']) {
    const received = readQuestFeed({ status, age_ms: 1000, control: { ...readyHand.control, mode: 'jog' } }, 2000);
    assert.equal(received.control, null);
    state = presentQuestFeed(state, received);
    assert.equal(state.status, status);
    assert.deepEqual(state.panel, { mode: 'hand', raw: true });
    assert.equal(state.control, null);
  }
  const late = readQuestFeed(readyHand, 1900);
  assert.equal(late.status, 'stale');
  assert.equal(late.control, null);
  const next = { ...readyHand, input_format: undefined, control: { ...readyHand.control, seq: 21, mode: 'jog', timestamp_ms: 2100 } };
  state = presentQuestFeed(state, readQuestFeed(next, 2110));
  assert.deepEqual(state.panel, { mode: 'jog', raw: false });
  assert.equal(state.control, next.control);
  state = presentQuestFeed(state, initialFeed);
  assert.equal(state.control, null);
  assert.deepEqual(state.panel, { mode: 'jog', raw: false });
});

test('malformed ready payloads are rejected before simulator use or numeric rendering', () => {
  for (const invalid of [null, { status: 'constructor' }, { ...readyHand, control: null }, { ...readyHand, max_age_ms: 0 },
    ...[{ mode: 'unknown' }, { jog: null }, { hand_mm: { ...zero, x: '4', calibrated: true } }, { clutch: 1 }].map(bad => ({
      ...readyHand, control: { ...readyHand.control, ...bad },
    }))]) {
    assert.throws(() => readQuestFeed(invalid, 1010), SyntaxError);
  }
  const unavailable = readQuestFeed({ status: 'unavailable', age_ms: null, seq: {} }, 1100);
  assert.equal(unavailable.seq, undefined);
  assert.equal(presentQuestFeed(initialFeed, unavailable).panel, null);
});
const handState = {
  active: true, source: 'firebase', owner: 'quest', accepted_mode: 'hand', phase: 'ready',
  neutral_seen: true, accepted_clutch: false, pose: [188.2, 133.8, 113.1, -74],
  hand_robot_origin: [188.2, 133.8, 113.1, -74], hand_offset: { x: 90.3, y: -78.1, z: 42.8 }, moves_sent: 21,
  last_target: [188.2, 133.8, 113.1, -74],
};

test('raw Hand follows the accepted mode and measured origin independently of trigger and neutral, legacy Hand keeps its clutch', () => {
  const released = { ...hand, clutch: false };
  const result = firebaseHandFeedback(handState, 'ready', released, true);
  assert.match(result.message, /รับโหมด Hand.*ขยับมือขวา/);
  assert.doesNotMatch(result.message, /Grip|clutch|trigger|รอจอยกลาง/);
  assert.deepEqual(Object.values(result.target).map(v => +v.toFixed(1)), [278.5, 55.7, 155.9]);
  assert.deepEqual(result.limited, []);
  assert.notDeepEqual(result.target, handState.last_target.slice(0, 3));
  for (const gate of [null, true, false]) {
    assert.deepEqual(firebaseHandFeedback({ ...handState, neutral_seen: false, accepted_clutch: gate }, 'ready', hand, true), result);
  }
  const legacy = firebaseHandFeedback(handState, 'ready', released, false);
  assert.match(legacy.message, /clutch = false/);
  assert.doesNotMatch(legacy.message, /trigger|ไกซ้าย/);
  assert.match(firebaseHandFeedback({ ...handState, neutral_seen: false }, 'ready', released, false).message, /รอจอยกลาง/);
});

test('Hand feedback withholds the goal when feed and robot are not ready for the same mode', () => {
  const cases = [
    [null, 'ready', /รอสถานะ/], [{ ...handState, active: false }, 'ready', /ยังไม่มีเซสชัน/],
    [{ ...handState, source: 'local' }, 'ready', /จอยบนเว็บ/],
    [{ ...handState, accepted_mode: 'jog' }, 'ready', /backend ยังรับ Jog/],
    [{ ...handState, phase: 'waiting_feed' }, 'ready', /รอเฟรม/], [handState, 'stale', /รอเฟรม/],
    [{ ...handState, hand_offset: null }, 'ready', /รอพิกัด/],
    [{ ...handState, pose: [188, 134, 205, 0] }, 'ready', /ใช้ Jog/],
  ];
  for (const [state, status, reason] of cases) {
    const result = firebaseHandFeedback(state, status, hand, true);
    assert.equal(result.target, null);
    assert.match(result.message, reason);
  }
});

test('Hand target and origin show all three axes while waiting, without reusing live values', () => {
  assert.equal(handCoordinates(handState.hand_offset), 'X 90.3 · Y -78.1 · Z 42.8');
  for (const status of ['stale', 'invalid', 'clock_ahead', 'unavailable']) {
    const feedback = firebaseHandFeedback(handState, status, null, true);
    assert.equal(handCoordinates(feedback.target), 'X — · Y — · Z —');
  }
  assert.equal(handCoordinates(undefined), 'X — · Y — · Z —');
});

test('real Hand goal uses the workspace reported by the station and falls back to the published bounds', () => {
  const state = { ...handState, pose: [225.7, 68.5, 131.12, 69.3], hand_robot_origin: [225.7, 68.5, 131.12, 69.3],
    hand_offset: { x: 0, y: 0, z: 100 } };
  assert.equal(firebaseHandFeedback(state, 'ready', hand, true).target.z, 200);
  const beyond = { ...state, hand_offset: { x: 200, y: 0, z: -250 } };
  assert.deepEqual(firebaseHandFeedback(beyond, 'ready', hand, true).target, { x: 370, y: 68.5, z: -70 });
  const hardware = { ...state, hand_workspace: { x: [-100, 350], y: [-350, 350], z: [-60, 190] } };
  const feedback = firebaseHandFeedback(hardware, 'ready', hand, true);
  assert.equal(feedback.target.z, 190);
  assert.deepEqual(feedback.limited, ['Z']);
});

test('Firebase monitor cannot acquire a browser lease or send controller inputs', async t => {
  t.after(() => { delete globalThis.document; });
  globalThis.document = { hidden: false };
  const fetch = t.mock.method(globalThis, 'fetch', () => { throw new Error('unexpected write'); });
  let hardware;
  function Monitor() {
    hardware = useMaintenanceHardware(true, true, 'firebase');
    return null;
  }
  renderToString(createElement(Monitor));
  await hardware.arm();
  hardware.input({ ...right, seq: 1 });
  hardware.disarm();
  await hardware.stopQuest(); // No observed active headset session.
  assert.equal(fetch.mock.callCount(), 0);
});

test('centering a moving stick bypasses outstanding writes once, then steering waits', () => {
  assert.equal(isUrgentLocalInput(right, center), true);
  assert.equal(isUrgentLocalInput(center, left), false);
  assert.equal(isUrgentLocalInput(center, center), false);
  assert.equal(isUrgentLocalInput(right, left), false);
  const stillRotating = { ...center, jog: { ...zero, r: 0.25 } };
  assert.equal(isUrgentLocalInput(right, stillRotating), false);
  assert.equal(isUrgentLocalInput(stillRotating, center), true);
  assert.equal(isUrgentLocalInput(right, almostCenter), true);
  assert.equal(isUrgentLocalInput(almostCenter, center), false);
  assert.equal(isUrgentLocalInput(right, { ...center, jog: { ...zero, x: 0.06, y: 0.08 } }), false);
});

test('stop and release keep priority and zero jog fields do not prioritize Home or Hand', () => {
  assert.equal(isUrgentLocalInput(null, { ...center, estop: true }), true);
  assert.equal(isUrgentLocalInput(center, { ...center, clutch: false }), true);
  assert.equal(isUrgentLocalInput(right, { ...center, home: true }), false);
  assert.equal(isUrgentLocalInput(right, { ...center, mode: 'hand' }), false);
  assert.equal(isUrgentLocalInput(null, center), false);
});

test('a center packet overtakes an outstanding move but a newer direction waits for both acknowledgements', async t => {
  t.after(() => { delete globalThis.document; });
  globalThis.document = { hidden: false };
  const posted = [];
  const replies = [];
  const ok = body => ({ ok: true, json: async () => body });
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.endsWith('/arm')) return ok({ session_id: 'mock-grip' });
    assert.equal(url, '/api/maintenance/input');
    const { session_id, control } = JSON.parse(options.body);
    assert.equal(session_id, 'mock-grip');
    posted.push(control.seq);
    return new Promise(resolve => { replies.push(() => resolve(ok({ ok: true }))); });
  });
  let hardware;
  function Controller() {
    hardware = useMaintenanceHardware(true, true, 'local');
    return null;
  }
  renderToString(createElement(Controller));
  await hardware.arm();
  hardware.input({ ...right, seq: 1 });
  hardware.input({ ...almostCenter, seq: 2 });
  hardware.input({ ...left, seq: 3 });
  hardware.input({ ...center, seq: 4 });
  assert.deepEqual(posted, [1, 2]);
  replies[1]();
  await new Promise(resolve => setImmediate(resolve));
  hardware.input({ ...left, seq: 5 });
  assert.deepEqual(posted, [1, 2]);
  replies[0]();
  await new Promise(resolve => setImmediate(resolve));
  hardware.input({ ...left, seq: 6 });
  assert.deepEqual(posted, [1, 2, 6]);
  replies[2]();
});
