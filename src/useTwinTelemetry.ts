import { useEffect, useState } from 'react';
import type { Pose, StationState } from './types';

export interface TwinPayload {
  order_seq: number | null;
  held: string | null;
  uncertain: boolean;
  placements: Record<string, 'tool' | 'P10' | 'unknown'>;
  drops: { point: string; index: number }[];
  bow: 'P15' | 'tool' | 'unknown';
  bow_on_bag: boolean;
  belt_elapsed_s: number;
}

export interface TwinFrame {
  mode: StationState['mode'];
  status: 'live' | 'unavailable';
  pose: Pose | null;
  joints: Pose | null;
  sampled_at_ms: number | null;
  reason?: string;
  jog: {
    available: boolean;
    reason: string | null;
    active_id: string | null;
    last: { id: string; status: 'completed' | 'failed' | 'stopped'; error: string | null } | null;
  };
  outputs: Record<string, boolean | null>;
  payload: TwinPayload;
}

export interface TwinReading {
  frame: TwinFrame;
  measuredAt: number;
}

const freshMs = 1000;
const isPose = (v: unknown): v is Pose =>
  Array.isArray(v) && v.length === 4 && v.every(Number.isFinite);

export function useTwinTelemetry(mode: StationState['mode'] | undefined) {
  const [reading, setReading] = useState<TwinReading | null>(null);
  const [snapshot, setSnapshot] = useState<TwinFrame | null>(null);
  const [receivedAt, setReceivedAt] = useState(0);
  const [reason, setReason] = useState('waiting');
  const [now, setNow] = useState(() => performance.now());

  useEffect(() => {
    let closed = false;
    let timer: number;
    let pending: AbortController | undefined;
    let lastStamp: number | null = null;
    let measuredAt = 0;
    setSnapshot(null);
    setReading(null);
    setReceivedAt(0);
    setReason('waiting');
    if (!mode) return;

    async function poll() {
      if (closed || document.hidden || pending) return;
      const request = new AbortController();
      pending = request;
      const start = performance.now();
      const timeout = window.setTimeout(() => request.abort(), 1500);
      try {
        const response = await fetch('/api/robot/telemetry', { cache: 'no-store', signal: request.signal });
        if (!response.ok) throw new Error();
        const frame: TwinFrame = await response.json();
        if (closed || request !== pending) return;
        if (frame.mode !== mode || !frame.jog) throw new Error();
        setSnapshot(frame);
        setReceivedAt(start);
        if (frame.status !== 'live' || !isPose(frame.pose) || !isPose(frame.joints) || !Number.isFinite(frame.sampled_at_ms)) {
          setReason(frame.reason || 'invalid_feedback');
        } else {
          // Compare sample identities and measure elapsed time on the browser's own monotonic clock.
          if (lastStamp !== frame.sampled_at_ms) {
            measuredAt = start;
            lastStamp = frame.sampled_at_ms;
          }
          setReading({ frame, measuredAt });
          setReason('');
        }
      } catch {
        if (!closed && request === pending) {
          setSnapshot(null);
          setReason('connection');
        }
      } finally {
        window.clearTimeout(timeout);
        if (!closed && request === pending) {
          pending = undefined;
          setNow(performance.now());
          timer = window.setTimeout(poll, Math.max(0, 100 - (performance.now() - start)));
        }
      }
    }

    function visibilityChanged() {
      if (document.hidden) {
        window.clearTimeout(timer);
        pending?.abort();
        pending = undefined;
        setReason('hidden');
      } else {
        setNow(performance.now());
        void poll();
      }
    }
    const clock = window.setInterval(() => setNow(performance.now()), 250);
    document.addEventListener('visibilitychange', visibilityChanged);
    void poll();
    return () => {
      closed = true;
      pending?.abort();
      window.clearTimeout(timer);
      window.clearInterval(clock);
      document.removeEventListener('visibilitychange', visibilityChanged);
    };
  }, [mode]);

  const ageMs = reading ? Math.max(0, now - reading.measuredAt) : null;
  const live = !!reading && !reason && ageMs !== null && ageMs < freshMs;
  return { reading, snapshot, live, ageMs, receivedAt, reason: reason || (live ? '' : 'stale') };
}
