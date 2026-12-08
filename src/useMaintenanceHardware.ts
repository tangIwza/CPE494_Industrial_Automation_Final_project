import { useCallback, useEffect, useRef, useState } from 'react';
import { HAND_WORKSPACE, insideHandWorkspace, jogProfile, type HandWorkspace, type LocalQuestCommand, type PositionXYZ, type QuestCommand } from './questSimulation.ts';
import type { Pose } from './types';

type Source = 'local' | 'firebase';
export type QuestFeedStatus = 'loading' | 'ready' | 'empty' | 'stale' | 'unavailable' | 'unconfigured' | 'invalid' | 'untracked' | 'clock_ahead';
type StopCause = 'operator' | 'focus' | 'navigation' | 'telemetry' | 'input';
interface HardwareState {
  active: boolean;
  phase: string;
  source: Source | null;
  owner?: 'quest' | 'web' | null;
  quest_generation?: number | null;
  quest_message?: string | null;
  clock_allowance_ms?: number;
  pose: Pose | null;
  home_pose: Pose | null;
  hand_robot_origin?: Pose | null;
  quest_hand_speed_pct?: number;
  hand_workspace?: HandWorkspace;
  hand_offset?: PositionXYZ | null;
  suction: boolean | null;
  error: string | null;
  message?: string | null;
  accepted_mode?: QuestCommand['mode'] | null;
  accepted_clutch?: boolean | null;
  centering_jog?: boolean;
  neutral_seen?: boolean;
  moves_sent?: number;
  last_target?: Pose | null;
  jog_speed_pct?: number;
}

// The feed and the robot session are polled independently. Calculate a goal only from a single robot-state snapshot.
export function firebaseHandFeedback(state: HardwareState | null, feed: QuestFeedStatus, command: QuestCommand | null, raw: boolean) {
  const waiting = (message: string) => ({ message, target: null as PositionXYZ | null, limited: [] as string[] });
  if (!state) return waiting('รอสถานะ MG400 จาก backend');
  if (!state.active) return waiting(state.error || 'ยังไม่มีเซสชันควบคุม MG400 จาก Firebase');
  if (state.source !== 'firebase') return waiting(state.source === 'local' ? 'MG400 อยู่ในการควบคุมของจอยบนเว็บ' : 'รอ backend ยืนยันแหล่งควบคุม MG400');
  if (state.error) return waiting(state.error);
  if (feed !== 'ready' || !command || state.phase === 'waiting_feed') return waiting('พัก XYZ ระหว่างรอเฟรม Quest ที่พร้อม');
  if (command.estop) return waiting('พัก XYZ · Quest ส่ง E-stop');
  if (state.accepted_mode && state.accepted_mode !== command.mode) return waiting(`Firebase ส่ง Hand · backend ยังรับ ${state.accepted_mode === 'jog' ? 'Jog' : state.accepted_mode}`);
  if (!raw && !state.neutral_seen) return waiting('รอจอยกลาง · ส่ง clutch = false โดยปิด Home และหัวดูด');
  if (state.accepted_mode !== 'hand') return waiting('รอ backend รับคำสั่ง Hand');
  if (state.phase !== 'ready' && state.phase !== 'moving') return waiting(state.message || 'กำลังรอ MG400 พร้อม');
  if (!raw && command.home && command.clutch) return waiting('Quest ขอให้กลับ Home');
  const base = state.hand_robot_origin, offset = state.hand_offset, pose = state.pose;
  if (!command.hand_mm.calibrated) return waiting('พัก XYZ · รอ hand_mm ที่ปรับเทียบแล้ว');
  if (!base || !offset || !pose) return waiting('รอพิกัดเริ่มต้นของแขนและระยะมือจาก backend');
  const start = { x: base[0], y: base[1], z: base[2] };
  const workspace = state.hand_workspace ?? HAND_WORKSPACE;
  if (!insideHandWorkspace(start, workspace) || !insideHandWorkspace({ x: pose[0], y: pose[1], z: pose[2] }, workspace))
    return waiting('พัก XYZ · ใช้ Jog กลับเข้าขอบเขตแล้วเข้า Hand ใหม่');
  const target = { ...start }, limited: string[] = [];
  for (const axis of ['x', 'y', 'z'] as const) {
    const desired = start[axis] + offset[axis];
    if (!Number.isFinite(desired)) return waiting('รอพิกัด Hand ที่สมบูรณ์จาก backend');
    const [min, max] = workspace[axis];
    target[axis] = Math.max(min, Math.min(max, desired));
    if (target[axis] !== desired) limited.push(axis.toUpperCase());
  }
  if (raw) return { message: 'backend รับโหมด Hand แล้ว · ขยับมือขวาเพื่อเลื่อน XYZ', target, limited };
  if (state.accepted_clutch == null) return waiting('รอ backend ยืนยันค่า clutch');
  const message = state.accepted_clutch !== command.clutch
    ? `Firebase ส่ง clutch = ${command.clutch} · backend ล่าสุดยังรับ ${state.accepted_clutch}${state.accepted_clutch ? '' : ' จึงพัก XYZ'}`
    : state.accepted_clutch ? 'backend รับ clutch = true · เปิดการตามมือ XYZ'
    : 'XYZ พักอยู่ · backend รับ clutch = false เปิด clutch บน Quest เพื่อให้แขนตามมือ';
  return { message, target, limited };
}

