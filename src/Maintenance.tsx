import { useCallback, useEffect, useRef, useState, type PointerEvent } from 'react';
import { Cloud, Crosshair, Gamepad2, Hand, Home, Octagon, RotateCcw } from 'lucide-react';
import { useMaintenanceHardware, type QuestFeedStatus } from './useMaintenanceHardware';
import {
  AXES, LOCAL_SPEEDS, QUEST_LIMITS, acceptQuestCommand, createQuestSimulation, haltQuestSimulation, jogProfile,
  questSampleAge, resetQuestEstop, stepQuestSimulation, type Axes, type QuestCommand,
} from './questSimulation';

type Source = 'local' | 'firebase';
type Simulation = ReturnType<typeof createQuestSimulation>;
type Feed = { status: QuestFeedStatus; control: QuestCommand | null; age_ms: number | null; max_age_ms?: number; input_format?: 'quest_sticks'; quest_y?: boolean };
const feedLabels: Record<QuestFeedStatus, string> = {
  loading: 'กำลังอ่าน Firebase', ready: 'รับคำสั่งแล้ว', empty: 'รอคำสั่งแรก', stale: 'คำสั่งหมดอายุ',
  unavailable: 'อ่าน Firebase ไม่สำเร็จ', unconfigured: 'ยังไม่ได้ตั้งค่า Firebase URL', invalid: 'คำสั่งผิดรูปแบบ',
  untracked: 'Quest ติดตามจอยไม่ครบทั้งสองข้าง',
  clock_ahead: 'เวลาที่ Quest ส่งมาเร็วกว่านาฬิกาสถานี · ซิงก์เวลาบนแว่นกับคอมสถานี',
};
const motionLabels: Record<Simulation['status'], string> = {
  idle: 'หยุดอยู่', jog: 'กำลัง Jog', hand: 'กำลังตามมือ', uncalibrated: 'รอปรับเทียบมือ',
  home: 'กำลังกลับ Home', estop: 'หยุดฉุกเฉิน', stale: 'หยุดรอคำสั่งใหม่',
};
const initialFeed: Feed = { status: 'loading', control: null, age_ms: null };
const neutral: Axes = { x: 0, y: 0, z: 0, r: 0 };
const initialCommand: QuestCommand = {
  seq: 0, timestamp_ms: 0, mode: 'jog', clutch: false, estop: false, home: false, suction: false,
  speed_pct: LOCAL_SPEEDS[0], jog: neutral, hand_mm: { ...neutral, calibrated: false },
};
const card = 'min-w-0 rounded-xl border border-gray-200 bg-white p-4 shadow-sm sm:p-5';
const button = 'inline-flex min-h-10 items-center justify-center gap-2 rounded-lg border px-3 py-2 text-sm font-semibold disabled:opacity-50';
const choice = (selected: boolean) => selected ? 'border-blue-900 bg-blue-900 text-white' : 'border-slate-200 bg-white text-slate-700 hover:bg-slate-50';
const axisNames: Record<keyof Axes, string> = { x: 'ซ้าย / ขวา', y: 'หลัง / หน้า', z: 'ล่าง / บน', r: 'หมุนหัว' };

function readView(sim: Simulation) {
  return { pose: { ...sim.pose }, status: sim.status, clutch: sim.clutch, suction: sim.suction, estopped: sim.estopped };
}

type JogControls = {
  disabled: boolean;
  active: boolean;
  toggle: (axes: Axes) => void;
};

