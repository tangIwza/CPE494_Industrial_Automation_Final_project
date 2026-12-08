export const AXES = ['x', 'y', 'z', 'r'] as const;
export const LOCAL_SPEEDS = [40, 60, 80] as const;
export type Axes = Record<typeof AXES[number], number>;
export type PositionXYZ = Pick<Axes, 'x' | 'y' | 'z'>;
export type HandWorkspace = Readonly<Record<keyof PositionXYZ, readonly [number, number]>>;
const XYZ = ['x', 'y', 'z'] as const;
export const HAND_WORKSPACE = { x: [-100, 370], y: [-350, 350], z: [-70, 200] } as const;
export const QUEST_HAND_XYZ_SPEED = 80;
export function insideHandWorkspace(pose: PositionXYZ, workspace: HandWorkspace = HAND_WORKSPACE) {
  return XYZ.every(axis => pose[axis] >= workspace[axis][0] && pose[axis] <= workspace[axis][1]);
}

// Translation uses the length of the XYZ vector. R can set the speed on its own.
export function jogProfile({ x, y, z, r }: Axes) {
  const magnitude = Math.max(Math.hypot(x, y, z), Math.abs(r));
  const speedPct = magnitude < 0.1 - 1e-12 ? 0
    : Math.round(20 + (Math.min(1, magnitude) - 0.1) * 60 / 0.9 + 1e-12);
  return { magnitude, speedPct };
}

export interface QuestCommand {
  seq: number | null;
  timestamp_ms: number;
  mode: 'jog' | 'hand';
  clutch: boolean;
  estop: boolean;
  home: boolean;
  suction: boolean;
  speed_pct: number; // Hand and Home preset from the web or Quest.
  jog: Axes;
  hand_mm: Axes & { calibrated: boolean };
}

export type LocalQuestCommand = QuestCommand & { seq: number };

// Hand displacement from its grip anchor in the simulated workspace. R uses degrees.
export const QUEST_LIMITS: Readonly<Axes> = { x: 200, y: 200, z: 150, r: 180 };
const FULL_SPEED: Readonly<Axes> = { x: 100, y: 100, z: 100, r: 90 };
const HOME: Readonly<Axes> = { x: 0, y: 0, z: 0, r: 0 };
const FRESH_MS = 1500;
const FUTURE_TOLERANCE_MS = 250;

// The dashboard and backend run on the station PC. The backend measures age
// after its Firebase GET. Check the capture time again if delivery took longer.
export function questSampleAge(ageAtBackend: number, timestampMs: number, nowMs = Date.now()) {
  return Math.max(0, ageAtBackend, nowMs - timestampMs);
}

export interface QuestSimulation {
  source: 'local' | 'firebase';
  pose: Axes;
  seq: number | null;
  status: 'idle' | 'jog' | 'hand' | 'uncalibrated' | 'outside' | 'stale' | 'estop' | 'home';
  inputFormat?: 'quest_sticks';
  rawNeutralSeen: boolean;
  handControls: { wristReady: boolean; valveReady: boolean } | null;
  estopped: boolean;
  clutch: boolean;
  suction: boolean;
  command: QuestCommand | null;
  timestampMs: number;
  expiresAt: number;
  lastStep: number;
  handAnchor: { hand: Axes; pose: Axes } | null;
  handOrigin: PositionXYZ | null;
  handOffset: PositionXYZ | null;
  handRobotOrigin: PositionXYZ | null;
  wristOrigin: number;
  returningHome: boolean;
}

export function createQuestSimulation(nowMs = Date.now(), source: 'local' | 'firebase' = 'local'): QuestSimulation {
  return {
    source, pose: { ...HOME }, seq: null, status: 'idle', estopped: false, clutch: false, suction: false,
    command: null, timestampMs: -Infinity, expiresAt: 0, lastStep: nowMs,
    handAnchor: null, returningHome: false, rawNeutralSeen: false, handControls: null,
    handOrigin: null, handOffset: null, handRobotOrigin: null, wristOrigin: 0,
  };
}

export function haltQuestSimulation(sim: QuestSimulation): void {
  sim.command = null;
  sim.handAnchor = null;
  sim.returningHome = false;
  sim.clutch = false;
  sim.rawNeutralSeen = false;
  sim.handControls = null;
  sim.handOrigin = null;
  sim.handRobotOrigin = null;
  sim.handOffset = null;
  if (sim.inputFormat !== 'quest_sticks') sim.suction = false;
  sim.status = sim.estopped ? 'estop' : 'idle';
}

function updateFirebaseHand(sim: QuestSimulation, command: QuestCommand, enabled: boolean) {
  if (!enabled || command.mode !== 'hand' || !command.hand_mm.calibrated || sim.estopped || sim.returningHome) {
    sim.handOrigin = sim.handOffset = sim.handRobotOrigin = null;
    return;
  }
  const { x, y, z } = command.hand_mm;
  if (!sim.handOrigin) {
    sim.handOrigin = { x, y, z };
    sim.handRobotOrigin = { x: sim.pose.x, y: sim.pose.y, z: sim.pose.z };
  }
  sim.handOffset = { x: x - sim.handOrigin.x, y: y - sim.handOrigin.y, z: z - sim.handOrigin.z };
}

