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

function rawControls(sim) {
  let seq = 0;
  return (time, fields, questY) => {
    const frame = command(++seq, time, { clutch: false, suction: false, jog: origin, ...fields });
    assert.equal(acceptQuestCommand(sim, frame, time, 0, 'quest_sticks', questY), true);
  };
}

test('raw Jog and Hand follow new captures across missing, repeated and restarted counters', () => {
  const sim = createQuestSimulation(0, 'firebase');
  const frame = (seq, stamp, received, fields = {}) => acceptQuestCommand(sim, command(seq, stamp, {
    clutch: false, suction: false, jog: origin, ...fields,
  }), received, received - stamp, 'quest_sticks', true);
  assert.equal(frame(246, 100, 100), true);
  assert.equal(frame(246, 200, 200, { jog: { ...origin, x: 1 } }), true);
  stepQuestSimulation(sim, 300);
  assert.equal(sim.pose.x, 8);
  const hand = x => ({ mode: 'hand', hand_mm: { ...origin, calibrated: true, x } });
  assert.equal(frame(0, 300, 300, hand(21)), true);
  assert.equal(frame(null, 400, 400, hand(24)), true);
  const expiry = sim.expiresAt;
  assert.equal(frame(99, 400, 410, hand(123)), false);
  assert.equal(frame(100, 399, 420, hand(123)), false);
  assert.equal(sim.expiresAt, expiry);
  stepQuestSimulation(sim, 500);
  assert.equal(sim.pose.x, 11);
  stepQuestSimulation(sim, expiry);
  assert.equal(sim.status, 'stale');
  assert.equal(frame(101, 400, expiry, hand(321)), false);
  assert.equal(sim.command, null);
});

test('Raw Jog requires a fresh neutral frame at startup and after lost tracking or expired input', () => {
  const sim = createQuestSimulation(0);
  const send = rawControls(sim);
  sim.pose.x = 20;
  const held = { clutch: true, suction: true, home: true, jog: { ...origin, x: 1 } };
  send(0, held);
  send(50, { jog: { ...origin, x: 0.5 } });
  send(100, { home: true });
  send(150, held);
  stepQuestSimulation(sim, 200);
  assert.equal(sim.pose.x, 20);
  assert.equal(sim.clutch, false);
  assert.equal(sim.suction, false);
  send(250, {});
  send(300, { clutch: true, jog: { ...origin, z: 1 } });
  stepQuestSimulation(sim, 400);
  assert.equal(sim.pose.z, 8);

  haltQuestSimulation(sim); // Untracked or disconnected.
  send(450, held);
  stepQuestSimulation(sim, 500);
  assert.equal(sim.clutch, false);
  assert.deepEqual(sim.pose, { ...origin, x: 20, z: 8 });
  send(550, {});
  send(560, { home: true });
  send(570, { clutch: true, home: true });
  assert.equal(sim.status, 'idle'); // A held Home does not become a new press on regrip.
  send(590, { clutch: true });
  send(600, { clutch: true, home: true });
  stepQuestSimulation(sim, 700);
  assert.equal(sim.pose.x, 18);
  stepQuestSimulation(sim, 2100); // Lease expired before the next frame.
  send(2200, held);
  assert.equal(sim.clutch, false);
  assert.equal(sim.suction, false);
});

test('Fresh right trigger edges actuate the simulated valve with either Grip state', () => {
  const sim = createQuestSimulation(0);
  const send = rawControls(sim);
  send(0, {});
  send(10, { suction: true });
  assert.equal(sim.suction, true);
  send(20, { clutch: true, suction: true });
  assert.equal(sim.suction, true);
  send(30, {});
  assert.equal(sim.suction, false);
  send(40, { clutch: true, suction: true });
  assert.equal(sim.suction, true);
  send(50, { clutch: true });
  assert.equal(sim.suction, false);
});

