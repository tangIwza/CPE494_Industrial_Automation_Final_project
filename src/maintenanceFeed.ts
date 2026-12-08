import { AXES, questSampleAge, type PositionXYZ, type QuestCommand } from './questSimulation.ts';
import type { QuestFeedStatus } from './useMaintenanceHardware';

export type Feed = {
  status: QuestFeedStatus;
  control: QuestCommand | null;
  age_ms: number | null;
  max_age_ms?: number;
  input_format?: 'quest_sticks';
  quest_y?: boolean;
  seq?: number | null;
  clock_lead_ms?: number;
  clock_allowance_ms?: number;
};
export interface FeedView extends Feed {
  panel: { mode: QuestCommand['mode']; raw: boolean } | null;
}
export const initialFeed: FeedView = { status: 'loading', control: null, age_ms: null, panel: null };
export const feedLabels: Record<QuestFeedStatus, string> = {
  loading: 'กำลังอ่าน Firebase', ready: 'รับคำสั่งแล้ว', empty: 'รอคำสั่งแรก', stale: 'คำสั่งหมดอายุ',
  unavailable: 'อ่าน Firebase ไม่สำเร็จ', unconfigured: 'ยังไม่ได้ตั้งค่า Firebase URL', invalid: 'คำสั่งผิดรูปแบบ',
  untracked: 'Quest ติดตามจอยไม่ครบทั้งสองข้าง',
  clock_ahead: 'อ่าน Firebase ได้ · เฟรมจอยมีเวลาอยู่ในอนาคต',
};

export function handCoordinates(point?: PositionXYZ | null) {
  return (['x', 'y', 'z'] as const)
    .map(axis => `${axis.toUpperCase()} ${point && Number.isFinite(point[axis]) ? point[axis].toFixed(1) : '—'}`)
    .join(' · ');
}

function isReadyCommand(value: unknown, raw: boolean): value is QuestCommand {
  if (typeof value !== 'object' || value === null) return false;
  const c = value as Partial<QuestCommand>;
  return (c.mode === 'jog' || c.mode === 'hand') && (Number.isSafeInteger(c.seq) || (raw && c.seq === null))
    && Number.isSafeInteger(c.timestamp_ms)
    && typeof c.clutch === 'boolean' && typeof c.estop === 'boolean' && typeof c.home === 'boolean' && typeof c.suction === 'boolean'
    && Number.isFinite(c.speed_pct) && typeof c.hand_mm?.calibrated === 'boolean'
    && AXES.every(axis => Number.isFinite(c.jog?.[axis]) && Number.isFinite(c.hand_mm?.[axis]));
}

export function readQuestFeed(payload: unknown, now: number): Feed {
  const data = payload as Feed | null;
  if (!data || typeof data.status !== 'string' || !Object.prototype.hasOwnProperty.call(feedLabels, data.status)) throw new SyntaxError('Invalid Quest status');
  if (data.status !== 'ready') {
    const age = Number.isFinite(data.age_ms) ? data.age_ms : null;
    const seq = data.seq ?? data.control?.seq;
    return { ...data, age_ms: age, seq: Number.isSafeInteger(seq) ? seq : undefined, control: null };
  }
  if (!isReadyCommand(data.control, data.input_format === 'quest_sticks') || data.age_ms == null || !Number.isFinite(data.age_ms) ||
      data.age_ms < 0 || data.max_age_ms == null || !Number.isFinite(data.max_age_ms) || data.max_age_ms <= 0)
    throw new SyntaxError('Invalid Quest sample');
  const age = questSampleAge(data.age_ms, data.control.timestamp_ms, now);
  const fresh = age < data.max_age_ms;
  return { ...data, age_ms: age, seq: data.control.seq, status: fresh ? 'ready' : 'stale', control: fresh ? data.control : null };
}

export function presentQuestFeed(previous: FeedView, incoming: Feed): FeedView {
  const live = incoming.status === 'ready' ? incoming.control : null;
  const panel = live ? { mode: live.mode, raw: incoming.input_format === 'quest_sticks' } : previous.panel;
  return { ...incoming, control: live, panel };
}