function JogPad({ axes, disabled, active, toggle, start, move, cancel }: JogControls & {
  axes: Axes; start: (axes: Axes) => boolean; move: (axes: Axes) => void; cancel: () => void;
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
      <span className="absolute h-5 w-5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white bg-blue-700 shadow"
        style={{ left: `${50 + axes.x * 43}%`, top: `${50 - axes.y * 43}%` }} />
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

interface Props { hardware: boolean; stationPhase: string; online: boolean }

export default function Maintenance({ hardware, stationPhase, online }: Props) {
  const [chosenSource, setSource] = useState<Source | null>(null);
  const source = chosenSource ?? (hardware ? 'firebase' : 'local');
  const [useReal, setUseReal] = useState(true);
  const real = hardware && useReal;
  const physical = useMaintenanceHardware(real, online, source);
  const { input: sendPhysical, disarm: disarmPhysical } = physical;
  const [sims] = useState(() => ({ local: createQuestSimulation(), firebase: createQuestSimulation() }));
  const sim = sims[source];
  const [view, setView] = useState(() => readView(sim));
  const [local, setLocal] = useState(initialCommand);
  const draft = useRef(initialCommand);
  const [feed, setFeed] = useState<Feed>(initialFeed);
  const [feedReceived, setFeedReceived] = useState(0);
  const isLocal = source === 'local';
  const command = isLocal ? local : feed.control;
  const mode = command?.mode;
  const hand = mode === 'hand';
  const values = (hand ? command?.hand_mm : command?.jog) ?? neutral;
  const jogSpeed = jogProfile(command?.jog ?? neutral).speedPct;
  const rawJog = !isLocal && feed.input_format === 'quest_sticks' && mode === 'jog';
  const homeRequested = !!command?.home && (!rawJog || command.clutch);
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

  const sendLocal = useCallback((changes: Partial<QuestCommand>) => {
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
        const data: Feed = await res.json();
        if (!mounted || document.hidden || controller.signal.aborted) return;
        if (!data || !Object.keys(feedLabels).includes(data.status)) throw new SyntaxError('Invalid Quest status');
        if (data.status === 'ready' && (!data.control || !Number.isFinite(data.age_ms) ||
            typeof data.max_age_ms !== 'number' || !Number.isFinite(data.max_age_ms) || data.max_age_ms <= 0)) throw new SyntaxError('Invalid Quest sample');
        const now = Date.now();
        const age = data.age_ms === null || !data.control ? null : questSampleAge(data.age_ms, data.control.timestamp_ms, now);
        const remaining = (data.max_age_ms ?? 0) - (age ?? 0);
        const ready = data.status === 'ready' && remaining > 0;
        const status = !ready && data.status === 'ready' ? 'stale' : data.status;
        if (!real && ready && data.control && age !== null) {
          acceptQuestCommand(sim, data.control, now, age, data.input_format);
        } else {
          haltQuestSimulation(sim);
        }
        if (!real) setView(readView(sim));
        window.clearTimeout(expiryTimer);
        const current: Feed = { ...data, status, age_ms: age };
        setFeed(current); setFeedReceived(performance.now());
        if (ready) {
          expiryTimer = window.setTimeout(() => {
            setFeed(previous => previous === current ? { ...previous, status: 'stale' } : previous);
          }, remaining);
        }
      } catch (error) {
        if (!mounted || document.hidden) return;
        haltQuestSimulation(sim);
        if (!real) setView(readView(sim));
        const status = error instanceof SyntaxError ? 'invalid' : 'unavailable';
        setFeed({ status, control: null, age_ms: null });
      } finally {
        window.clearTimeout(timeout); request = null;
        if (mounted && !document.hidden) timer = window.setTimeout(poll, 250);
      }
    }
    function visibility() {
      window.clearTimeout(timer);
      if (document.hidden) { request?.abort(); haltQuestSimulation(sim); }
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
    setFeed(initialFeed); setUseReal(next);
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
    setFeed(initialFeed);
    setSource(next);
  }
  function resetStop() {
    if (isLocal) sendLocal({ estop: false, clutch: false, home: false, suction: false });
    resetQuestEstop(sim);
    setView(readView(sim));
  }
  const feedAge = feed.age_ms === null ? null : feed.age_ms + Math.max(0, performance.now() - feedReceived);
  const displayedStatus = feed.status === 'ready' && feedAge !== null && feedAge >= (feed.max_age_ms ?? 0) ? 'stale' : feed.status;
  const jogSpeedLabel = isLocal ? 'ความเร็ว Jog ที่สั่ง' : 'ความเร็ว Jog จากจอย Quest';
  const stationFree = stationPhase === 'stopped' || stationPhase === 'fault';
  const lastSession = !!physical.state?.source && !physical.state.active && !physical.arming && !physical.armed;
  const lastReason = lastSession ? physical.state?.error || physical.state?.message : null;
  const valvePulse = physical.state?.suction == null ? 'ยังไม่มีผลยืนยัน' : physical.state.suction ? 'DO9 · ดูด' : 'DO10 · ปล่อย';
  const valveStatus = <span>{lastSession ? 'พัลส์หัวดูดที่ MG400 ยืนยันในเซสชันก่อน' : 'พัลส์หัวดูดล่าสุดที่ MG400 ยืนยัน'} <b>{valvePulse}</b></span>;
  const canArm = !physical.arming && !physical.armed;
  const questActive = physical.state?.active && physical.state.owner === 'quest';
  const questStatus = questActive ? physical.state?.message || 'เปิดเซสชันแล้ว' :
    physical.state?.quest_message || (physical.state?.active ? 'MG400 อยู่ในการควบคุมจากหน้าเว็บ' : 'รอสัญญาณเข้า Maintenance จากจอย Quest');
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
      {!real && !isLocal && <p className="mt-4 text-sm text-slate-700">หากต้องการทดสอบเฉพาะหุ่นจำลอง ให้ตั้ง Y ซ้ายเป็นปิด เพราะสถานี MG400 รับค่า Y จากแว่นผ่าน Firebase โดยตรง</p>}
      {real && !isLocal && <div className="mt-4 space-y-2 border-t border-amber-100 pt-4">
        <p className="text-sm text-slate-700">เมื่อออเดอร์ล่าสุดเป็น <b>finish</b> และคิวว่าง วางก้านทั้งสองตรงกลาง ปล่อย Grip กับไก แล้วกด <b>Y บนจอยซ้าย</b> เพื่อเปิด Maintenance กดอีกครั้งเพื่อออก</p>
        <p className="text-sm font-semibold text-slate-700" role="status">{questActive && 'Quest ควบคุม MG400 · '}{physical.message || questStatus}</p>
        {questActive && <button type="button" className={`${button} border-red-300 bg-red-50 text-red-700`} onClick={() => void physical.stopQuest()}><Octagon size={16} /> หยุดการควบคุมจาก Quest</button>}
      </div>}
      {real && isLocal && <div className="mt-4 space-y-3 border-t border-amber-100 pt-4">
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
            physical.armed ? physical.state?.message || 'กำลังรอให้หุ่นพร้อม' : questActive ? 'Quest กำลังควบคุม MG400' : physical.state?.active ? 'หุ่นจริงกำลังรับคำสั่งจากหน้าจออื่น' : !stationFree ? 'หยุดสถานีออเดอร์ก่อนเริ่ม Maintenance ด้วยจอยบนเว็บ' : 'รอผู้ใช้เริ่มควบคุมหุ่นจริง')}</p>
      </div>}
    </section>
    {!isLocal && <section className={card} aria-label="สถานะ Firebase">
      <div className="flex flex-wrap items-center justify-between gap-3"><div><h2 className="font-bold">สัญญาณจาก Quest</h2><code className="text-xs text-slate-500">/maintenance/control.json</code></div>
        <p role="status" className="text-sm font-semibold">{feedLabels[displayedStatus]}</p></div>
      <div className="mt-3 flex flex-wrap gap-x-6 gap-y-1 text-sm text-slate-600"><span>seq <b>{feed.control?.seq ?? '—'}</b></span><span>อายุคำสั่ง <b>{feedAge === null ? '—' : `${(feedAge / 1000).toFixed(1)} s`}</b></span>
        {real && feed.input_format === 'quest_sticks' && <span>คำขอ Maintenance จาก Y ซ้าย <b>{displayedStatus === 'ready' && typeof feed.quest_y === 'boolean' ? (feed.quest_y ? 'เปิด (true)' : 'ปิด (false)') : '—'}</b></span>}
        {feed.control && <><span>Grip <b>{feed.control.clutch ? 'กำอยู่' : 'ปล่อย'}</b></span>
          {rawJog ? <span>ไกขวาจาก Quest <b>{feed.control.suction ? 'กด' : 'ปล่อย'}</b></span>
            : <span>คำขอหัวดูดจาก Quest <b>{feed.control.suction ? 'ดูด' : 'ปล่อย'}</b></span>}
          <span>Home <b>{feed.control.home ? 'เปิด' : 'ปิด'}</b></span><span>E-stop <b>{feed.control.estop ? 'เปิด' : 'ปิด'}</b></span></>}</div>
      {real && <div className="mt-3 space-y-1 text-sm text-slate-700">
        {valveStatus}
        {displayedStatus === 'stale' && <p>สถานีรอข้อมูลจอยสดจากแว่น</p>}
      </div>}
      {feed.input_format === 'quest_sticks' && <div className="mt-4 border-t border-slate-200 pt-3">
        <h3 className="text-sm font-semibold">ผังจอย Quest · Jog</h3>
        <dl className="mt-2 grid gap-x-6 gap-y-2 text-sm text-slate-700 sm:grid-cols-2">
          <div><dt className="font-semibold">ก้านซ้าย</dt><dd>ขวา / ซ้าย → +X / −X · หน้า / หลัง → +Y / −Y</dd></div>
          <div><dt className="font-semibold">ก้านขวา</dt><dd>หน้า / หลัง → ยก / ลด Z · ขวา / ซ้าย → +R / −R</dd></div>
          <div><dt className="font-semibold">การ Jog</dt><dd>ดันก้านเพื่อขยับ คืนก้านทั้งสองตรงกลางเพื่อหยุด</dd></div>
          <div><dt className="font-semibold">Trigger ขวา</dt><dd>กดไกเพื่อดูด (DO9) ถือไกไว้ขณะจับชิ้นงาน ปล่อยไกเพื่อวาง (DO10)</dd></div>
          <div><dt className="font-semibold">X ซ้าย</dt><dd>กดขณะกำ Grip ซ้ายเพื่อกลับ {real ? 'Home ที่ P13' : 'จุดกำเนิดของตัวจำลอง'}</dd></div>
          <div><dt className="font-semibold">B ขวา</dt><dd>ส่ง E-stop ผ่านเครือข่าย กดได้แม้ปล่อย Grip</dd></div>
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
            <output aria-label={jogSpeedLabel} className="font-mono text-2xl font-bold tabular-nums">{isLocal || displayedStatus === 'ready' ? requestedJogSpeed : 0}%</output>
            <p className="text-xs text-slate-600">เอียง 0.10 ถึง 1.00 เพื่อปรับจาก 20% ถึง 80%</p>
          </div> : <fieldset><legend className="mb-2 text-xs font-bold text-slate-600">{homeRequested ? 'ความเร็ว Home' : 'ความเร็ว Hand / Home'}</legend><div className="flex gap-1">
            {isLocal ? LOCAL_SPEEDS.map(speed => <button type="button" key={speed} disabled={settingsDisabled} aria-pressed={command?.speed_pct === speed} className={`${button} ${choice(command?.speed_pct === speed)}`}
              onClick={() => sendLocal({ speed_pct: speed })}>{speed}%</button>) : <output className="font-mono">{command ? `${command.speed_pct}%` : '—'}</output>}</div></fieldset>}
        </div>
        {mode && <div className={`grid items-center gap-4 rounded-xl border border-slate-200 p-3 ${hand ? '' : 'sm:grid-cols-[auto_minmax(0,1fr)]'}`}>
          {!hand && <JogPad axes={values} disabled={disabled || !!local.home} active={selection.current === 'pad'}
            toggle={axes => toggleMotion('pad', { ...axes, z: 0, r: 0 })}
            start={axes => startMotion('pad', axes)} cancel={() => { if (selection.current === 'pad') releaseGrip(); }}
            move={axes => { if (!disabled && !document.hidden && selection.current === 'pad') sendLocal({ jog: axes }); }} />}
          <div className="space-y-3">{AXES.map(axis => {
            const limit = hand ? QUEST_LIMITS[axis] : 1;
            const label = `${axis.toUpperCase()} · ${axisNames[axis]}`;
            return <label key={axis} className="block"><span className="flex justify-between gap-2 text-xs"><span className="font-semibold">{label}</span>
              <span className="font-mono text-slate-600">{values[axis].toFixed(hand ? 1 : 2)}{hand ? axis === 'r' ? '°' : ' mm' : ''}</span></span>
              <input aria-label={`${hand ? 'Hand' : 'Jog'} ${axis.toUpperCase()}`} type="range" min={-limit} max={limit} step={hand ? 1 : 0.01}
                disabled={disabled || direct || local.home} className="block w-full touch-none accent-blue-800" value={values[axis]}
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
        {!real && view.estopped && <div className="space-y-2"><p className="text-sm text-red-700">{isLocal ? 'ปลด E-stop ก่อนใช้งานจอยอีกครั้ง' : 'ปล่อย Grip และยกเลิก E-stop ที่จอย Quest ก่อนปลดสถานะในเครื่องจำลอง'}</p>
          <button type="button" className={`${button} border-red-200 text-red-700`} disabled={!isLocal && (displayedStatus !== 'ready' || !command || command.estop || command.clutch)} onClick={resetStop}><RotateCcw size={15} /> ปลด E-stop</button></div>}
      </section>
      {real ? <section className={card} aria-label="ตำแหน่งหุ่นจริง">
        <h2 className="mb-3 flex items-center gap-2 text-base font-bold"><Crosshair size={18} className="text-amber-700" /> {lastSession ? 'ตำแหน่ง MG400 เมื่อจบเซสชัน' : 'ตำแหน่ง MG400 จริง'}</h2>
        {lastSession && <div className="mb-3 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm">
          <p className="font-semibold">สิ้นสุดการควบคุมหุ่นจริง{lastReason ? ' · ' + lastReason : ''}</p>
          {isLocal && <button type="button" className="mt-1 text-blue-800 underline" onClick={() => document.getElementById('maintenance-target')?.scrollIntoView({ block: 'start' })}>ไปที่ปุ่มเริ่มควบคุมหุ่นจริง</button>}
        </div>}
        <div className="mb-3 flex flex-wrap gap-2 text-sm text-slate-600"><span>สถานะ <b>{physical.state?.phase ?? '—'}</b></span>
          <span>Grip ที่ backend <b>{!physical.state?.active || physical.state.accepted_clutch == null ? '—' : physical.state.accepted_clutch ? 'เปิด' : 'ปิด'}</b></span>
          {physical.state?.active && physical.state.accepted_mode === 'jog' && physical.state.jog_speed_pct != null &&
            <span>ความเร็ว Jog ที่ backend <b>{physical.state.jog_speed_pct}%</b></span>}
          {isLocal && valveStatus}
          <span>{lastSession ? 'คำสั่งเคลื่อนที่ในเซสชันล่าสุด' : 'คำสั่งเคลื่อนที่ที่ส่ง'} <b>{physical.state?.moves_sent ?? '—'}</b></span></div>
        {!isLocal && physical.state?.active && physical.state.message &&
          (physical.state.phase === 'waiting_feed' || !physical.state.neutral_seen || (!rawJog && !physical.state.accepted_clutch)) &&
          <p className="mb-3 rounded-lg bg-amber-50 p-2 text-sm text-amber-900" role="status">{physical.state.message}</p>}
        <dl className="grid grid-cols-2 gap-2">{AXES.map((axis, i) => <div key={axis} className="rounded-lg bg-amber-50 p-3">
          <dt className="text-xs font-bold text-slate-600">{axis.toUpperCase()} {axis === 'r' ? '°' : 'mm'}</dt>
          <dd className="font-mono text-lg font-semibold">{physical.state?.pose?.[i]?.toFixed(1) ?? '—'}</dd>
        </div>)}</dl>
        <p className="mt-3 text-sm text-slate-600">Home · P13 <b className="font-mono">{physical.state?.home_pose?.map(v => v.toFixed(1)).join(' / ') ?? 'ยังไม่มีพิกัด'}</b></p>
      </section> : <section className={card} aria-label="ตำแหน่งหุ่นจำลอง">
        <h2 className="mb-3 flex items-center gap-2 text-base font-bold"><Crosshair size={18} className="text-blue-700" /> ตำแหน่งหุ่นจำลอง</h2>
        <div className="mb-4 flex flex-wrap gap-2 text-xs font-semibold">
          <span role="status" className={`rounded-full px-2.5 py-1 ${view.estopped ? 'bg-red-100 text-red-800' : 'bg-blue-50 text-blue-800'}`}>{motionLabels[view.status]}</span>
          <span className="rounded-full bg-slate-100 px-2.5 py-1">Grip {view.clutch ? 'กำอยู่' : 'ปล่อย'}</span>
          <span className={`rounded-full px-2.5 py-1 ${view.suction ? 'bg-emerald-100 text-emerald-800' : 'bg-slate-100'}`}>หัวดูดจำลอง {view.suction ? 'ดูด' : 'ปล่อย'}</span>
        </div>
        <Position pose={view.pose} />
      </section>}
    </div>
  </div>;
}
