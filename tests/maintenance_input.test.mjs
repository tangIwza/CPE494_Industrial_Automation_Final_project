import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToString } from 'react-dom/server';
import { isUrgentLocalInput, questFeedRequiresStop, useMaintenanceHardware } from '../src/useMaintenanceHardware.ts';

const zero = { x: 0, y: 0, z: 0, r: 0 };
const center = { mode: 'jog', clutch: true, home: false, estop: false, jog: zero };
const right = { ...center, jog: { ...zero, x: 1 } };
const left = { ...center, jog: { ...zero, x: -1 } };
const almostCenter = { ...center, jog: { ...zero, x: 0.08 } };

test('preview waits on transient Quest samples while E-stop and invalid tracking end the session', () => {
  const released = { ...center, clutch: false };
  for (const status of ['loading', 'empty', 'unavailable', 'stale', 'clock_ahead']) {
    for (const sample of [null, right, released]) {
      assert.equal(questFeedRequiresStop(status, sample), false);
    }
  }
  assert.equal(questFeedRequiresStop('ready', released), false);
  assert.equal(questFeedRequiresStop('ready', right), false);
  for (const status of ['untracked', 'invalid', 'unconfigured']) {
    assert.equal(questFeedRequiresStop(status, null), true);
  }
  for (const status of ['ready', 'stale']) {
    assert.equal(questFeedRequiresStop(status, { ...released, estop: true }), true);
  }
});

test('one Firebase Start orders both permit acknowledgements and Stop cancels an in-flight grant', async t => {
  t.after(() => { delete globalThis.document; });
  globalThis.document = { hidden: false };
  const posts = [];
  const ok = body => ({ ok: true, json: async () => body });
  let releasedAck;
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const args = JSON.parse(options.body);
    const path = url.split('/').pop();
    posts.push([path, args.held, args.seq]);
    if (path === 'arm') return ok({ session_id: 'firebase-owner' });
    assert.equal(args.session_id, 'firebase-owner');
    if (path === 'permit' && args.seq === 1) {
      return new Promise(resolve => { releasedAck = () => resolve(ok({ ok: true })); });
    }
    return ok({ ok: true });
  });
  let hardware;
  function Controller() {
    hardware = useMaintenanceHardware(true, true, 'firebase');
    return null;
  }
  renderToString(createElement(Controller));
  assert.deepEqual(posts, []);
  const arm = hardware.arm();
  await hardware.arm();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(posts, [['arm', undefined, undefined], ['permit', false, 1]]);
  releasedAck();
  await arm;
  assert.deepEqual(posts.at(-1), ['permit', true, 2]);
  hardware.disarm();
  assert.deepEqual(posts.slice(-2), [['permit', false, 3], ['disarm', undefined, undefined]]);

  posts.length = 0;
  const next = hardware.arm();
  await new Promise(resolve => setImmediate(resolve));
  hardware.disarm();
  releasedAck();
  await next;
  assert.deepEqual(posts, [['arm', undefined, undefined], ['permit', false, 1], ['disarm', undefined, undefined]]);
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