test('Y in Jog leaves Hand unanchored; the first calibrated Hand sample establishes zero', () => {
  const sim = createQuestSimulation(0);
  const send = rawControls(sim);
  sim.pose = { x: 200, y: -100, z: 130, r: -75 };
  const startPose = { ...sim.pose };
  const hand = { x: -123, y: 521, z: 234, r: 81, calibrated: true };
  send(0, { hand_mm: hand }, true);
  assert.equal(sim.handOffset, null);
  const moved = { ...hand, x: -120, y: 519, z: 235 };
  send(10, { mode: 'hand', hand_mm: moved }, true);
  assert.deepEqual(sim.handOffset, { x: 0, y: 0, z: 0 });
  send(20, { mode: 'hand', clutch: true, hand_mm: moved }, true);
  stepQuestSimulation(sim, 120);
  assert.deepEqual(sim.pose, startPose);
  send(125, { mode: 'hand', hand_mm: moved }, true);
  assert.deepEqual(sim.handOffset, { x: 0, y: 0, z: 0 });
  send(135, { mode: 'hand', hand_mm: moved }, false);
  assert.equal(sim.handOffset, null);
  send(145, { mode: 'hand', hand_mm: moved, clutch: true, suction: true, jog: { ...origin, r: 1 } }, false);
  stepQuestSimulation(sim, 245);
  assert.deepEqual(sim.pose, startPose);
  assert.equal(sim.suction, false);
  send(250, { mode: 'hand', hand_mm: moved }, true);
  assert.deepEqual(sim.handOffset, { x: 0, y: 0, z: 0 });
  assert.deepEqual(sim.pose, startPose);
});

test('Raw Hand follows normalized millimeters irrespective of left trigger state', () => {
  const sim = createQuestSimulation(0);
  const send = rawControls(sim);
  const hand = { ...origin, x: 150, y: 470, z: 600, calibrated: true };
  const frame = (time, pose, fields) => send(time, { mode: 'hand', hand_mm: pose, ...fields }, true);
  frame(0, hand);
  frame(10, hand, { clutch: true });
  frame(20, { ...hand, x: 150.4, r: 160 }, { clutch: true, suction: true, jog: { ...origin, r: -0.55 } });
  stepQuestSimulation(sim, 120);
  assert.ok(Math.abs(sim.pose.x - 0.4) < 1e-9);
  assert.deepEqual([sim.pose.y, sim.pose.z, sim.pose.r], [0, 0, -4.5]);
  assert.equal(sim.suction, true);
  frame(120, { ...hand, x: 220 }, { jog: { ...origin, r: 1 } });
  stepQuestSimulation(sim, 220);
  assert.ok(Math.abs(sim.pose.x - 8.4) < 1e-9);
  assert.ok(Math.abs(sim.pose.r - 2.7) < 1e-9);
  assert.equal(sim.suction, false);
  frame(220, { ...hand, x: 220 }, { clutch: true });
  stepQuestSimulation(sim, 320);
  assert.ok(Math.abs(sim.pose.x - 16.4) < 1e-9);
  frame(320, { ...hand, x: 221 }, { clutch: true, jog: { ...origin, r: 0.099 } });
  stepQuestSimulation(sim, 420);
  assert.ok(Math.abs(sim.pose.x - 24.4) < 1e-9);
  assert.ok(Math.abs(sim.pose.r - 2.7) < 1e-9);
});

test('An uncalibrated raw Hand frame pauses XYZ while the right stick still rotates R', () => {
  const sim = createQuestSimulation(0, 'firebase');
  sim.pose = { x: 110, y: 20, z: 50, r: 0 };
  const send = rawControls(sim);
  send(0, { mode: 'hand' }, true);
  assert.deepEqual(sim.handRobotOrigin, { x: 110, y: 20, z: 50 });
  send(10, { mode: 'hand', clutch: true, hand_mm: { ...origin, x: 200, calibrated: false }, jog: { ...origin, r: 1 } }, true);
  stepQuestSimulation(sim, 110);
  assert.equal(sim.handRobotOrigin, null);
  assert.deepEqual(sim.pose, { x: 110, y: 20, z: 50, r: 7.2 });
  send(110, { mode: 'hand', hand_mm: { ...origin, x: 850, calibrated: true } }, true);
  stepQuestSimulation(sim, 210);
  assert.deepEqual(sim.handOffset, { x: 0, y: 0, z: 0 });
  assert.deepEqual(sim.pose, { x: 110, y: 20, z: 50, r: 7.2 });
  send(210, { mode: 'hand', hand_mm: { ...origin, x: 851, calibrated: true } }, true);
  stepQuestSimulation(sim, 310);
  assert.equal(sim.pose.x, 111);
});

