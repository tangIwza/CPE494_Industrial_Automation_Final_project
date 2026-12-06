export const AXES = ['x', 'y', 'z', 'r'] as const;
export const LOCAL_SPEEDS = [40, 60, 80] as const;
export type Axes = Record<typeof AXES[number], number>;

// Translation uses the length of the XYZ vector. R can set the speed on its own.
export function jogProfile({ x, y, z, r }: Axes) {
  const magnitude = Math.max(Math.hypot(x, y, z), Math.abs(r));
  const speedPct = magnitude < 0.1 - 1e-12 ? 0
    : Math.round(20 + (Math.min(1, magnitude) - 0.1) * 60 / 0.9 + 1e-12);
  return { magnitude, speedPct };
}

export interface QuestCommand {
  seq: number;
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
  pose: Axes;
  seq: number | null;
  status: 'idle' | 'jog' | 'hand' | 'uncalibrated' | 'stale' | 'estop' | 'home';
  inputFormat?: 'quest_sticks';
  rawNeutralSeen: boolean;
  estopped: boolean;
  clutch: boolean;
  suction: boolean;
  command: QuestCommand | null;
  timestampMs: number;
  expiresAt: number;
  lastStep: number;
  handAnchor: { hand: Axes; pose: Axes } | null;
  returningHome: boolean;
}

export function createQuestSimulation(nowMs = Date.now()): QuestSimulation {
  return {
    pose: { ...HOME }, seq: null, status: 'idle', estopped: false, clutch: false, suction: false,
    command: null, timestampMs: -Infinity, expiresAt: 0, lastStep: nowMs,
    handAnchor: null, returningHome: false, rawNeutralSeen: false,
  };
}

export function haltQuestSimulation(sim: QuestSimulation): void {
  sim.command = null;
  sim.handAnchor = null;
  sim.returningHome = false;
  sim.clutch = false;
  sim.rawNeutralSeen = false;
  if (sim.inputFormat !== 'quest_sticks') sim.suction = false;
  sim.status = sim.estopped ? 'estop' : 'idle';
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
  ageMs = nowMs - command.timestamp_ms, inputFormat?: 'quest_sticks',
): boolean {
  stepQuestSimulation(sim, nowMs);
  if (!Number.isFinite(ageMs) || ageMs < -FUTURE_TOLERANCE_MS || ageMs >= FRESH_MS) return false;
  if (command.timestamp_ms < sim.timestampMs) return false;
  if (sim.seq !== null && command.seq <= sim.seq) {
    // Quest may restart its counter. Only a newer, released grip can begin a new stream.
    if (sim.command || command.clutch || command.timestamp_ms === sim.timestampMs) return false;
  }

  const previous = sim.command;
  sim.seq = command.seq;
  sim.timestampMs = command.timestamp_ms;
  sim.expiresAt = nowMs + FRESH_MS - Math.max(0, ageMs);
  sim.command = { ...command, jog: { ...command.jog }, hand_mm: { ...command.hand_mm } };
  sim.estopped = sim.estopped || command.estop;
  sim.inputFormat = inputFormat;
  if (inputFormat === 'quest_sticks') {
    const deflected = jogProfile(command.jog).speedPct > 0;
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
    sim.handAnchor = null;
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
  if (sim.estopped || (!sim.clutch && !(sim.inputFormat === 'quest_sticks' && sim.status === 'jog'))) return;

  // A delayed background frame must not make up missed travel in a single jump.
  const seconds = Math.min(elapsedMs, 100) / 1000;
  if (sim.status === 'jog') {
    const { magnitude, speedPct } = jogProfile(command.jog);
    if (!speedPct) return;
    for (const axis of AXES) {
      const direction = command.jog[axis] / magnitude;
      sim.pose[axis] += FULL_SPEED[axis] * (speedPct / 100) * seconds * direction;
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
    sim.returningHome = false;
  }
}
