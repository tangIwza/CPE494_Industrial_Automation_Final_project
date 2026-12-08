import { useCallback, useEffect, useRef, useState, type PointerEvent } from 'react';
import { Cloud, Crosshair, Gamepad2, Hand, Home, Octagon, RotateCcw } from 'lucide-react';
import { firebaseHandFeedback, useMaintenanceHardware } from './useMaintenanceHardware';
import { feedLabels, handCoordinates, initialFeed, presentQuestFeed, readQuestFeed } from './maintenanceFeed';
import type { StationState } from './types';
import {
  AXES, HAND_WORKSPACE, LOCAL_SPEEDS, QUEST_HAND_XYZ_SPEED, QUEST_LIMITS, acceptQuestCommand, createQuestSimulation, haltQuestSimulation, insideHandWorkspace, jogProfile,
  resetQuestEstop, stepQuestSimulation, type Axes, type LocalQuestCommand,
} from './questSimulation';

type Source = 'local' | 'firebase';
type Simulation = ReturnType<typeof createQuestSimulation>;
const motionLabels: Record<Simulation['status'], string> = {
  idle: 'หยุดอยู่', jog: 'กำลัง Jog', hand: 'กำลังตามมือ', uncalibrated: 'รอปรับเทียบมือ',
  home: 'กำลังกลับ Home', estop: 'หยุดฉุกเฉิน', stale: 'หยุดรอคำสั่งใหม่', outside: 'พักการตามมือ · นอกขอบเขต Hand',
};
const neutral: Axes = { x: 0, y: 0, z: 0, r: 0 };
const initialCommand: LocalQuestCommand = {
  seq: 0, timestamp_ms: 0, mode: 'jog', clutch: false, estop: false, home: false, suction: false,
  speed_pct: LOCAL_SPEEDS[0], jog: neutral, hand_mm: { ...neutral, calibrated: false },
};
const card = 'min-w-0 rounded-xl border border-gray-200 bg-white p-4 shadow-sm sm:p-5';
const button = 'inline-flex min-h-10 items-center justify-center gap-2 rounded-lg border px-3 py-2 text-sm font-semibold disabled:opacity-50';
const choice = (selected: boolean) => selected ? 'border-blue-900 bg-blue-900 text-white' : 'border-slate-200 bg-white text-slate-700 hover:bg-slate-50';
const axisNames: Record<keyof Axes, string> = { x: 'ซ้าย / ขวา', y: 'หลัง / หน้า', z: 'ล่าง / บน', r: 'หมุนหัว' };

function readView(sim: Simulation) {
  return { pose: { ...sim.pose }, status: sim.status, clutch: sim.clutch, suction: sim.suction, estopped: sim.estopped,
    handOffset: sim.handOffset, handRobotOrigin: sim.handRobotOrigin };
}

type JogControls = {
  disabled: boolean;
  active: boolean;
  toggle: (axes: Axes) => void;
};