test('switching directly to Hand starts calibrated XYZ while suppressing accessories held across the change', () => {
  const sim = createQuestSimulation(0);
  const send = rawControls(sim);
  const active = { mode: 'hand', clutch: true, suction: true, home: true, jog: { ...origin, r: 1 } };
  send(0, {}, true);
  send(100, active, true);
  send(200, { ...active, hand_mm: { ...origin, x: 500, calibrated: true } }, true);
  stepQuestSimulation(sim, 300);
  assert.deepEqual(sim.pose, { ...origin, x: 8 });
  assert.equal(sim.suction, false);
  send(300, { mode: 'hand', jog: { ...origin, r: -1 } }, true);
  assert.equal(sim.suction, false);
  assert.equal(sim.returningHome, false);
  send(310, { mode: 'hand' }, true);
  send(320, { ...active, home: false }, true);
  stepQuestSimulation(sim, 420);
  assert.equal(sim.pose.r, 7.2);
  assert.equal(sim.suction, true);
});

test('Hand reanchors after feed loss even when the Quest restarts its sequence with a held left trigger', () => {
  const sim = createQuestSimulation(0, 'firebase');
  const frame = (seq, t, x, r = 1) => acceptQuestCommand(sim, command(seq, t, {
    mode: 'hand', clutch: true, suction: true, home: true,
    jog: { ...origin, r }, hand_mm: { ...origin, x, calibrated: true },
  }), t, 0, 'quest_sticks', true);
  assert.equal(frame(50, 100, -120), true);
  assert.equal(frame(51, 200, -118), true);
  stepQuestSimulation(sim, 300);
  assert.deepEqual(sim.pose, { ...origin, x: 2 });
  haltQuestSimulation(sim);
  assert.equal(frame(0, 100, 500), false);
  assert.equal(frame(0, 400, 500), true);
  stepQuestSimulation(sim, 500);
  assert.deepEqual(sim.pose, { ...origin, x: 2 });
  assert.equal(frame(1, 500, 501), true);
  stepQuestSimulation(sim, 600);
  assert.deepEqual(sim.pose, { ...origin, x: 3 });
  assert.equal(sim.suction, false);
  assert.equal(sim.returningHome, false);
});

test('a confirmed Jog suction can release at the Hand transition or on the next fresh trigger edge', () => {
  for (const heldAtEntry of [false, true]) {
    const sim = createQuestSimulation(0);
    const send = rawControls(sim);
    send(0, {}, true);
    send(5, { suction: true }, true);
    assert.equal(sim.suction, true);
    send(10, { mode: 'hand', clutch: true, suction: heldAtEntry }, true);
    assert.equal(sim.suction, heldAtEntry);
    send(15, { mode: 'hand', clutch: true }, true);
    assert.equal(sim.suction, false);
  }
});