// Releasing the Quest emergency button alone does not rearm the simulator.
export function resetQuestEstop(sim: QuestSimulation, nowMs = Date.now()): boolean {
  if (!sim.estopped || !sim.command || sim.command.estop || sim.command.clutch || nowMs >= sim.expiresAt) return false;
  sim.estopped = false;
  haltQuestSimulation(sim);
  return true;
}

export function acceptQuestCommand(
  sim: QuestSimulation, command: QuestCommand, nowMs = Date.now(),
  ageMs = nowMs - command.timestamp_ms, inputFormat?: 'quest_sticks', questY?: boolean,
): boolean {
  stepQuestSimulation(sim, nowMs);
  if (!Number.isFinite(ageMs) || ageMs < -FUTURE_TOLERANCE_MS || ageMs >= FRESH_MS) return false;
  const raw = inputFormat === 'quest_sticks';
  if (command.timestamp_ms < sim.timestampMs || (raw && command.timestamp_ms === sim.timestampMs)) return false;
  if (!raw) {
    if (command.seq === null) return false;
    if (sim.seq !== null && command.seq <= sim.seq &&
        (sim.command || command.clutch || command.timestamp_ms === sim.timestampMs)) return false;
  }
  const rawHand = raw && command.mode === 'hand' && questY === true;

  const previous = sim.command;
  const heldJogVacuum = sim.inputFormat === 'quest_sticks' && previous?.mode === 'jog' && previous.suction && sim.suction;
  if (!previous) sim.wristOrigin = sim.pose.r;
  sim.seq = command.seq;
  sim.timestampMs = command.timestamp_ms;
  sim.expiresAt = nowMs + FRESH_MS - Math.max(0, ageMs);
  sim.command = { ...command, jog: { ...command.jog }, hand_mm: { ...command.hand_mm } };
  sim.estopped = sim.estopped || command.estop;
  if (sim.inputFormat !== inputFormat || (inputFormat === 'quest_sticks' && previous?.mode !== command.mode)) {
    sim.rawNeutralSeen = false;
    sim.handControls = null;
    sim.returningHome = false;
    sim.handAnchor = null;
    sim.handOrigin = sim.handOffset = sim.handRobotOrigin = null;
  }
  sim.inputFormat = inputFormat;
  if (inputFormat === 'quest_sticks') {
    if (questY !== true && command.mode === 'hand') {
      updateFirebaseHand(sim, command, false);
      sim.rawNeutralSeen = false;
      sim.handControls = null;
      sim.clutch = false;
      sim.handAnchor = null;
      sim.returningHome = false;
      sim.status = sim.estopped ? 'estop' : 'idle';
      return true;
    }
    const deflected = jogProfile(command.mode === 'hand' ? { ...HOME, r: command.jog.r } : command.jog).speedPct > 0;
    if (rawHand) {
      if (sim.estopped) {
        sim.handControls = null;
        sim.returningHome = false;
        sim.clutch = false;
        updateFirebaseHand(sim, command, false);
        sim.status = 'estop';
        return true;
      }
      const controls = sim.handControls;
      const valveReady = !!controls?.valveReady || heldJogVacuum;
      if (valveReady && previous && previous.suction !== command.suction) sim.suction = command.suction;
      sim.handControls = {
        wristReady: !!controls?.wristReady || !deflected,
        valveReady: valveReady || !command.suction,
      };
      sim.clutch = command.clutch;
      sim.returningHome = command.clutch && (sim.returningHome || (!!controls && command.home && !previous?.home));
      updateFirebaseHand(sim, command, true);
      sim.status = sim.returningHome ? 'home' : !insideHandWorkspace(sim.pose) ? 'outside' :
        command.hand_mm.calibrated ? 'hand' : 'uncalibrated';
      return true;
    }
    // Only a fresh trigger edge after neutral pulses the latching valve.
    // Releasing an old trigger to establish neutral must not drop a held part.
    if (!sim.estopped && sim.rawNeutralSeen && previous && previous.suction !== command.suction) {
      sim.suction = command.suction;
    }
    if (!sim.estopped && !command.clutch && !command.home && !command.suction && !deflected) {
      sim.rawNeutralSeen = true;
    }
    sim.clutch = !sim.estopped && sim.rawNeutralSeen && command.clutch;
    sim.returningHome = sim.clutch && (sim.returningHome || (command.home && !previous?.home));
    if (sim.estopped) sim.status = 'estop';
    else if (sim.returningHome) sim.status = 'home';
    else sim.status = sim.rawNeutralSeen && deflected ? 'jog' : 'idle';
    return true;
  }

  sim.rawNeutralSeen = false;
  sim.suction = !sim.estopped && command.suction;
  sim.clutch = !sim.estopped && command.clutch;
  if (!sim.clutch) {
    sim.status = sim.estopped ? 'estop' : 'idle';
    sim.handAnchor = null;
    sim.returningHome = false;
  } else if (sim.returningHome || command.home) {
    sim.returningHome = true;
    sim.status = 'home';
    sim.handAnchor = null;
  } else if (command.mode === 'jog') {
    sim.status = jogProfile(command.jog).speedPct > 0 ? 'jog' : 'idle';
    sim.handAnchor = null;
  } else if (!command.hand_mm.calibrated) {
    sim.status = 'uncalibrated';
    sim.handAnchor = null;
  } else {
    sim.status = 'hand';
    if (!sim.handAnchor || !previous?.clutch) {
      sim.handAnchor = { pose: { ...sim.pose }, hand: { ...command.hand_mm } };
    }
  }
  if (sim.source === 'firebase') {
    updateFirebaseHand(sim, command, true);
    if (command.mode === 'hand' && !sim.estopped && !sim.returningHome && !insideHandWorkspace(sim.pose)) sim.status = 'outside';
  }
  return true;
}