class HardwareHttpError extends Error {
  readonly status: number;
  constructor(status: number, detail: string) { super(detail); this.status = status; }
}

export function isUrgentLocalInput(previous: QuestCommand | null, next: QuestCommand) {
  if (next.estop || (previous?.clutch && !next.clutch)) return true;
  if (!previous?.clutch || previous.mode !== 'jog' || previous.home ||
      !next.clutch || next.mode !== 'jog' || next.home) return false;
  return jogProfile(previous.jog).speedPct > 0 && jogProfile(next.jog).speedPct === 0;
}

async function hardwareRequest<T>(path: string, data?: object, timeoutMs = 1800): Promise<T> {
  const response = await fetch('/api/maintenance/' + path, {
    method: data ? 'POST' : 'GET', cache: 'no-store', signal: AbortSignal.timeout(timeoutMs),
    ...(data && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data), keepalive: path === 'disarm' }),
  });
  if (!response.ok) {
    const result = await response.json().catch(() => null);
    throw new HardwareHttpError(response.status, typeof result?.detail === 'string' ? result.detail : 'HTTP ' + response.status);
  }
  return response.json();
}
function errorText(error: unknown) {
  return error instanceof Error ? error.message : 'ติดต่อ backend ไม่สำเร็จ';
}

export function useMaintenanceHardware(selected: boolean, online: boolean, source: Source) {
  const [state, setState] = useState<HardwareState | null>(null);
  const [armed, setArmed] = useState(false);
  const [arming, setArming] = useState(false);
  const [message, setMessage] = useState('');
  const [statusReadError, setStatusReadError] = useState('');
  const [questStopError, setQuestStopError] = useState<{ generation: number; message: string } | null>(null);
  const version = useRef(0);
  const pendingArm = useRef(false);
  const session = useRef<{ id: string; source: Source } | null>(null);
  const inputPending = useRef(0);
  const previousClutch = useRef(false);
  const lastLocal = useRef<LocalQuestCommand | null>(null);
  const checkStopResult = useRef<'fault' | 'result' | null>(null);

  const disarm = useCallback((reason = '', cause: StopCause | null = 'operator') => {
    const ticket = ++version.current;
    const previous = session.current;
    const last = lastLocal.current;
    if (previous) checkStopResult.current = cause ? 'fault' : 'result';
    session.current = null;
    pendingArm.current = false;
    previousClutch.current = false;
    lastLocal.current = null;
    inputPending.current = 0;
    setArmed(false); setArming(false);
    if (reason) setMessage(reason);
    if (previous && cause) {
      if (previous.source === 'local' && last?.clutch) {
        const control = { ...last, seq: last.seq + 1, timestamp_ms: Date.now(), clutch: false, home: false, jog: { x: 0, y: 0, z: 0, r: 0 } };
        void hardwareRequest('input', { session_id: previous.id, control }).catch(() => {});
      }
      void hardwareRequest('disarm', { session_id: previous.id, cause }).catch(error => {
        if (ticket !== version.current || (error instanceof HardwareHttpError && error.status === 409)) return;
        setMessage([reason, 'ติดต่อเพื่อยืนยันการหยุดไม่ได้ · ' + errorText(error)].filter(Boolean).join(' · '));
      });
    }
  }, []);

  const write = useCallback((control: LocalQuestCommand, urgent: boolean) => {
    const owner = session.current;
    if (!owner || (!urgent && inputPending.current > 0)) return false;
    ++inputPending.current;
    void hardwareRequest('input', { control, session_id: owner.id }, 1000)
      .catch(error => {
        if (session.current === owner) disarm('หยุดการควบคุม · ' + errorText(error),
          error instanceof HardwareHttpError && error.status === 409 ? null : 'input');
      })
      .finally(() => { if (session.current === owner) --inputPending.current; });
    return true;
  }, [disarm]);
  const input = useCallback((control: LocalQuestCommand) => {
    if (session.current?.source !== 'local') return;
    // A centered stick must get past an in-flight movement request. Later steering
    // waits for both responses, then the heartbeat sends the current direction.
    if (write(control, isUrgentLocalInput(lastLocal.current, control))) {
      lastLocal.current = control;
    }
    previousClutch.current = control.clutch;
  }, [write]);
  const arm = useCallback(async () => {
    if (!selected || source !== 'local' || session.current || pendingArm.current || document.hidden) return;
    const ticket = ++version.current;
    checkStopResult.current = null;
    pendingArm.current = true; setArming(true); setMessage('');
    try {
      const reply = await hardwareRequest<{ session_id: string }>('arm', { source }, 6000);
      if (typeof reply.session_id !== 'string' || !reply.session_id) throw new Error('ไม่ได้รับรหัสการควบคุม');
      if (ticket !== version.current || document.hidden) {
        await hardwareRequest('disarm', { session_id: reply.session_id, cause: document.hidden ? 'focus' : 'navigation' });
        return;
      }
      session.current = { id: reply.session_id, source };
      previousClutch.current = false;
      setArmed(true);
    } catch (error) {
      if (ticket === version.current) {
        const reason = 'เปิดการควบคุมไม่สำเร็จ · ' + errorText(error);
        if (session.current) disarm(reason, 'input');
        else setMessage(reason);
      }
    } finally {
      if (ticket === version.current) { pendingArm.current = false; setArming(false); }
    }
  }, [disarm, selected, source]);

  useEffect(() => {
    if (!online && (session.current || pendingArm.current)) {
      disarm('ขาดการเชื่อมต่อกับ backend ของสถานี', 'telemetry');
    }
  }, [disarm, online]);

  const stopQuest = async () => {
    if (!selected || source !== 'firebase' || !state?.active || state.owner !== 'quest' || !state.quest_generation) return;
    const generation = state.quest_generation;
    const ticket = version.current;
    setQuestStopError(null);
    try {
      await hardwareRequest('stop-quest', { quest_generation: generation });
    } catch (error) {
      if (ticket === version.current) setQuestStopError({ generation, message: 'หยุดโหมด Quest ไม่สำเร็จ · ' + errorText(error) });
    }
  };

  useEffect(() => {
    if (!selected) { setState(null); setStatusReadError(''); return; }
    let mounted = true;
    let timer: number;
    async function poll() {
      const owner = session.current;
      const ticket = version.current;
      try {
        const result = await hardwareRequest<HardwareState>('state');
        if (!mounted || version.current !== ticket) return;
        if (typeof result.active !== 'boolean' || typeof result.phase !== 'string') throw new Error('สถานะหุ่นจริงผิดรูปแบบ');
        setState(result);
        setStatusReadError('');
        if (checkStopResult.current && !result.active && !pendingArm.current) {
          const reason = result.error || (checkStopResult.current === 'result' && result.message);
          checkStopResult.current = null;
          if (reason) setMessage(reason);
        }
        if (owner && session.current === owner && (!result.active || result.source !== owner.source)) {
          disarm(result.error || result.message || 'สิ้นสุดการควบคุมหุ่นจริงแล้ว', null);
        } else if (owner && session.current === owner && result.error) {
          disarm(result.error, 'telemetry');
        }
      } catch (error) {
        if (!mounted || version.current !== ticket) return;
        setState(null);
        const detail = 'อ่านสถานะหุ่นจริงไม่ได้ · ' + errorText(error);
        setStatusReadError(detail);
        if (previousClutch.current || pendingArm.current) disarm(detail, 'telemetry');
      } finally {
        if (mounted) timer = window.setTimeout(poll, 300);
      }
    }
    void poll();
    const lostFocus = () => { if (session.current || pendingArm.current) disarm('สิ้นสุดการควบคุมเมื่อออกจากหน้าจอ', 'focus'); };
    const hidden = () => { if (document.hidden) lostFocus(); };
    window.addEventListener('blur', lostFocus); window.addEventListener('pagehide', lostFocus);
    document.addEventListener('visibilitychange', hidden);
    return () => {
      mounted = false; window.clearTimeout(timer);
      window.removeEventListener('blur', lostFocus); window.removeEventListener('pagehide', lostFocus);
      document.removeEventListener('visibilitychange', hidden); disarm('', 'navigation');
    };
  }, [selected, source, disarm]);

  const actionMessage = source === 'local' ? message :
    questStopError && state?.active && state.quest_generation === questStopError.generation ? questStopError.message : '';
  return { state, armed, arming, message: statusReadError || actionMessage, arm, disarm, stopQuest, input };
}
