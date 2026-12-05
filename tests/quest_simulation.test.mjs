import assert from 'node:assert/strict';
import test from 'node:test';
import {
  acceptQuestCommand, createQuestSimulation, haltQuestSimulation, jogProfile, QUEST_LIMITS,
  questSampleAge, resetQuestEstop, stepQuestSimulation,
} from '../src/questSimulation.ts';

const origin = { x: 0, y: 0, z: 0, r: 0 };

test('feed age includes the Firebase read once, and includes a delayed delivery', () => {
  // Captured at t=1000, backend finished a 550 ms GET at t=1600.
  assert.equal(questSampleAge(600, 1000, 1605), 605);
  assert.equal(questSampleAge(600, 1000, 1930), 930);
  assert.equal(questSampleAge(600, 1000, 1580), 600);
  assert.equal(questSampleAge(0, 1100, 1000), 0);
});
function command(seq, time, fields = {}) {
  return {
    seq, timestamp_ms: time, mode: 'jog', clutch: true, estop: false, home: false,
    suction: true, speed_pct: 20, jog: { ...origin, x: 1, r: -0.5 },
    hand_mm: { ...origin, calibrated: true }, ...fields,
  };
}

test('Stick deflection maps to speed for all axes, including the diagonal deadband and saturation', () => {
  for (const [axes, expected] of [
    [{ x: 0.099 }, 0], [{ x: 0.09999999999 }, 0], [{ x: -0.1 }, 20], [{ y: 0.55 }, 50],
    [{ z: -1 }, 80], [{ r: -0.55 }, 50], [{ x: 0.06, y: 0.08 }, 20],
    [{ x: 0.1675 }, 25], [{ x: 1, y: 1, z: 1 }, 80],
  ]) {
    assert.equal(jogProfile({ ...origin, ...axes }).speedPct, expected, JSON.stringify(axes));
  }
  const sim = createQuestSimulation(0);
  acceptQuestCommand(sim, command(1, 0, { jog: { ...origin, x: 1, y: -1 } }), 0);
  stepQuestSimulation(sim, 100);
  assert.ok(Math.abs(Math.hypot(sim.pose.x, sim.pose.y) - 8) < 1e-9);
  assert.equal(sim.pose.x, -sim.pose.y);
  acceptQuestCommand(sim, command(2, 100, { jog: { ...origin, z: 0.275, r: -0.55 } }), 100);
  stepQuestSimulation(sim, 200);
  assert.equal(sim.pose.z, 2.5);
  assert.equal(sim.pose.r, -4.5);
});

test('Jog uses stick speed and signed direction independently of the Hand/Home preset', () => {
  const sim = createQuestSimulation(0);
  acceptQuestCommand(sim, command(1, 0), 0);
  stepQuestSimulation(sim, 100);
  assert.deepEqual(sim.pose, { ...origin, x: 8, r: -3.6 });
  acceptQuestCommand(sim, command(2, 100, { speed_pct: 40 }), 100);
  stepQuestSimulation(sim, 200);
  assert.equal(sim.pose.x, 16);
  acceptQuestCommand(sim, command(3, 200, { clutch: false, suction: false }), 200);
  stepQuestSimulation(sim, 300);
  assert.equal(sim.pose.x, 16);
  assert.equal(sim.suction, false);
});

test('A held jog continuously changes speed and direction, pauses near center, and resumes', () => {
  const sim = createQuestSimulation(0);
  let seq = 0;
  function steer(time, axes) {
    acceptQuestCommand(sim, command(++seq, time, { jog: { ...origin, ...axes } }), time);
    stepQuestSimulation(sim, time + 100);
  }
  steer(0, { x: 0.1 });
  steer(100, { y: 0.55 });
  steer(200, { x: -1 });
  assert.deepEqual(sim.pose, { ...origin, x: -6, y: 5 });
  steer(300, { x: 0.09 });
  assert.equal(sim.clutch, true);
  assert.equal(sim.status, 'idle');
  assert.deepEqual(sim.pose, { ...origin, x: -6, y: 5 });
  steer(400, { z: -0.325 });
  // Continued travel over render frames without another input packet.
  for (const t of [520, 540, 560, 580, 600]) stepQuestSimulation(sim, t);
  assert.ok(Math.abs(sim.pose.z + 7) < 1e-9);
});

test('Old, duplicate and out-of-order frames cannot extend a held command', () => {
  const sim = createQuestSimulation(0);
  assert.equal(acceptQuestCommand(sim, command(4, 1200), 1000, 1400), true);
  assert.equal(acceptQuestCommand(sim, command(4, 1200), 1050, 20), false);
  assert.equal(acceptQuestCommand(sim, command(5, 1199), 1050, 20), false);
  assert.equal(acceptQuestCommand(sim, command(6, 1600), 1050, 1501), false);
  assert.equal(acceptQuestCommand(sim, command(6, 1600), 1050), false);
  stepQuestSimulation(sim, 1100);
  const stoppedAt = { ...sim.pose };
  assert.equal(sim.status, 'stale');
  assert.equal(sim.suction, false);
  stepQuestSimulation(sim, 2000);
  assert.deepEqual(sim.pose, stoppedAt);
});