export function stepQuestSimulation(sim: QuestSimulation, nowMs = Date.now()): void {
  const elapsedMs = nowMs - sim.lastStep;
  sim.lastStep = nowMs;
  const command = sim.command;
  if (!command) return;
  if (nowMs >= sim.expiresAt || elapsedMs < 0) {
    haltQuestSimulation(sim);
    if (!sim.estopped) sim.status = 'stale';
    return;
  }
  if (sim.estopped || (!sim.clutch && sim.inputFormat !== 'quest_sticks')) return;

  // A delayed background frame must not make up missed travel in a single jump.
  const seconds = Math.min(elapsedMs, 100) / 1000;
  if (sim.status === 'jog') {
    const { magnitude, speedPct } = jogProfile(command.jog);
    if (!speedPct) return;
    for (const axis of AXES) {
      const direction = command.jog[axis] / magnitude;
      sim.pose[axis] += FULL_SPEED[axis] * (speedPct / 100) * seconds * direction;
    }
    sim.wristOrigin = sim.pose.r;
    return;
  }
  const raw = sim.inputFormat === 'quest_sticks';
  if ((raw || sim.source === 'firebase') && command.mode === 'hand' && !sim.returningHome) {
    if (!insideHandWorkspace(sim.pose)) return;
    if (raw && sim.handControls?.wristReady) {
      const { r } = command.jog;
      const speed = jogProfile({ ...HOME, r }).speedPct;
      sim.pose.r += Math.sign(r) * FULL_SPEED.r * speed / 100 * seconds;
    }
    const origin = sim.handRobotOrigin, offset = sim.handOffset;
    if ((raw || sim.clutch) && origin && offset && insideHandWorkspace(origin)) {
      const delta = XYZ.map(axis => {
        const [min, max] = HAND_WORKSPACE[axis];
        return Math.max(min, Math.min(max, origin[axis] + offset[axis])) - sim.pose[axis];
      });
      let deltaR = 0;
      if (!raw && sim.handAnchor) {
        const desiredR = sim.handAnchor.pose.r + command.hand_mm.r - sim.handAnchor.hand.r;
        deltaR = Math.max(sim.wristOrigin - 30, Math.min(sim.wristOrigin + 30, desiredR)) - sim.pose.r;
      }
      // Raw Quest Hand sends the full XYZ goal to the controller at the fixed speed.
      // Simulate that move at the simulator's nominal linear speed.
      const travel = seconds * (raw ? FULL_SPEED.x * QUEST_HAND_XYZ_SPEED / 100 : command.speed_pct / 4);
      const ratio = Math.min(1, travel / (Math.max(Math.hypot(...delta), Math.abs(deltaR)) || 1));
      XYZ.forEach((axis, index) => { sim.pose[axis] += delta[index] * ratio; });
      sim.pose.r += deltaR * ratio;
    }
    return;
  }
  for (const axis of AXES) {
    const travel = FULL_SPEED[axis] * (command.speed_pct / 100) * seconds;
    let delta: number;
    if (sim.status === 'home') {
      delta = -sim.pose[axis];
    } else if (sim.status === 'hand' && sim.handAnchor) {
      const offset = command.hand_mm[axis] - sim.handAnchor.hand[axis];
      const target = sim.handAnchor.pose[axis] + Math.max(-QUEST_LIMITS[axis], Math.min(QUEST_LIMITS[axis], offset));
      delta = target - sim.pose[axis];
    } else {
      return;
    }
    sim.pose[axis] += Math.max(-travel, Math.min(travel, delta));
  }
  if (sim.returningHome && AXES.every(axis => sim.pose[axis] === 0)) {
    sim.wristOrigin = sim.pose.r;
    sim.returningHome = false;
  }
}
