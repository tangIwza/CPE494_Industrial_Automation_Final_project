import { useCallback, useEffect, useRef, useState } from 'react';
import { jogProfile, type QuestCommand } from './questSimulation.ts';
import type { Pose } from './types';

type Source = 'local' | 'firebase';
type StopCause = 'operator' | 'focus' | 'navigation' | 'telemetry' | 'input' | 'remote';
interface HardwareState {
  active: boolean;
  phase: string;
  source: Source | null;
  pose: Pose | null;
  home_pose: Pose | null;
  suction: boolean | null;
  error: string | null;
  message?: string | null;
  accepted_mode?: QuestCommand['mode'] | null;
  accepted_clutch?: boolean | null;
  centering_jog?: boolean;
  neutral_seen?: boolean;
  moves_sent?: number;
  jog_speed_pct?: number;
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
  const [permitHeld, setPermitHeld] = useState(false);
  const [message, setMessage] = useState('');
  const [statusReadError, setStatusReadError] = useState('');
  const version = useRef(0);
  const pendingArm = useRef(false);
  const session = useRef<{ id: string; source: Source } | null>(null);
  const held = useRef(false);
  const permitSeq = useRef(0);
  const inputPending = useRef(0);
  const previousClutch = useRef(false);
  const lastLocal = useRef<QuestCommand | null>(null);
  const checkStopResult = useRef<'fault' | 'result' | null>(null);

  const disarm = useCallback((reason = '', cause: StopCause | null = 'operator') => {
    const ticket = ++version.current;
    const previous = session.current;
    const last = lastLocal.current;
    const hadPermit = held.current;
    if (previous) checkStopResult.current = cause ? 'fault' : 'result';
    session.current = null;
    pendingArm.current = false;
    held.current = false;
    previousClutch.current = false;
    lastLocal.current = null;
    inputPending.current = 0;
    setArmed(false); setArming(false); setPermitHeld(false);
    if (reason) setMessage(reason);
    if (previous && cause) {
      if (previous.source === 'local' && last?.clutch) {
        const control = { ...last, seq: last.seq + 1, timestamp_ms: Date.now(), clutch: false, home: false, jog: { x: 0, y: 0, z: 0, r: 0 } };
        void hardwareRequest('input', { session_id: previous.id, control }).catch(() => {});
      }
      if (previous.source === 'firebase' && hadPermit) {
        void hardwareRequest('permit', { session_id: previous.id, seq: ++permitSeq.current, held: false }).catch(() => {});
      }
      void hardwareRequest('disarm', { session_id: previous.id, cause }).catch(error => {
        if (ticket !== version.current || (error instanceof HardwareHttpError && error.status === 409)) return;
        setMessage([reason, 'ติดต่อเพื่อยืนยันการหยุดไม่ได้ · ' + errorText(error)].filter(Boolean).join(' · '));
      });
    }
  }, []);

  const interrupt = useCallback((reason: string) => {
    if (session.current || pendingArm.current) disarm(reason, 'remote');
  }, [disarm]);

  const write = useCallback((path: 'input' | 'permit', data: object, urgent: boolean) => {
    const owner = session.current;
    if (!owner || (!urgent && inputPending.current > 0)) return false;
    ++inputPending.current;
    void hardwareRequest(path, { ...data, session_id: owner.id }, 1000)
      .catch(error => {
        if (session.current === owner) disarm('หยุดการควบคุม · ' + errorText(error),
          error instanceof HardwareHttpError && error.status === 409 ? null : 'input');
      })
      .finally(() => { if (session.current === owner) --inputPending.current; });
    return true;
  }, [disarm]);
  const input = useCallback((control: QuestCommand) => {
    if (session.current?.source !== 'local') return;
    // A centered stick must get past an in-flight movement request. Later steering
    // waits for both responses, then the heartbeat sends the current direction.
    if (write('input', { control }, isUrgentLocalInput(lastLocal.current, control))) {
      lastLocal.current = control;
    }
    previousClutch.current = control.clutch;
  }, [write]);
  const permit = useCallback((enabled: boolean) => {
    if (session.current?.source !== 'firebase') return;
    const released = held.current && !enabled;
    held.current = enabled;
    setPermitHeld(enabled);
    write('permit', { held: enabled, seq: ++permitSeq.current }, released);
  }, [write]);

  const arm = useCallback(async () => {
    if (!selected || !online || session.current || pendingArm.current || document.hidden) return;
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
      previousClutch.current = false; permitSeq.current = 0; held.current = false;
      setArmed(true);
      if (source === 'firebase') permit(false);
    } catch (error) {
      if (ticket === version.current) setMessage('เปิดการควบคุมไม่สำเร็จ · ' + errorText(error));
    } finally {
      if (ticket === version.current) { pendingArm.current = false; setArming(false); }
    }
  }, [online, permit, selected, source]);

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
        if (previousClutch.current || held.current || pendingArm.current) disarm(detail, 'telemetry');
      } finally {
        if (mounted) timer = window.setTimeout(poll, 300);
      }
    }
    void poll();
    const lostFocus = () => { if (session.current || pendingArm.current) disarm('สิ้นสุดการควบคุมเมื่อออกจากหน้าจอ', 'focus'); };
    const hidden = () => { if (document.hidden) lostFocus(); };
    window.addEventListener('blur', lostFocus); window.addEventListener('pagehide', lostFocus);
    document.addEventListener('visibilitychange', hidden);
    const heartbeat = window.setInterval(() => {
      if (!document.hidden && session.current?.source === 'firebase') permit(held.current);
    }, 160);
    return () => {
      mounted = false; window.clearTimeout(timer); window.clearInterval(heartbeat);
      window.removeEventListener('blur', lostFocus); window.removeEventListener('pagehide', lostFocus);
      document.removeEventListener('visibilitychange', hidden); disarm('', 'navigation');
    };
  }, [selected, source, permit, disarm]);

  return { state, armed, arming, permitHeld, message: statusReadError || message, arm, disarm, interrupt, input, permit };
}