test('Firebase Hand honors the workspace box and resets its reference on re-entry and feed expiry', () => {
  const sim = createQuestSimulation(0);
  const send = rawControls(sim);
  const frame = (time, x, clutch, r = 0) => send(time, { mode: 'hand', clutch, speed_pct: 80,
    hand_mm: { ...origin, x, calibrated: true }, jog: { ...origin, r } }, true);
  sim.pose.x = 368;
  frame(0, 200, false);
  frame(10, 200, true);
  for (let i = 1; i <= 6; i++) frame(10 + 100 * i, 300, true);
  assert.equal(sim.pose.x, 370);
  frame(700, -100, false);
  send(710, { mode: 'jog' }, true);
  frame(720, -100, false);
  frame(730, -100, true);
  frame(740, 200, true, 1);
  stepQuestSimulation(sim, 840);
  assert.equal(sim.pose.x, 370);
  assert.equal(sim.pose.r, 7.2);
  stepQuestSimulation(sim, 2300);
  assert.equal(sim.status, 'stale');
  const parked = { ...sim.pose };
  frame(2400, 350, true, 1);
  stepQuestSimulation(sim, 2500);
  assert.deepEqual(sim.pose, parked);
});

test('Normalized Firebase Hand offsets from the measured pose, including grip-open changes, and reanchors on tracking recovery', () => {
  const sim = createQuestSimulation(0, 'firebase');
  sim.pose = { x: 140, y: -70, z: 80, r: 3 };
  let seq = 0;
  const frame = (t, x, y, z, clutch, calibrated = true, r = 0) => {
    const control = command(++seq, t, { mode: 'hand', clutch, suction: false, jog: origin, speed_pct: 80, hand_mm: { x, y, z, r, calibrated } });
    assert.equal(acceptQuestCommand(sim, control, t, 0), true);
  };
  frame(0, 100, 200, -500, false);
  frame(100, 101, 199, -499, false);
  stepQuestSimulation(sim, 200);
  assert.deepEqual(sim.pose, { x: 140, y: -70, z: 80, r: 3 });
  assert.deepEqual(sim.handOffset, { x: 1, y: -1, z: 1 });
  frame(200, 101, 199, -499, true);
  stepQuestSimulation(sim, 300);
  assert.deepEqual(sim.pose, { x: 141, y: -71, z: 81, r: 3 });
  frame(300, 0, 0, 0, true, false);
  assert.equal(sim.handOffset, null);
  frame(400, 810, -620, 100, true);
  stepQuestSimulation(sim, 500);
  assert.deepEqual(sim.handOffset, { x: 0, y: 0, z: 0 });
  assert.deepEqual(sim.pose, { x: 141, y: -71, z: 81, r: 3 });
});

test('raw Hand follows from P13 at fixed 80% regardless of sender speed and caps Z at 200 mm', () => {
  for (const speed of [20, 40, 80]) {
    const sim = createQuestSimulation(0, 'firebase');
    sim.pose = { x: 225.7, y: 68.5, z: 131.12, r: 69.3 };
    const send = rawControls(sim);
    const frame = (time, z) => send(time, { mode: 'hand', speed_pct: speed, hand_mm: { ...origin, z, calibrated: true } }, true);
    frame(0, 200);
    frame(10, 230);
    stepQuestSimulation(sim, 110);
    assert.equal(sim.pose.z, 139.12);
    for (const time of [210, 310, 410]) stepQuestSimulation(sim, time);
    assert.equal(sim.pose.z, 161.12);
    frame(415, 400);
    for (let time = 515; time <= 1015; time += 100) stepQuestSimulation(sim, time);
    assert.equal(sim.pose.z, 200);
  }
});

test('raw Hand Home still uses the sender speed preset', () => {
  for (const speed of [20, 40]) {
    const sim = createQuestSimulation(0, 'firebase');
    sim.pose.x = 70;
    const send = rawControls(sim);
    send(0, { mode: 'hand', speed_pct: speed }, true);
    send(10, { mode: 'hand', speed_pct: speed, clutch: true, home: true }, true);
    stepQuestSimulation(sim, 110);
    assert.equal(sim.status, 'home');
    assert.equal(sim.pose.x, 70 - speed / 10);
  }
});