test('Hand follows displacement from each calibrated grip or mode entry', () => {
  const sim = createQuestSimulation(0);
  const hand = (seq, t, x, calibrated = true, clutch = true) => command(seq, t, {
    mode: 'hand', clutch, hand_mm: { ...origin, x, calibrated },
  });
  acceptQuestCommand(sim, hand(1, 0, 80, false), 0);
  stepQuestSimulation(sim, 100);
  assert.equal(sim.status, 'uncalibrated');
  acceptQuestCommand(sim, hand(2, 100, 85), 100);
  stepQuestSimulation(sim, 200);
  assert.equal(sim.pose.x, 0);
  acceptQuestCommand(sim, hand(3, 200, 125), 200);
  stepQuestSimulation(sim, 300);
  assert.equal(sim.pose.x, 2);
  acceptQuestCommand(sim, hand(4, 300, -120, true, false), 300);
  acceptQuestCommand(sim, hand(5, 400, -120), 400);
  stepQuestSimulation(sim, 500);
  assert.equal(sim.pose.x, 2);
  acceptQuestCommand(sim, command(6, 500), 500);
  stepQuestSimulation(sim, 600);
  acceptQuestCommand(sim, hand(7, 600, 190), 600);
  stepQuestSimulation(sim, 700);
  assert.equal(sim.pose.x, 10);
});

test('A restarted Quest counter requires a fresh release after disconnection or expiry', () => {
  for (const transportLost of [false, true]) {
    const sim = createQuestSimulation(100);
    acceptQuestCommand(sim, command(47, 100, { estop: true }), 100);
    assert.equal(acceptQuestCommand(sim, command(0, 200, { clutch: false }), 200), false);
    if (transportLost) haltQuestSimulation(sim);
    const time = transportLost ? 300 : 1700;
    assert.equal(acceptQuestCommand(sim, command(0, time), time), false);
    assert.equal(acceptQuestCommand(sim, command(0, 100, { clutch: false }), time, 0), false);
    assert.equal(acceptQuestCommand(sim, command(0, time, { clutch: false }), time), true);
    assert.equal(sim.estopped, true);
    assert.equal(acceptQuestCommand(sim, command(48, 150), time + 10, 0), false);
    assert.equal(resetQuestEstop(sim, time + 20), true);
    assert.equal(acceptQuestCommand(sim, command(1, time + 20), time + 20), true);
    stepQuestSimulation(sim, time + 120);
    assert.equal(sim.pose.x, 8);
  }
});

test('Emergency stop latches across dropped connections and requires a fresh release and local reset', () => {
  const sim = createQuestSimulation(0);
  acceptQuestCommand(sim, command(1, 0, { estop: true }), 0);
  assert.equal(sim.status, 'estop');
  assert.equal(sim.suction, false);
  assert.equal(resetQuestEstop(sim, 0), false);
  haltQuestSimulation(sim);
  assert.equal(sim.estopped, true);
  acceptQuestCommand(sim, command(2, 10), 10);
  assert.equal(resetQuestEstop(sim, 10), false);
  acceptQuestCommand(sim, command(3, 20, { clutch: false }), 20);
  assert.equal(resetQuestEstop(sim, 1600), false);
  acceptQuestCommand(sim, command(4, 1700, { clutch: false }), 1700);
  assert.equal(resetQuestEstop(sim, 1700), true);
  assert.equal(sim.clutch, false);
  assert.equal(sim.suction, false);
  assert.deepEqual(sim.pose, origin);
});

test('Continuous Jog passes the initial plot extent and Home return cancels on grip release', () => {
  const sim = createQuestSimulation(0);
  for (let i = 0; i < 60; i++) {
    acceptQuestCommand(sim, command(i, i * 100, { speed_pct: 40 }), i * 100);
    stepQuestSimulation(sim, i * 100 + 100);
  }
  const stoppedAt = sim.pose.x;
  assert.equal(stoppedAt, 480);
  acceptQuestCommand(sim, command(60, 6000, { home: true }), 6000);
  stepQuestSimulation(sim, 6100);
  acceptQuestCommand(sim, command(61, 6100), 6100);
  stepQuestSimulation(sim, 6200);
  assert.equal(sim.pose.x, stoppedAt - 4);
  acceptQuestCommand(sim, command(62, 6200, { clutch: false }), 6200);
  stepQuestSimulation(sim, 6300);
  assert.equal(sim.pose.x, stoppedAt - 4);
});

test('Hand travel stays relative to a distant Jog pose, including after regripping', () => {
  const sim = createQuestSimulation(0);
  let seq = 0;
  let now = 0;
  function advance(fields) {
    acceptQuestCommand(sim, command(++seq, now, { speed_pct: 80, ...fields }), now);
    now += 100;
    stepQuestSimulation(sim, now);
  }
  for (let i = 0; i < 40; i++) advance({ jog: { ...origin, x: 1 } });
  const startX = sim.pose.x;
  assert.equal(startX, 320);
  const hand = (x, clutch = true) => ({ mode: 'hand', clutch, hand_mm: { ...origin, x, calibrated: true } });
  advance(hand(-150, false));
  advance(hand(-150));
  assert.equal(sim.pose.x, startX);
  for (let i = 0; i < 40; i++) advance(hand(150));
  assert.equal(sim.pose.x, startX + QUEST_LIMITS.x);
  advance(hand(0, false));
  advance(hand(0));
  advance(hand(-3));
  assert.equal(sim.pose.x, startX + QUEST_LIMITS.x - 3);
});