function JogPad({ axes, available, disabled, active, toggle, start, move, cancel }: JogControls & {
  axes: Axes; available: boolean; start: (axes: Axes) => boolean; move: (axes: Axes) => void; cancel: () => void;
}) {
  const drag = useRef<{ id: number; x: number; y: number; moved: boolean; ownsPad: boolean; tapToStop: boolean } | null>(null);
  const handledPointer = useRef(false);
  useEffect(() => {
    const forget = () => { drag.current = null; handledPointer.current = false; };
    const visibility = () => { if (document.hidden) forget(); };
    if (disabled) forget();
    window.addEventListener('blur', forget);
    document.addEventListener('visibilitychange', visibility);
    return () => {
      window.removeEventListener('blur', forget);
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [disabled]);
  function direction(e: PointerEvent<HTMLButtonElement>): Axes {
    const bounds = e.currentTarget.getBoundingClientRect();
    const x = (e.clientX - bounds.left) * 2 / bounds.width - 1;
    const y = 1 - (e.clientY - bounds.top) * 2 / bounds.height;
    const scale = Math.max(1, Math.hypot(x, y));
    return { x: x / scale, y: y / scale, z: 0, r: 0 };
  }
  function cancelGesture(e: PointerEvent<HTMLButtonElement>) {
    if (drag.current?.id !== e.pointerId) return;
    if (drag.current.ownsPad) cancel();
    drag.current = null;
  }
  return <div className="flex flex-col items-center gap-2">
    <button type="button" aria-label="ก้านจอย X / Y" aria-pressed={active} disabled={disabled} className={`relative aspect-square w-32 touch-none select-none overflow-hidden rounded-full border sm:w-36 ${active ? 'border-blue-800 bg-blue-100' : 'border-slate-300 bg-slate-50'} ${disabled ? '' : 'cursor-crosshair'}`}
      onPointerDown={e => {
        if (disabled || e.button !== 0 || !e.isPrimary || drag.current) return;
        handledPointer.current = false;
        e.currentTarget.setPointerCapture(e.pointerId);
        drag.current = { id: e.pointerId, x: e.clientX, y: e.clientY, moved: false,
          ownsPad: active || start(direction(e)), tapToStop: active };
      }} onPointerMove={e => {
        const gesture = drag.current;
        if (!gesture || gesture.id !== e.pointerId || disabled) return;
        if (Math.hypot(e.clientX - gesture.x, e.clientY - gesture.y) > 5) gesture.moved = true;
        if (!gesture.moved) return;
        const point = direction(e);
        if (gesture.ownsPad) move(point);
        else gesture.ownsPad = start(point);
      }} onPointerUp={e => {
        const gesture = drag.current;
        if (!gesture || gesture.id !== e.pointerId) return;
        drag.current = null;
        handledPointer.current = true;
        if (gesture.tapToStop && !gesture.moved) cancel();
        else if (gesture.ownsPad && gesture.moved && !disabled) move(direction(e));
      }} onLostPointerCapture={cancelGesture} onPointerCancel={cancelGesture}
      onClick={e => {
        if (!handledPointer.current && e.detail === 0) toggle(axes);
        handledPointer.current = false;
      }}>
      <span className="absolute inset-x-0 top-1/2 border-t border-slate-300" /><span className="absolute inset-y-0 left-1/2 border-l border-slate-300" />
      <span className="absolute left-1/2 top-1 -translate-x-1/2 text-[10px] font-semibold text-slate-500">+Y</span>
      <span className="absolute right-1 top-1/2 -translate-y-1/2 text-[10px] font-semibold text-slate-500">+X</span>
      {available && <span className="absolute h-5 w-5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white bg-blue-700 shadow"
        style={{ left: `${50 + axes.x * 43}%`, top: `${50 - axes.y * 43}%` }} />}
    </button><span className="text-xs text-slate-500">ก้านจอย X / Y</span>
  </div>;
}

function JogStepButton({ axis, sign, disabled, active, toggle }: JogControls & { axis: keyof Axes; sign: 1 | -1 }) {
  const name = axis.toUpperCase() + (sign === 1 ? '+' : '−');
  const vector = { ...neutral, [axis]: sign };
  return <button type="button" disabled={disabled} aria-label={`เลื่อน ${name}`} aria-pressed={active}
    className={`${button} justify-center select-none ${choice(active)}`} onClick={() => toggle(vector)}>
    {name}
  </button>;
}

function Position({ pose }: { pose: Axes }) {
  // Keep equal X/Y scales and leave room around the marker at the plot edges.
  const distance = Math.max(Math.abs(pose.x), Math.abs(pose.y));
  const extent = Math.max(200, Math.ceil(distance / 90) * 100);
  return <>
    <div role="img" aria-label={`ตำแหน่งบนระนาบ XY: X ${pose.x.toFixed(1)} Y ${pose.y.toFixed(1)} มิลลิเมตร`}
      className="relative mx-auto aspect-square w-full max-w-60 overflow-hidden rounded-lg border border-slate-200 bg-slate-50"
      style={{ backgroundImage: 'linear-gradient(to right, #e2e8f0 1px, transparent 1px), linear-gradient(to bottom, #e2e8f0 1px, transparent 1px)', backgroundSize: '12.5% 12.5%' }}>
      <div className="absolute inset-x-0 top-1/2 border-t border-slate-400" /><div className="absolute inset-y-0 left-1/2 border-l border-slate-400" />
      <span className="absolute left-1/2 top-1 ml-1 text-[10px] font-semibold text-slate-500">+Y</span><span className="absolute right-1 top-1/2 mt-1 text-[10px] font-semibold text-slate-500">+X</span>
      <span className="absolute h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full bg-blue-700 ring-4 ring-blue-300/50"
        style={{ left: `${50 + 50 * pose.x / extent}%`, top: `${50 - 50 * pose.y / extent}%` }} />
      <span className="absolute bottom-1 left-2 text-[10px] text-slate-600">X/Y ±{extent} mm</span>
    </div>
    <dl className="mt-4 grid grid-cols-2 gap-2">{AXES.map(axis => <div key={axis} className="rounded-lg bg-slate-50 px-3 py-2">
      <dt className="text-xs font-bold uppercase text-slate-500">{axis} <span className="font-normal normal-case">{axis === 'r' ? '°' : 'mm'}</span></dt>
      <dd className="font-mono text-lg font-semibold tabular-nums" id={`quest-pose-${axis}`}>{pose[axis].toFixed(1)}</dd>
    </div>)}</dl>
  </>;
}

interface Props { station: StationState | null; online: boolean }

export default function Maintenance({ station, online }: Props) {
  const hardware = station?.mode === 'hardware';
  const [chosenSource, setSource] = useState<Source | null>(null);
  const source = chosenSource ?? (hardware ? 'firebase' : 'local');
  const [useReal, setUseReal] = useState(true);
  const real = hardware && useReal;
  const physical = useMaintenanceHardware(real, online, source);
  const { input: sendPhysical, disarm: disarmPhysical } = physical;
  const [sims] = useState(() => ({ local: createQuestSimulation(), firebase: createQuestSimulation(Date.now(), 'firebase') }));
  const sim = sims[source];
  const [view, setView] = useState(() => readView(sim));
  const [local, setLocal] = useState(initialCommand);
  const draft = useRef(initialCommand);
  const [feed, setFeed] = useState(initialFeed);
  const [feedReceived, setFeedReceived] = useState(0);
  const isLocal = source === 'local';
  const feedAge = feed.age_ms === null ? null : feed.age_ms + Math.max(0, performance.now() - feedReceived);
  const displayedStatus = feed.status === 'ready' && feedAge !== null && feedAge >= (feed.max_age_ms ?? 0) ? 'stale' : feed.status;
  const command = isLocal ? local : displayedStatus === 'ready' ? feed.control : null;
  const mode = isLocal ? local.mode : feed.panel?.mode;
  const hand = mode === 'hand';
  const values = (hand ? command?.hand_mm : command?.jog) ?? neutral;
  const jogSpeed = jogProfile(command?.jog ?? neutral).speedPct;
  const rawFrame = feed.input_format === 'quest_sticks';
  const clockAllowance = feed.clock_allowance_ms ?? (real ? physical.state?.clock_allowance_ms : undefined);
  const rawQuest = !isLocal && feed.panel?.raw === true;
  const rawJog = rawQuest && mode === 'jog';
  const firebaseHand = !isLocal && hand;
  const rawHand = rawQuest && hand;
  const gateLabel = firebaseHand ? 'clutch' : 'Grip';
  const currentGate = physical.state?.active && (!firebaseHand || (physical.state.source === 'firebase' && physical.state.accepted_mode === 'hand'))
    ? physical.state.accepted_clutch : null;
  const homeRequested = !!command?.home && (!rawQuest || command.clutch);
  const requestedJogSpeed = command && (rawJog || command.clutch) && !command.estop && !homeRequested ? jogSpeed : 0;
  const centeringJog = physical.state?.centering_jog === true && ['ready', 'releasing'].includes(physical.state.phase);
  const hardwareReady = online && physical.armed && physical.state?.active === true &&
    ((['ready', 'moving'].includes(physical.state.phase) && physical.state.neutral_seen === true &&
      physical.state.accepted_mode === local.mode) || (centeringJog && local.mode === 'jog' && local.clutch));
  const disabled = !isLocal || (real ? !hardwareReady : view.estopped);
  const gripping = real ? physical.armed && local.clutch : view.clutch;
  const selection = useRef<string | null>(null);
  const sliderGesture = useRef<{ id: number; cancelled: boolean } | null>(null);
  const direct = selection.current !== null && selection.current !== 'grip';
  const gripSelected = gripping && selection.current === 'grip';

  const sendLocal = useCallback((changes: Partial<LocalQuestCommand>) => {
    const now = Date.now();
    const next = { ...draft.current, ...changes, seq: draft.current.seq + 1, timestamp_ms: now };
    draft.current = next;
    if (real) sendPhysical(next.clutch ? next : { ...next, jog: neutral, home: false });
    else acceptQuestCommand(sims.local, next, now);
    setLocal(next);
    setView(readView(sims.local));
  }, [real, sendPhysical, sims]);

  const releaseGrip = useCallback(() => {
    if (sliderGesture.current) sliderGesture.current.cancelled = true;
    selection.current = null;
    if (draft.current.clutch || draft.current.home || AXES.some(axis => draft.current.jog[axis] !== 0)) {
      sendLocal({ clutch: false, home: false, jog: neutral });
    }
  }, [sendLocal]);

  const startMotion = useCallback((id: string, axes?: Axes) => {
    if (disabled || document.hidden || draft.current.home || (axes && draft.current.mode !== 'jog')) return false;
    if (axes && selection.current === null && jogProfile(axes).speedPct === 0) {
      sendLocal({ clutch: false, jog: axes });
      return false;
    }
    selection.current = id;
    sendLocal({ clutch: true, home: false, ...(axes && { jog: axes }) });
    return true;
  }, [disabled, sendLocal]);

  const toggleMotion = useCallback((id: string, axes?: Axes) => {
    if (selection.current === id || (selection.current !== null && (id === 'grip' || draft.current.home))) {
      releaseGrip();
    } else {
      startMotion(id, axes);
    }
  }, [releaseGrip, startMotion]);

  useEffect(() => {
    if (real && isLocal && physical.armed) sendLocal({ clutch: false, home: false, jog: neutral });
  }, [real, isLocal, physical.armed, sendLocal]);

  useEffect(() => {
    if (disabled) releaseGrip();
  }, [disabled, releaseGrip]);

  useEffect(() => {
    setView(readView(sim));
    const heartbeat = isLocal ? window.setInterval(() => {
      if (!document.hidden) sendLocal({});
    }, real ? 160 : 240) : undefined;
    let frame: number;
    function animate() {
      if (!document.hidden) {
        const previous = sim.status;
        stepQuestSimulation(sim);
        if (previous !== sim.status || sim.status === 'jog' || sim.status === 'hand' || sim.status === 'home') {
          setView(readView(sim));
        }
      }
      frame = window.requestAnimationFrame(animate);
    }
    if (!real) frame = window.requestAnimationFrame(animate);
    return () => {
      window.clearInterval(heartbeat);
      if (!real) window.cancelAnimationFrame(frame);
      haltQuestSimulation(sim);
    };
  }, [isLocal, real, sendLocal, sim]);

  useEffect(() => {
    function keydown(e: KeyboardEvent) {
      if (disabled || e.code !== 'Space' || e.altKey || e.ctrlKey || e.metaKey) return;
      const target = e.target as HTMLElement;
      if (target.isContentEditable || target.closest('textarea, select, a, input:not([type=range]), button')) return;
      e.preventDefault();
      if (!e.repeat) toggleMotion('grip');
    }
    function visibility() { if (document.hidden) releaseGrip(); }
    window.addEventListener('keydown', keydown);
    window.addEventListener('blur', releaseGrip);
    document.addEventListener('visibilitychange', visibility);
    return () => {
      window.removeEventListener('keydown', keydown);
      window.removeEventListener('blur', releaseGrip); document.removeEventListener('visibilitychange', visibility);
    };
  }, [disabled, releaseGrip, toggleMotion]);

  useEffect(() => {
    if (isLocal) return;
    let mounted = true;
    let timer: number;
    let expiryTimer: number;
    let request: AbortController | null = null;
    async function poll() {
      if (!mounted || document.hidden || request) return;
      const controller = new AbortController();
      request = controller;
      const timeout = window.setTimeout(() => controller.abort(), 3200);
      try {
        const res = await fetch('/api/maintenance/control' + (real ? '?physical=true' : ''), { cache: 'no-store', signal: controller.signal });
        if (!res.ok) throw new Error();
        const data: unknown = await res.json();
        if (!mounted || document.hidden || controller.signal.aborted) return;
        const now = Date.now();
        const current = readQuestFeed(data, now);
        if (!real && current.control && current.age_ms !== null) {
          acceptQuestCommand(sim, current.control, now, current.age_ms, current.input_format, current.quest_y);
        } else {
          haltQuestSimulation(sim);
        }
        if (!real) setView(readView(sim));
        window.clearTimeout(expiryTimer);
        setFeed(previous => presentQuestFeed(previous, current)); setFeedReceived(performance.now());
        if (current.control && current.max_age_ms !== undefined && current.age_ms !== null) {
          expiryTimer = window.setTimeout(() => {
            setFeed(previous => previous.control === current.control ? { ...previous, status: 'stale', control: null } : previous);
          }, current.max_age_ms - current.age_ms);
        }
      } catch (error) {
        if (!mounted || document.hidden) return;
        haltQuestSimulation(sim);
        if (!real) setView(readView(sim));
        const status = error instanceof SyntaxError ? 'invalid' : 'unavailable';
        setFeed(previous => presentQuestFeed(previous, { status, control: null, age_ms: null }));
      } finally {
        window.clearTimeout(timeout); request = null;
        if (mounted && !document.hidden) timer = window.setTimeout(poll, 250);
      }
    }
    function visibility() {
      window.clearTimeout(timer);
      if (document.hidden) {
        request?.abort();
        window.clearTimeout(expiryTimer);
        haltQuestSimulation(sim);
        if (!real) setView(readView(sim));
        setFeed(previous => presentQuestFeed(previous, initialFeed));
      }
      else void poll();
    }
    void poll();
    document.addEventListener('visibilitychange', visibility);
    return () => {
      mounted = false; request?.abort(); window.clearTimeout(timer); window.clearTimeout(expiryTimer);
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [isLocal, real, sim]);

  function neutralLocal(suction = false) {
    selection.current = null;
    const { mode, speed_pct, seq } = draft.current;
    const next = { ...initialCommand, mode, speed_pct, suction, seq: seq + 1, timestamp_ms: Date.now() };
    draft.current = next; setLocal(next);
  }
  function selectTarget(next: boolean) {
    if (real === next) return;
    releaseGrip(); disarmPhysical('', 'navigation'); neutralLocal(); haltQuestSimulation(sim);
    setFeed(previous => presentQuestFeed(previous, initialFeed)); setUseReal(next);
  }
  function startHardware() {
    neutralLocal(physical.state?.suction === true);
    void physical.arm();
  }
  function stopHardware() {
    disarmPhysical('ส่งคำสั่งหยุดการควบคุมแล้ว'); neutralLocal();
  }

  function switchSource(next: Source) {
    if (source === next) return;
    if (real) { releaseGrip(); disarmPhysical('', 'navigation'); neutralLocal(); }
    else if (isLocal) {
      releaseGrip();
      if (draft.current.suction) sendLocal({ suction: false });
    }
    haltQuestSimulation(sim);
    setView(readView(sims[next]));
    setFeed(previous => presentQuestFeed(previous, initialFeed));
    setSource(next);
  }
  function resetStop() {
    if (isLocal) sendLocal({ estop: false, clutch: false, home: false, suction: false });
    resetQuestEstop(sim);
    setView(readView(sim));
  }
  const jogSpeedLabel = isLocal ? 'ความเร็ว Jog ที่สั่ง' : 'ความเร็ว Jog จากจอย Quest';
  const configHeld = station?.config_pause === 'paused' || station?.config_pause === 'pending';
  const stationStopped = station?.phase === 'stopped' || station?.phase === 'fault';
  const ordersStopped = station?.automatic_orders && stationStopped;
  const stationFree = !configHeld && (station?.automatic_orders
    ? station.phase === 'idle' && !station.active && station.queue.length === 0 && !station.error
    : stationStopped);
  const lastSession = !!physical.state?.source && !physical.state.active && !physical.arming && !physical.armed;
  const lastReason = lastSession ? physical.state?.error || physical.state?.message : null;
  const valvePulse = physical.state?.suction == null ? 'ยังไม่มีผลยืนยัน' : physical.state.suction ? 'DO9 · ดูด' : 'DO10 · ปล่อย';
  const valveStatus = <span>{lastSession ? 'พัลส์หัวดูดที่ MG400 ยืนยันในเซสชันก่อน' : 'พัลส์หัวดูดล่าสุดที่ MG400 ยืนยัน'} <b>{valvePulse}</b></span>;
  const canArm = online && stationFree && !physical.arming && !physical.armed && !physical.state?.active;
  const questActive = physical.state?.active && physical.state.owner === 'quest';
  const firebaseHardware = physical.state?.active && physical.state.source === 'firebase' ? physical.state : null;
  const handOffset = real ? firebaseHardware?.hand_offset : view.handOffset;
  const measuredOrigin = firebaseHardware?.hand_robot_origin;
  const handRobotOrigin = real ? measuredOrigin && { x: measuredOrigin[0], y: measuredOrigin[1], z: measuredOrigin[2] } : view.handRobotOrigin;
  const robotPose = physical.state?.pose;
  const handPose = real ? (robotPose ? { x: robotPose[0], y: robotPose[1], z: robotPose[2] } : null) : view.pose;
  const handFeedback = real && firebaseHand ? firebaseHandFeedback(physical.state, displayedStatus, command, rawQuest) : null;
  const handWorkspace = (real && physical.state?.hand_workspace) || HAND_WORKSPACE;
  const handSpeed = real ? physical.state?.quest_hand_speed_pct ?? QUEST_HAND_XYZ_SPEED : QUEST_HAND_XYZ_SPEED;
  const waitingForQuest = real && rawFrame && displayedStatus === 'stale'
    ? 'อ่าน Firebase ได้ แต่คำสั่งจอยหมดอายุ · รอเฟรมใหม่จาก Quest เพื่อเข้า Maintenance'
    : 'รอสัญญาณเข้า Maintenance จากจอย Quest';
  const questStatus = questActive ? physical.state?.message || 'เปิดเซสชันแล้ว' :
    physical.state?.quest_message || physical.state?.error || (physical.state?.active ? 'MG400 อยู่ในการควบคุมจากหน้าเว็บ' : waitingForQuest);
  const settingsDisabled = disabled && !(real && isLocal && canArm && !physical.armed);
  return <div className="space-y-4" onKeyDown={e => {
    if (e.repeat && (e.key === 'Enter' || e.key === ' ') && (e.target as HTMLElement).closest('button')) e.preventDefault();
  }}>
    <section className={`${card} flex flex-wrap items-center justify-between gap-4`} aria-label="แหล่งคำสั่ง">
      <div><h2 className="text-base font-bold">จอย Meta Quest 3</h2><p className="mt-1 text-sm text-slate-600">เลือกจอยบนเว็บหรือรับคำสั่งจาก Quest ผ่าน Firebase</p></div>
      <div className="flex flex-wrap gap-2">
        <button type="button" className={`${button} ${choice(isLocal)}`} aria-pressed={isLocal} onClick={() => switchSource('local')}><Gamepad2 size={16} /> {real ? 'จอยบนเว็บ' : 'จอยจำลอง'}</button>
        <button type="button" className={`${button} ${choice(!isLocal)}`} aria-pressed={!isLocal} onClick={() => switchSource('firebase')}><Cloud size={16} /> Firebase</button>
      </div>
    </section>
    <section id="maintenance-target" className={`${card} ${real ? 'border-amber-300' : ''}`} aria-label="เลือกหุ่นยนต์">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="font-bold">หุ่นยนต์ที่ควบคุม</h2>
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" className={`${button} ${choice(!real)}`} aria-pressed={!real} onClick={() => selectTarget(false)}>หุ่นจำลอง</button>
          {hardware ? <button type="button" aria-pressed={real} className={`${button} ${real ? 'border-amber-600 bg-amber-100 text-amber-900' : choice(false)}`} onClick={() => selectTarget(true)}>MG400 จริง</button>
            : ['8013', '5174'].includes(location.port) && <a className="p-2 text-sm font-semibold text-blue-800 underline" href={`${location.protocol}//${location.hostname}:8014/#maintenance`}>เปิดสถานี MG400 จริง</a>}
        </div>
      </div>
      {!real && rawQuest && <p className="mt-4 text-sm text-slate-700">{hand
        ? 'หากต้องการทดสอบ Hand เฉพาะหุ่นจำลอง ให้ปิด backend ของสถานีจริงก่อนเปิด Y บนแว่น'
        : 'หากต้องการทดสอบ Jog เฉพาะหุ่นจำลอง ให้ตั้ง Y ซ้ายเป็นปิด เพราะสถานี MG400 รับค่า Y จากแว่นผ่าน Firebase โดยตรง'}</p>}
      {real && (configHeld || ordersStopped) && <p role="status" className="mt-4 rounded-lg bg-amber-50 p-3 text-sm text-amber-900">
        {configHeld ? 'พักสถานีเพื่อตั้งค่าอยู่' : 'หยุดสถานีอยู่'} · <a href="#setup" className="font-bold underline">กลับไปรับออเดอร์ที่หน้าตั้งค่าสถานี</a> เพื่อเปิดใช้ Maintenance อีกครั้ง
      </p>}
      {real && !isLocal && !configHeld && !ordersStopped && <div className="mt-4 space-y-2 border-t border-amber-100 pt-4">
        <p className="text-sm text-slate-700">เมื่อออเดอร์ล่าสุดเป็น <b>finish</b> และคิวว่าง {rawHand ? 'กด Y บนจอยซ้ายเพื่อเปิด Maintenance เมื่อแว่นส่งโหมด Hand ให้ขยับมือขวาจากจุดเริ่มเพื่อเลื่อนแขน' :
          <>วางก้านทั้งสองตรงกลาง {firebaseHand ? 'ปิด clutch และปล่อยคำสั่งดูด' : 'ปล่อย Grip ซ้ายและไกขวา'} แล้วกด <b>Y บนจอยซ้าย</b> เพื่อเปิด Maintenance</>} กด Y อีกครั้งเพื่อออก</p>
        <p className="text-sm font-semibold text-slate-700" role="status">{questActive && 'Quest ควบคุม MG400 · '}{physical.message || questStatus}</p>
        {questActive && <button type="button" className={`${button} border-red-300 bg-red-50 text-red-700`} onClick={() => void physical.stopQuest()}><Octagon size={16} /> หยุดการควบคุมจาก Quest</button>}
      </div>}
      {real && isLocal && !configHeld && !ordersStopped && <div className="mt-4 space-y-3 border-t border-amber-100 pt-4">
        <p className="text-sm text-slate-700">เมื่อจอยพร้อม ลากวงจอยหรือเลื่อนแถบแกนเพื่อปรับทิศและความเร็ว Jog</p>
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" className={`${button} border-amber-600 bg-amber-100 text-amber-900`} disabled={!canArm} onClick={startHardware}>
            {physical.arming ? 'กำลังเปิดการควบคุม…' : 'เริ่มควบคุมหุ่นจริง'}
          </button>
          <button type="button" className={`${button} border-red-300 bg-red-50 text-red-700`} disabled={!physical.armed && !physical.arming} onClick={stopHardware}><Octagon size={16} /> หยุดการควบคุมหุ่นจริง</button>
        </div>
        <p className="text-sm text-slate-600" role="status">{physical.message || physical.state?.error || (centeringJog && 'เลื่อนจอยเข้ากลาง รอให้ MG400 ยืนยันการหยุด แล้วจึงเลือกทิศใหม่') ||
          (physical.armed && isLocal && hardwareReady && gripping && !hand && !local.home && jogSpeed === 0 ? 'จอยอยู่ในช่วงหยุด · เลื่อนออกถึง 0.10 เพื่อขยับต่อ' :
            physical.armed && isLocal && hardwareReady && !hand && physical.state?.phase === 'ready' && !gripping ? 'จอยพร้อม · ลากวงจอย เลื่อนแถบแกน หรือกดปุ่มทิศเพื่อเริ่ม' :
            physical.armed ? physical.state?.message || 'กำลังรอให้หุ่นพร้อม' : questActive ? 'Quest กำลังควบคุม MG400' : physical.state?.active ? 'หุ่นจริงกำลังรับคำสั่งจากหน้าจออื่น' : !stationFree ? 'รอให้สถานีว่างและคิวออเดอร์หมดก่อนใช้จอยบนเว็บ' : 'พร้อมรับการควบคุมจากจอยบนเว็บ')}</p>
      </div>}
    </section>
    {!isLocal && <section className={card} aria-label="สถานะ Firebase">
      <div className="flex flex-wrap items-center justify-between gap-3"><div><h2 className="font-bold">สัญญาณจาก Quest</h2><code className="text-xs text-slate-500">/maintenance/control.json</code></div>
        <p role="status" className="text-sm font-semibold">{feedLabels[displayedStatus]}{!command && mode && ` · โหมดล่าสุด ${hand ? 'Hand' : 'Jog'}`}</p></div>
      <div className="mt-3 flex flex-wrap gap-x-6 gap-y-1 text-sm text-slate-600"><span>seq <b>{feed.control?.seq ?? feed.seq ?? '—'}</b></span>
        {displayedStatus === 'clock_ahead' && typeof feed.clock_lead_ms === 'number' && Number.isFinite(feed.clock_lead_ms)
          ? <span>เวลาจอยนำหน้าสถานี <b>{feed.clock_lead_ms > 0 ? '+' : ''}{feed.clock_lead_ms} ms</b></span>
          : <span>อายุคำสั่ง <b>{feedAge === null ? '—' : `${(feedAge / 1000).toFixed(1)} s`}</b></span>}
        {real && Number.isFinite(feed.max_age_ms) && <span>แขนจริงรับคำสั่งอายุต่ำกว่า <b>{feed.max_age_ms} ms</b></span>}
        {rawFrame && Number.isFinite(clockAllowance) && <span>ค่าชดเชยเวลาจอยที่สถานี <b>{clockAllowance} ms</b></span>}
        {(rawFrame || rawQuest) && <span>คำขอ Maintenance จาก Y ซ้าย <b>{displayedStatus === 'ready' && typeof feed.quest_y === 'boolean' ? (feed.quest_y ? 'เปิด (true)' : 'ปิด (false)') : '—'}</b></span>}
        {mode && <>{rawHand ? <span>โหมดจาก Firebase <b>{command ? 'Hand' : '—'}</b></span> :
          <span>{gateLabel}{firebaseHand && ' จาก Firebase'} <b>{!command ? '—' : firebaseHand ? String(command.clutch) : command.clutch ? 'กำอยู่' : 'ปล่อย'}</b></span>}
          {rawQuest ? <span>ไกขวาจาก Quest <b>{!command ? '—' : command.suction ? 'กด' : 'ปล่อย'}</b></span>
            : <span>คำขอหัวดูดจาก Quest <b>{!command ? '—' : command.suction ? 'ดูด' : 'ปล่อย'}</b></span>}
          <span>Home <b>{!command ? '—' : command.home ? 'เปิด' : 'ปิด'}</b></span><span>E-stop <b>{!command ? '—' : command.estop ? 'เปิด' : 'ปิด'}</b></span></>}</div>
      {real && <div className="mt-3 text-sm text-slate-700">{valveStatus}</div>}
      {rawQuest && mode && <div className="mt-4 border-t border-slate-200 pt-3">
        <h3 className="text-sm font-semibold">ผังจอย Quest · โหมด {hand ? 'Hand' : 'Jog'} จากแว่น</h3>
        <dl className="mt-2 grid gap-x-6 gap-y-2 text-sm text-slate-700 sm:grid-cols-2">
          {hand ? <>
            <div><dt className="font-semibold">ตำแหน่งมือขวา</dt><dd>เมื่อเข้า Hand ระบบจำพิกัดแขนและค่า hand_mm แรกที่ปรับเทียบแล้ว แกน X, Y และ Z ของมือตรงกับแกนชื่อเดียวกันของแขน</dd></div>
            <div><dt className="font-semibold">สลับ Hand / Jog</dt><dd>เมื่อแว่นส่ง mode = hand ให้ขยับมือขวาจากจุดเริ่มเพื่อเลื่อน XYZ เมื่อแว่นส่ง mode = jog แขนกลับไปรับคำสั่งจากก้านจอย</dd></div>
            <div><dt className="font-semibold">ก้านขวา</dt><dd>ดันขวาเพื่อหมุน +R ดันซ้ายเพื่อหมุน −R คืนก้านตรงกลางเพื่อหยุดหมุน</dd></div>
          </> : <>
            <div><dt className="font-semibold">ก้านซ้าย</dt><dd>ขวา / ซ้าย → +X / −X · หน้า / หลัง → +Y / −Y</dd></div>
            <div><dt className="font-semibold">ก้านขวา</dt><dd>หน้า / หลัง → ยก / ลด Z · ขวา / ซ้าย → +R / −R</dd></div>
            <div><dt className="font-semibold">การ Jog</dt><dd>ดันก้านเพื่อขยับ คืนก้านทั้งสองตรงกลางเพื่อหยุด</dd></div>
          </>}
          <div><dt className="font-semibold">Trigger ขวา</dt><dd>กดไกเพื่อดูด (DO9) ถือไกไว้ขณะจับชิ้นงาน ปล่อยไกเพื่อวาง (DO10)</dd></div>
          <div><dt className="font-semibold">X ซ้าย</dt><dd>{hand ? 'กดขณะกดไกซ้ายค้างเพื่อกลับ' : 'กดขณะกำ Grip ซ้ายเพื่อกลับ'} {real ? 'Home ที่ P13' : 'จุดกำเนิดของตัวจำลอง'}</dd></div>
          <div><dt className="font-semibold">B ขวา</dt><dd>ส่ง E-stop ผ่านเครือข่าย{!hand && ' กดได้แม้ปล่อย Grip'}</dd></div>
        </dl>
      </div>}
    </section>}
    <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(18rem,2fr)]">
      <section className={`${card} space-y-5`} aria-label="คำสั่งจอย">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <fieldset><legend className="mb-2 text-xs font-bold text-slate-600">โหมดควบคุม</legend><div className="flex gap-1">
            {(['jog', 'hand'] as const).map(m => <button type="button" key={m} disabled={settingsDisabled} aria-pressed={mode === m} className={`${button} ${choice(mode === m)}`}
              onClick={() => { releaseGrip(); sendLocal({ mode: m, clutch: false, home: false, jog: neutral, hand_mm: { ...neutral, calibrated: false } }); }}>{m === 'jog' ? 'Jog' : 'Hand'}</button>)}</div></fieldset>
          {mode === 'jog' && !homeRequested ? <div>
            <span className="block text-xs font-bold text-slate-600">{jogSpeedLabel}</span>
            <output aria-label={jogSpeedLabel} className="font-mono text-2xl font-bold tabular-nums">{command ? `${requestedJogSpeed}%` : '—'}</output>
            <p className="text-xs text-slate-600">เอียง 0.10 ถึง 1.00 เพื่อปรับจาก 20% ถึง 80%</p>
          </div> : rawHand ? <dl className="flex flex-wrap gap-x-5 text-sm">
            <div><dt className="text-xs font-bold text-slate-600">ความเร็ว Hand XYZ</dt>
              <dd><output aria-label="ความเร็ว Hand XYZ" className="font-mono">{command ? `${handSpeed}%` : '—'}</output></dd></div>
            <div><dt className="text-xs font-bold text-slate-600">ความเร็ว Home</dt>
              <dd><output aria-label="ความเร็ว Home" className="font-mono">{command ? `${command.speed_pct}%` : '—'}</output></dd></div>
          </dl> : <fieldset><legend className="mb-2 text-xs font-bold text-slate-600">{homeRequested ? 'ความเร็ว Home' : 'ความเร็ว Hand / Home'}</legend><div className="flex gap-1">
            {isLocal ? LOCAL_SPEEDS.map(speed => <button type="button" key={speed} disabled={settingsDisabled} aria-pressed={command?.speed_pct === speed} className={`${button} ${choice(command?.speed_pct === speed)}`}
              onClick={() => sendLocal({ speed_pct: speed })}>{speed}%</button>) : <output className="font-mono">{command ? `${command.speed_pct}%` : '—'}</output>}</div></fieldset>}
        </div>
        {firebaseHand && <div className="rounded-xl border border-slate-200 p-3">
          <h3 className="text-sm font-semibold">ระยะมือจากจุดเริ่ม Hand</h3>
          {handFeedback && <div className="mt-2 border-l-2 border-amber-400 bg-amber-50 px-3 py-2 text-sm">
            <p role="status"><strong>MG400 จริง</strong> · {handFeedback.message}</p>
            <p className="mt-1 text-xs text-slate-700">
              เป้าหมาย XYZ จากมือ (มม.) <span className="font-mono tabular-nums">{handCoordinates(handFeedback.target)}</span>
              {handFeedback.limited.length > 0 && <> · จำกัดแกน {handFeedback.limited.join(', ')} ตามขอบเขต</>}
            </p>
          </div>}
          <p className="mt-1 text-sm">
            พิกัดแขนเมื่อเริ่มตามมือ (มม.) <span className="font-mono tabular-nums">{handCoordinates(displayedStatus === 'ready' ? handRobotOrigin : null)}</span>
          </p>
          <p className="mt-1 text-xs text-slate-600">เป้าหมาย XYZ เท่ากับพิกัดแขนเมื่อเริ่ม Hand บวกระยะมือ หากขาดการปรับเทียบ ระบบจะตั้งจุดเริ่มใหม่เมื่อได้ค่ามือที่พร้อมอีกครั้ง</p>
          <dl className="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-4">
            {(['x', 'y', 'z'] as const).map(axis => <div key={axis} className="rounded-lg bg-slate-50 p-2">
              <dt className="text-xs text-slate-600">{axis.toUpperCase()} (mm)</dt>
              <dd className="font-mono tabular-nums">{displayedStatus === 'ready' && handOffset ? handOffset[axis].toFixed(1) : '—'}</dd>
              <dd className="text-xs text-slate-600">hand_mm.{axis} {command?.hand_mm.calibrated ? command.hand_mm[axis].toFixed(1) : '—'}</dd>
            </div>)}
            <div className="rounded-lg bg-slate-50 p-2"><dt className="text-xs text-slate-600">{rawQuest ? 'ก้านขวา · R' : 'hand_mm.r (°)'}</dt>
              <dd className="font-mono tabular-nums">{command ? (rawQuest ? command.jog.r : command.hand_mm.r).toFixed(2) : '—'}</dd></div>
          </dl>
          <p className="mt-2 text-xs text-slate-600">ขอบเขตแขน (มม.) {(['x', 'y', 'z'] as const).map(axis => `${axis.toUpperCase()} ${handWorkspace[axis].join(' ถึง ')}`).join(' · ')}</p>
          {!real && <p role="status" className="mt-2 text-sm text-slate-700">{!command ? 'พัก XYZ ระหว่างรอเฟรม Quest ที่พร้อม' :
            handPose && !insideHandWorkspace(handPose) ? 'ตำแหน่งแขนอยู่นอกขอบเขต Hand ใช้ Jog กลับเข้าขอบเขตแล้วเข้า Hand ใหม่' :
            !command.hand_mm.calibrated ? 'พักการตามมือ XYZ · รอข้อมูลที่ปรับเทียบแล้วจาก Quest' : motionLabels[view.status]}</p>}
        </div>}
        {mode && !firebaseHand && <div className={`grid items-center gap-4 rounded-xl border border-slate-200 p-3 ${hand ? '' : 'sm:grid-cols-[auto_minmax(0,1fr)]'}`}>
          {!hand && <JogPad axes={values} available={!!command} disabled={disabled || !!local.home} active={selection.current === 'pad'}
            toggle={axes => toggleMotion('pad', { ...axes, z: 0, r: 0 })}
            start={axes => startMotion('pad', axes)} cancel={() => { if (selection.current === 'pad') releaseGrip(); }}
            move={axes => { if (!disabled && !document.hidden && selection.current === 'pad') sendLocal({ jog: axes }); }} />}
          <div className="space-y-3">{AXES.map(axis => {
            const limit = hand ? QUEST_LIMITS[axis] : 1;
            const label = `${axis.toUpperCase()} · ${axisNames[axis]}`;
            return <label key={axis} className="block"><span className="flex justify-between gap-2 text-xs"><span className="font-semibold">{label}</span>
              <span className="font-mono text-slate-600">{command ? values[axis].toFixed(hand ? 1 : 2) : '—'}{hand ? axis === 'r' ? '°' : ' mm' : ''}</span></span>
              <input aria-label={`${hand ? 'Hand' : 'Jog'} ${axis.toUpperCase()}`} type="range" min={-limit} max={limit} step={hand ? 1 : 0.01}
                disabled={disabled || direct || local.home} className={`block w-full touch-none accent-blue-800 ${command ? '' : 'invisible'}`} value={values[axis]}
                onPointerDown={e => { if (e.isPrimary && e.button === 0) sliderGesture.current = { id: e.pointerId, cancelled: false }; }}
                onPointerUp={e => { if (sliderGesture.current?.id === e.pointerId && !sliderGesture.current.cancelled) sliderGesture.current = null; }}
                onPointerCancel={e => { if (sliderGesture.current?.id === e.pointerId) releaseGrip(); }}
                onKeyDown={e => { if (!e.repeat) sliderGesture.current = null; }}
                onChange={e => {
                  if (disabled || document.hidden || sliderGesture.current?.cancelled || direct || draft.current.home) return;
                  const value = Number(e.target.value);
                  if (hand) sendLocal({ hand_mm: { ...draft.current.hand_mm, [axis]: value } });
                  else startMotion('grip', { ...draft.current.jog, [axis]: value });
                }} />
            </label>;
          })}</div>
          {hand && <label className="flex items-center gap-2 text-sm"><input type="checkbox" disabled={disabled} checked={command?.hand_mm.calibrated ?? false}
            onChange={e => sendLocal({ hand_mm: { ...draft.current.hand_mm, calibrated: e.target.checked } })} />ปรับเทียบตำแหน่งมือแล้ว</label>}
        </div>}
        {!hand && isLocal && <div className="grid max-w-md grid-cols-4 gap-2" role="group" aria-label="ปุ่มแกน กดเพื่อเริ่มและหยุด">
          {AXES.map(axis => ([-1, 1] as const).map(sign =>
            <JogStepButton key={axis + sign} axis={axis} sign={sign} disabled={disabled} active={selection.current === axis + sign}
              toggle={axes => toggleMotion(axis + sign, axes)} />))}
        </div>}
        {isLocal && <><p className="text-xs leading-relaxed text-slate-600">
          {hand ? 'ปรับเทียบมือ กด Grip เพื่อเริ่มตามมือ กดซ้ำเพื่อหยุด' : 'ลากจอยหรือเลื่อนแถบแกนเพื่อปรับความเร็ว ปล่อยเมาส์เพื่อคงทิศและความเร็ว คืนจอยเข้ากลางหรือกด Grip เพื่อหยุด ปุ่มแกนใช้ความเร็ว 80% กดปุ่มเดิมซ้ำเพื่อหยุด'}</p>
          <div className="flex flex-wrap gap-2">
            <button id="quest-grip" type="button" aria-pressed={gripSelected} disabled={disabled} className={`${button} select-none ${choice(gripSelected)}`}
              onClick={() => toggleMotion('grip')}><Hand size={16} /> {gripSelected ? 'หยุด Grip' : direct ? 'Grip · หยุดแกน' : 'เปิด Grip'}</button>
            <button type="button" disabled={disabled || !gripping || direct || centeringJog || (real && !physical.state?.home_pose)} className={`${button} ${choice(!!local.home)}`}
              onClick={() => { if (draft.current.home) releaseGrip(); else sendLocal({ home: true, jog: neutral }); }} aria-pressed={local.home}><Home size={16} /> {real ? 'กลับ Home (P13)' : 'กลับ Home'}</button>
            {!hand && !local.home && <label className="inline-flex items-center gap-1.5 text-xs text-slate-600">ความเร็ว Home
              <select className="rounded border border-gray-200 p-1.5 font-mono" value={local.speed_pct} disabled={settingsDisabled}
                onChange={e => sendLocal({ speed_pct: Number(e.target.value) })}>{LOCAL_SPEEDS.map(speed => <option key={speed} value={speed}>{speed}%</option>)}</select>
            </label>}
            <button type="button" disabled={disabled || direct || centeringJog || (real && !gripping)} className={`${button} ${choice(local.suction)}`} aria-pressed={local.suction}
              onClick={() => sendLocal({ suction: !draft.current.suction })}>ดูดสุญญากาศ</button>
            {!real && <button type="button" disabled={view.estopped} className={`${button} border-red-200 bg-red-50 text-red-700`}
              onClick={() => { releaseGrip(); sendLocal({ estop: true, clutch: false, home: false, suction: false }); }}><Octagon size={16} /> E-stop</button>}
          </div></>}
        {!real && view.estopped && <div className="space-y-2"><p className="text-sm text-red-700">{isLocal ? 'ปลด E-stop ก่อนใช้งานจอยอีกครั้ง' : `${rawHand ? 'ปล่อยไกซ้าย' : firebaseHand ? 'ส่ง clutch = false' : 'ปล่อย Grip'} และยกเลิก E-stop ที่จอย Quest ก่อนปลดสถานะในเครื่องจำลอง`}</p>
          <button type="button" className={`${button} border-red-200 text-red-700`} disabled={!isLocal && (displayedStatus !== 'ready' || !command || command.estop || command.clutch)} onClick={resetStop}><RotateCcw size={15} /> ปลด E-stop</button></div>}
      </section>
      {real ? <section className={card} aria-label="ตำแหน่งหุ่นจริง">
        <h2 className="mb-3 flex items-center gap-2 text-base font-bold"><Crosshair size={18} className="text-amber-700" /> {lastSession ? 'ตำแหน่ง MG400 เมื่อจบเซสชัน' : 'ตำแหน่ง MG400 จริง'}</h2>
        {lastSession && <div className="mb-3 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm">
          <p className="font-semibold">สิ้นสุดการควบคุมหุ่นจริง{lastReason ? ' · ' + lastReason : ''}</p>
          {isLocal && <button type="button" className="mt-1 text-blue-800 underline" onClick={() => document.getElementById('maintenance-target')?.scrollIntoView({ block: 'start' })}>ไปที่ปุ่มเริ่มควบคุมหุ่นจริง</button>}
        </div>}
        <div className="mb-3 flex flex-wrap gap-2 text-sm text-slate-600"><span>สถานะ <b>{physical.state?.phase ?? '—'}</b></span>
          {rawHand ? <span>โหมดที่ backend รับ <b>{firebaseHardware?.accepted_mode ?? '—'}</b></span> :
            <span>{gateLabel} ที่ backend <b>{currentGate == null ? '—' : firebaseHand ? String(currentGate) : currentGate ? 'เปิด' : 'ปิด'}</b></span>}
          {physical.state?.active && physical.state.accepted_mode === 'jog' && physical.state.jog_speed_pct != null &&
            <span>ความเร็ว Jog ที่ backend <b>{physical.state.jog_speed_pct}%</b></span>}
          {isLocal && valveStatus}
          <span>{lastSession ? 'คำสั่งเคลื่อนที่ในเซสชันล่าสุด' : firebaseHand ? 'คำสั่งเคลื่อนที่ในเซสชันนี้ (รวมทุกโหมด)' : 'คำสั่งเคลื่อนที่ที่ส่ง'} <b>{physical.state?.moves_sent ?? '—'}</b></span></div>
        {!isLocal && !handFeedback && physical.state?.active && physical.state.message &&
          (physical.state.phase === 'waiting_feed' || !physical.state.neutral_seen || (!rawJog && !physical.state.accepted_clutch)) &&
          <p className="mb-3 rounded-lg bg-amber-50 p-2 text-sm text-amber-900" role="status">{physical.state.message}</p>}
        <dl className="grid grid-cols-2 gap-2">{AXES.map((axis, i) => <div key={axis} className="rounded-lg bg-amber-50 p-3">
          <dt className="text-xs font-bold text-slate-600">{axis.toUpperCase()} {axis === 'r' ? '°' : 'mm'}</dt>
          <dd className="font-mono text-lg font-semibold">{physical.state?.pose?.[i]?.toFixed(1) ?? '—'}</dd>
        </div>)}</dl>
        {firebaseHand && firebaseHardware?.last_target && <p className="mt-2 text-sm text-slate-600">
          พิกัดล่าสุดที่ส่งให้ MG400 ในเซสชันนี้ <span className="font-mono tabular-nums">{AXES.map((axis, i) => `${axis.toUpperCase()} ${firebaseHardware.last_target![i].toFixed(1)}${axis === 'r' ? '°' : ' mm'}`).join(' · ')}</span>
        </p>}
        <p className="mt-3 text-sm text-slate-600">Home · P13 <b className="font-mono">{physical.state?.home_pose?.map(v => v.toFixed(1)).join(' / ') ?? 'ยังไม่มีพิกัด'}</b></p>
      </section> : <section className={card} aria-label="ตำแหน่งหุ่นจำลอง">
        <h2 className="mb-3 flex items-center gap-2 text-base font-bold"><Crosshair size={18} className="text-blue-700" /> ตำแหน่งหุ่นจำลอง</h2>
        <div className="mb-4 flex flex-wrap gap-2 text-xs font-semibold">
          <span role="status" className={`rounded-full px-2.5 py-1 ${view.estopped ? 'bg-red-100 text-red-800' : 'bg-blue-50 text-blue-800'}`}>{motionLabels[view.status]}</span>
          {!rawHand && <span className="rounded-full bg-slate-100 px-2.5 py-1">{gateLabel} {firebaseHand ? String(view.clutch) : view.clutch ? 'กำอยู่' : 'ปล่อย'}</span>}
          <span className={`rounded-full px-2.5 py-1 ${view.suction ? 'bg-emerald-100 text-emerald-800' : 'bg-slate-100'}`}>หัวดูดจำลอง {view.suction ? 'ดูด' : 'ปล่อย'}</span>
        </div>
        <Position pose={view.pose} />
      </section>}
    </div>
  </div>;
}