test('Firebase Hand clamps both ends of X/Y/Z in station coordinates and waits for Jog when starting outside', () => {
  for (const [axis, low, high] of [['x', -100, 370], ['y', -350, 350], ['z', -70, 200]]) {
    for (const [edge, sign] of [[low, -1], [high, 1]]) {
      const sim = createQuestSimulation(0);
      sim.pose[axis] = edge - sign;
      const send = rawControls(sim);
      send(0, { mode: 'hand' }, true);
      send(10, { mode: 'hand', clutch: true, speed_pct: 80, hand_mm: { ...origin, [axis]: sign * 400, calibrated: true } }, true);
      stepQuestSimulation(sim, 110);
      assert.equal(sim.pose[axis], edge);
    }
  }
  const sim = createQuestSimulation(0);
  sim.pose.z = 215;
  const send = rawControls(sim);
  send(0, { mode: 'hand' }, true);
  send(10, { mode: 'hand', clutch: true, hand_mm: { ...origin, z: -20, calibrated: true } }, true);
  stepQuestSimulation(sim, 110);
  assert.equal(sim.pose.z, 215);
  assert.equal(sim.status, 'outside');
  send(120, {}, true);
  send(130, { jog: { ...origin, z: -1 } }, true);
  for (let t = 230; t <= 430; t += 100) stepQuestSimulation(sim, t);
  assert.ok(sim.pose.z < 200);
  const parked = sim.pose.z;
  send(430, { mode: 'hand' }, true);
  send(440, { mode: 'hand', clutch: true, hand_mm: { ...origin, z: 1, calibrated: true }, speed_pct: 80 }, true);
  stepQuestSimulation(sim, 540);
  assert.equal(sim.pose.z, parked + 1);
});

test('Held trigger at start, reconnect, E-stop and the first neutral never act as valve edges', () => {
  const sim = createQuestSimulation(0);
  const send = rawControls(sim);
  send(0, { suction: true });
  assert.equal(sim.suction, false);
  send(10, {});
  send(20, { suction: true });
  haltQuestSimulation(sim);
  send(30, { suction: true });
  send(40, {});
  assert.equal(sim.suction, true); // Establishing neutral cannot release a held part.
  send(50, { suction: true });
  send(60, { estop: true });
  assert.equal(sim.status, 'estop');
  assert.equal(sim.suction, true); // E-stop never issues a release pulse.
  send(70, {});
  assert.equal(resetQuestEstop(sim, 70), true);
  send(80, {});
  assert.equal(sim.suction, true);
  send(90, { suction: true });
  send(100, {});
  assert.equal(sim.suction, false);
});

test('After neutral, raw stick deflection alone drives Jog until center or feed loss', () => {
  const sim = createQuestSimulation(0);
  const send = rawControls(sim);
  const forward = { ...origin, y: 1 };
  send(0, { jog: forward });
  stepQuestSimulation(sim, 100);
  assert.deepEqual(sim.pose, origin);
  send(101, {});
  send(110, { jog: forward, home: true, suction: true }); // Home needs Grip, the valve is independent.
  stepQuestSimulation(sim, 210);
  assert.equal(sim.clutch, false);
  assert.equal(sim.status, 'jog');
  assert.equal(sim.pose.y, 8);
  send(210, { jog: forward, home: true, suction: true, clutch: true });
  assert.equal(sim.status, 'jog');
  assert.equal(sim.suction, true);
  send(211, { jog: forward });
  assert.equal(sim.suction, false);
  stepQuestSimulation(sim, 311);
  assert.ok(sim.pose.y > 16); // Releasing Grip does not brake the deflected stick.
  send(311, { jog: { ...origin, y: -1 } });
  stepQuestSimulation(sim, 411);
  assert.ok(sim.pose.y < 9);
  send(411, {});
  const parked = { ...sim.pose };
  stepQuestSimulation(sim, 511);
  assert.equal(sim.status, 'idle');
  assert.deepEqual(sim.pose, parked);
  stepQuestSimulation(sim, 2000);
  send(2010, { jog: forward });
  stepQuestSimulation(sim, 2090);
  assert.deepEqual(sim.pose, parked);
  send(2100, {});
  send(2110, { jog: forward });
  stepQuestSimulation(sim, 2210);
  assert.ok(sim.pose.y > parked.y);
});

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
