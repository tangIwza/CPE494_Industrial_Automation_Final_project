import { useEffect, useState, type FormEvent } from 'react';
import { CheckCircle2, Cloud, Copy, Crosshair, Lock, MapPin, Navigation, Pause, Play, Save, Sliders, Square, Zap } from 'lucide-react';
import type { Pose, StationConfig, StationState } from './types';
import { gemSlots } from './gemSlots';

type Props = {
  state: StationState;
  online: boolean;
  visible: boolean;
  onSave: (config: StationConfig) => Promise<void>;
  onMove: (point: string) => Promise<void>;
  onStop: () => Promise<void>;
  onConfigMode: (action: 'pause' | 'resume') => Promise<void>;
};

const axes = ['X', 'Y', 'Z', 'R'] as const;
const pickupRoles = Object.fromEntries(gemSlots.flatMap((slot, slotIndex) =>
  slot.points.map((point, index) => [
    point, `หยิบช่อง ${slotIndex + 1} · ${slot.name}${slot.points.length > 1 ? ' · จุดที่ ' + (index + 1) : ''}`,
  ])
));
const originalPickupPoints = ['P1', 'P2', 'P3', 'P5', 'P6', 'P7', 'P8', 'P9', 'P10'];
const points = [
  ...originalPickupPoints.map((source, index) => {
    const point = `P${index + 1}`;
    return [point, source, pickupRoles[point]] as const;
  }),
  ['P10', 'P11', 'วางชิ้นงานและเปิด DO10'],
  ['P11', 'P12', 'ผ่านขาไปและขากลับจาก P12'],
  ['P12', 'P13', 'ค้าง 1 วินาทีแล้วกลับ P11'],
  ['P13', 'P14 เดิม', 'จุดผ่านโบว์ เปิดสายพานเมื่อกลับจาก P11 และจอดหลังคืนโบว์'],
  ['P14', 'P14', 'ผ่านก่อนและหลังวางที่ P10 ทุกชิ้น'],
  ['P15', '', 'หยิบโบว์ด้วย DO9 และปล่อยคืนด้วย DO10 หลังสายพานเริ่มเดิน'],
  ['P16', '', 'ถือโบว์ค้างแล้วกลับไป P17 ที่ 30%'],
  ['P17', '', 'ขาไปต่อที่ P16 ขากลับต่อที่ P11 · ใช้ X/Y/Z ของ P11 และ R ของ P16'],
] as const;

const card = 'min-w-0 rounded-xl border border-gray-200 bg-white shadow-sm dark:border-slate-700 dark:bg-slate-900';
const input = 'h-9 w-full rounded-lg border border-slate-300 bg-white px-2.5 text-right font-mono text-sm text-slate-800 tabular-nums focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20 disabled:cursor-not-allowed disabled:bg-slate-50 disabled:text-slate-500 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-100 dark:disabled:bg-slate-800';

type PoseReading = { pose: Pose; mode: StationState['mode']; expires: number };
const poseFreshMs = 1800;

function isPose(value: unknown): value is Pose {
  return Array.isArray(value) && value.length === 4 && value.every(Number.isFinite);
}

function useLivePose(enabled: boolean, mode: StationState['mode']) {
  const [reading, setReading] = useState<PoseReading | null>(null);
  const [frameMismatch, setFrameMismatch] = useState(false);
  useEffect(() => {
    setReading(null);
    setFrameMismatch(false);
    if (!enabled) return;
    let request: AbortController | null = null;
    let nextPoll: number;
    let expiry: number;

    async function poll() {
      if (document.hidden || request) return;
      const controller = new AbortController();
      request = controller;
      const expires = performance.now() + poseFreshMs;
      const timeout = window.setTimeout(() => controller.abort(), poseFreshMs);
      try {
        const response = await fetch('/api/robot/pose', { cache: 'no-store', signal: controller.signal });
        if (!response.ok) throw new Error();
        const sample = await response.json();
        if (request !== controller) return;
        const remaining = expires - performance.now();
        window.clearTimeout(expiry);
        setFrameMismatch(sample.mode === mode && sample.status === 'unavailable' && sample.reason === 'coordinate_frame');
        if (sample.status === 'live' && sample.mode === mode && isPose(sample.pose) && remaining > 0) {
          setReading({ pose: sample.pose, mode, expires });
          expiry = window.setTimeout(() => setReading(null), remaining);
        } else {
          setReading(null);
        }
      } catch {
        if (request === controller) {
          setReading(null);
          setFrameMismatch(false);
        }
      } finally {
        window.clearTimeout(timeout);
        if (request === controller) {
          request = null;
          nextPoll = window.setTimeout(poll, 400);
        }
      }
    }

    function cancel() {
      window.clearTimeout(nextPoll);
      window.clearTimeout(expiry);
      request?.abort();
      request = null;
    }
    function visibilityChanged() {
      cancel();
      setReading(null);
      setFrameMismatch(false);
      if (!document.hidden) void poll();
    }
    void poll();
    document.addEventListener('visibilitychange', visibilityChanged);
    return () => {
      cancel();
      document.removeEventListener('visibilitychange', visibilityChanged);
    };
  }, [enabled, mode]);
  return { currentPose: enabled && reading?.mode === mode && performance.now() < reading.expires ? reading : null, frameMismatch };
}

export default function Setup({ state, online, visible, onSave, onMove, onStop, onConfigMode }: Props) {
  // Keep individual edits while allowing untouched fields to follow server updates.
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [editingPoints, setEditingPoints] = useState(false);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<{ text: string; failed: boolean } | null>(null);
  const [sendingPoint, setSendingPoint] = useState<string | null>(null);
  const [stopping, setStopping] = useState(false);
  const [moveError, setMoveError] = useState('');
  const [changingMode, setChangingMode] = useState(false);
  const [modeError, setModeError] = useState('');
  const { currentPose, frameMismatch } = useLivePose(visible && online, state.mode);
  const pendingPoints = Object.keys(edits).some(key => key.startsWith('P'));
  const dirty = (editingPoints && pendingPoints) || edits.conveyor !== undefined || edits.firebase !== undefined;
  const unsaved = dirty || pendingPoints;
  const automatic = state.mode === 'hardware' && state.automatic_orders;
  const held = state.config_pause === 'paused';
  const pending = state.config_pause === 'pending';
  const stationary = !state.active && ['stopped', 'fault'].includes(state.phase);
  const canEdit = online && stationary && (!automatic || held);
  const disabled = !canEdit || saving || changingMode || sendingPoint !== null || stopping;
  const config = state.config;
  const supportedPoints = points.filter(([name]) => name in config.points);
  const hasBowCycle = 'P16' in config.points;
  const conveyor = edits.conveyor ?? String(config.conveyor_do);
  const firebase = (edits.firebase ?? String(config.firebase_enabled)) === 'true';
  const activePoint = state.manual_point;
  const result = state.manual_result;
  const motionError = moveError || (result?.status === 'failed' ? state.error || 'เคลื่อนที่ไป ' + result.point + ' ไม่สำเร็จ' : '');

  async function changeConfigMode(action: 'pause' | 'resume') {
    if (action === 'resume' && unsaved) return;
    setChangingMode(true);
    setModeError('');
    try {
      await onConfigMode(action);
      if (action === 'resume') setEditingPoints(false);
    } catch (error) {
      setModeError(error instanceof Error ? error.message : 'เปลี่ยนโหมดสถานีไม่สำเร็จ');
    } finally {
      setChangingMode(false);
    }
  }

  function hasPendingPose(point: string) {
    const sources = point === 'P17' ? ['P11', 'P16'] : [point];
    return sources.some(name => axes.some(axis => edits[name + axis] !== undefined));
  }

  function motionStatus() {
    if (activePoint) {
      return state.phase === 'stopping' ? 'กำลังจบคำสั่งไป ' + activePoint : 'กำลังเคลื่อนไป ' + activePoint;
    }
    if (sendingPoint) return 'กำลังส่งคำสั่งไป ' + sendingPoint;
    if (result?.status === 'completed') return 'เคลื่อนถึง ' + result.point + ' แล้ว';
    if (result?.status === 'stopped') return 'หยุดการเคลื่อนที่ไป ' + result.point + ' แล้ว';
    return '';
  }

  async function moveTo(point: string) {
    if (disabled || !config.points[point] || hasPendingPose(point)) return;
    setMoveError('');
    setSendingPoint(point);
    try {
      await onMove(point);
    } catch (error) {
      setMoveError(error instanceof Error ? error.message : 'ส่งคำสั่งเคลื่อนที่ไม่สำเร็จ');
    } finally {
      setSendingPoint(null);
    }
  }

  async function stopMove() {
    setMoveError('');
    setStopping(true);
    try {
      await onStop();
    } catch (error) {
      setMoveError(error instanceof Error ? error.message : 'ส่งคำสั่งหยุดไม่สำเร็จ');
    } finally {
      setStopping(false);
    }
  }

  function edit(key: string, value: string, initial: string) {
    setMessage(null);
    setEdits(previous => {
      const next = { ...previous };
      if (value === initial) delete next[key];
      else next[key] = value;
      return next;
    });
  }

  function coordinate(name: string, axis: number) {
    const draft = editingPoints ? edits[name + axes[axis]] : undefined;
    return draft ?? String(config.points[name]?.[axis] ?? '');
  }

  function copyPose(name: string) {
    if (disabled || !editingPoints || name === 'P17' || document.hidden || !currentPose || performance.now() >= currentPose.expires) return;
    const { pose } = currentPose;
    const saved = config.points[name];
    setEdits(previous => {
      const next = { ...previous };
      axes.forEach((axis, i) => {
        if (pose[i] === saved?.[i]) delete next[name + axis];
        else next[name + axis] = String(pose[i]);
      });
      return next;
    });
    const same = saved && pose.every((value, i) => saved[i] === value);
    setMessage({ text: same ? `พิกัดปัจจุบันตรงกับ ${name} ที่บันทึกไว้` : `ใส่พิกัดปัจจุบันใน ${name} แล้ว · กดบันทึกเพื่อยืนยัน`, failed: false });
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (disabled || !dirty) return;
    const failField = (key: string, text: string) => {
      setMessage({ text, failed: true });
      (event.currentTarget.elements.namedItem(key) as HTMLInputElement | null)?.focus();
    };
    const channel = Number(conveyor);
    if (!Number.isInteger(channel) || channel < 1 || channel > 24 || channel === 9 || channel === 10) {
      failField('conveyor', 'เลือก DO สายพานตั้งแต่ 1 ถึง 24 ยกเว้น DO9 และ DO10');
      return;
    }
    const poses: StationConfig['points'] = {};
    for (const [name] of supportedPoints) {
      if (name === 'P17') continue;
      const values = axes.map((_, index) => coordinate(name, index).trim());
      if (values.every(value => value === '')) {
        poses[name] = null;
        continue;
      }
      const invalid = values.findIndex(value => !value || !Number.isFinite(Number(value)));
      if (invalid >= 0) {
        failField(name + axes[invalid], 'กรอกพิกัด ' + name + ' ให้ครบทั้งสี่แกน หรือเว้นว่างทั้งจุด');
        return;
      }
      poses[name] = [Number(values[0]), Number(values[1]), Number(values[2]), Number(values[3])];
    }
    setSaving(true);
    try {
      await onSave({ points: poses, conveyor_do: channel, firebase_enabled: firebase });
      setEdits(previous => editingPoints ? {} : Object.fromEntries(Object.entries(previous).filter(([key]) => key.startsWith('P'))));
      setMessage({ text: editingPoints ? 'บันทึกพิกัดและการตั้งค่าแล้ว' : 'บันทึกการตั้งค่าสถานีแล้ว', failed: false });
    } catch (error) {
      setMessage({ text: error instanceof Error ? error.message : 'บันทึกการตั้งค่าไม่สำเร็จ', failed: true });
    } finally {
      setSaving(false);
    }
  }

  return (
    <form id="settings-form" onSubmit={submit} className="min-w-0 space-y-5">
      <section className={card + ' p-4 sm:p-5'} aria-labelledby="current-pose-title">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h2 id="current-pose-title" className="flex items-center gap-2 text-base font-bold text-slate-800 dark:text-white">
            <Crosshair size={18} className="text-blue-600" aria-hidden="true" />
            {state.mode === 'hardware' ? 'พิกัดแขนกลปัจจุบัน' : 'พิกัดปัจจุบันของตัวจำลอง'}
          </h2>
          <span role="status" className={'flex items-center gap-1.5 text-xs font-semibold ' + (currentPose ? 'text-emerald-700 dark:text-emerald-400' : 'text-slate-500')}>
            <span aria-hidden="true" className={'h-2 w-2 rounded-full ' + (currentPose ? 'bg-emerald-500' : 'bg-slate-400')} />
            {currentPose ? 'อัปเดตสด' : !online ? 'ติดต่อ backend ไม่ได้' : frameMismatch ? 'เลือก User 0 / Tool 0 บน MG400 เพื่ออ่านพิกัด' : state.mode === 'hardware' ? 'รอพิกัดจาก MG400' : 'รอพิกัดจากตัวจำลอง'}
          </span>
        </div>
        <dl className="grid grid-cols-2 gap-2 sm:grid-cols-4 sm:gap-3">
          {axes.map((axis, i) => <div key={axis} className="min-w-0 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 dark:border-slate-700 dark:bg-slate-800">
            <dt className="text-xs font-semibold text-slate-500">{axis} ({axis === 'R' ? '°' : 'mm'})</dt>
            <dd title={currentPose ? String(currentPose.pose[i]) : undefined} className="mt-1 font-mono text-lg font-semibold tabular-nums text-slate-800 dark:text-slate-100">
              {currentPose ? currentPose.pose[i].toFixed(3) : '—'}
            </dd>
          </div>)}
        </dl>
      </section>
      <section className={card} aria-labelledby="station-config-title">
        <div className="flex items-center justify-between gap-3 border-b border-gray-100 px-4 py-4 dark:border-slate-700 sm:px-5">
          <h2 id="station-config-title" className="flex items-center gap-2 text-base font-bold text-slate-800 dark:text-white">
            <Sliders size={18} className="text-blue-600" aria-hidden="true" /> การตั้งค่าสถานี
          </h2>
          {!canEdit && <span className="flex items-center gap-1 text-xs font-medium text-slate-500"><Lock size={14} aria-hidden="true" /> {online ? 'ล็อกการแก้ไข' : 'ขาดการเชื่อมต่อ'}</span>}
        </div>
        {automatic && <div className="flex flex-wrap items-center justify-between gap-3 border-b border-gray-100 px-4 py-3.5 dark:border-slate-700 sm:px-5">
          <div role="status" className="text-sm text-slate-700 dark:text-slate-200">
            {pending ? (state.active ? `รอออเดอร์ ${state.active.order_id} จบก่อนพักเพื่อตั้งค่า` : 'กำลังพักแขนกลเพื่อตั้งค่า…')
              : held ? (activePoint ? `กำลังเคลื่อนไป ${activePoint} ในโหมดตั้งค่า` : 'พักรับออเดอร์และคำสั่ง Maintenance แล้ว')
              : stationary ? 'สถานีหยุดอยู่ เลือกพักเพื่อตั้งค่าหรือกลับไปรับออเดอร์'
              : 'พักสถานีเพื่อแก้ไขพิกัดและการตั้งค่า'}
          </div>
          <div className="flex flex-wrap gap-2">
            {!held && <button id="config-pause" type="button" onClick={() => void changeConfigMode('pause')}
              disabled={!online || changingMode || pending || saving}
              className="inline-flex min-h-10 items-center justify-center gap-2 rounded-lg bg-amber-100 px-3 py-2 text-sm font-bold text-amber-900 hover:bg-amber-200 disabled:opacity-50">
              <Pause size={16} aria-hidden="true" />{pending ? 'รอพักสถานี' : 'พักแขนกลเพื่อตั้งค่า'}
            </button>}
            {stationary && !pending && <button id="config-resume" type="button" onClick={() => void changeConfigMode('resume')}
              disabled={!online || changingMode || saving || sendingPoint !== null || stopping || unsaved}
              className="inline-flex min-h-10 items-center justify-center gap-2 rounded-lg bg-blue-900 px-3 py-2 text-sm font-bold text-white hover:bg-blue-950 disabled:opacity-50">
              <Play size={16} aria-hidden="true" />กลับไปรับออเดอร์
            </button>}
          </div>
          {stationary && unsaved && <div className="flex w-full flex-wrap items-center gap-2 text-xs">
            <span className="text-amber-800">บันทึกหรือยกเลิกค่าที่แก้ไขก่อนกลับไปรับออเดอร์</span>
            <button type="button" disabled={saving || changingMode} onClick={() => { setEdits({}); setMessage(null); }}
              className="rounded px-2 py-1 font-semibold text-blue-900 underline hover:bg-blue-50 disabled:opacity-50">
              ยกเลิกการแก้ไข
            </button>
          </div>}
          {modeError && <p role="alert" className="w-full text-sm font-semibold text-red-700">{modeError}</p>}
        </div>}
        <div className="grid gap-4 p-4 sm:p-5 lg:grid-cols-2">
          <div className="flex min-w-0 items-center gap-3 rounded-xl border border-slate-200 bg-slate-50 p-4 dark:border-slate-700 dark:bg-slate-800">
            <Zap className="shrink-0 text-amber-600" size={20} aria-hidden="true" />
            <div className="min-w-0 flex-1">
              <label htmlFor="conveyor-do" className="text-sm font-bold text-slate-800 dark:text-white">เอาต์พุตสายพาน</label>
              <p className="mt-1 text-xs text-slate-500">DO9 ใช้ดูดชิ้นงาน · DO10 ใช้ปล่อย</p>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              <span className="text-xs font-bold text-slate-500">DO</span>
              <input id="conveyor-do" name="conveyor" type="number" step="1" min="1" max="24" required
                disabled={disabled} className={input + ' max-w-[4rem]'} value={conveyor}
                onChange={e => edit('conveyor', e.target.value, String(config.conveyor_do))} />
            </div>
          </div>
          <label className="flex min-w-0 items-center gap-3 rounded-xl border border-slate-200 bg-slate-50 p-4 dark:border-slate-700 dark:bg-slate-800" htmlFor="firebase-enabled">
            <Cloud className="shrink-0 text-blue-600" size={20} aria-hidden="true" />
            <span className="min-w-0 flex-1">
              <span className="block text-sm font-bold text-slate-800 dark:text-white">รับออเดอร์จาก Firebase</span>
              <span className="mt-1 block break-all font-mono text-xs text-slate-500">/robot_queue/latest.json</span>
            </span>
            <span className="relative inline-flex shrink-0 items-center">
              <input id="firebase-enabled" name="firebase" type="checkbox" role="switch" className="peer absolute inset-0 z-10 h-full w-full cursor-pointer opacity-0 disabled:cursor-not-allowed"
                checked={firebase} disabled={disabled} onChange={e => edit('firebase', String(e.target.checked), String(config.firebase_enabled))} />
              <span aria-hidden="true" className="h-6 w-11 rounded-full bg-slate-300 transition peer-checked:bg-blue-600 peer-focus-visible:ring-2 peer-focus-visible:ring-blue-500 peer-focus-visible:ring-offset-2 peer-disabled:opacity-50" />
              <span aria-hidden="true" className="pointer-events-none absolute left-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform peer-checked:translate-x-5" />
            </span>
          </label>
        </div>
      </section>
      <section className={card} aria-labelledby="coordinates-title">
        <div className={`flex flex-wrap items-center justify-between gap-2 rounded-t-xl bg-white px-4 py-4 dark:bg-slate-900 sm:px-5 ${activePoint ? 'sticky top-0 z-10 shadow-sm' : ''}`}>
          <div>
            <h2 id="coordinates-title" className="flex items-center gap-2 text-base font-bold text-slate-800 dark:text-white">
              <MapPin size={18} className="text-blue-600" aria-hidden="true" /> พิกัดแขนกล P1–{supportedPoints[supportedPoints.length - 1]?.[0]}
            </h2>
            <p className="mt-1 text-xs leading-relaxed text-slate-500">จุดหยิบ P1–P9 อยู่เหนือชิ้นงาน 10 มม. · พิกัดอ้างอิง User 0 / Tool 0</p>
            <p className="mt-1 text-xs text-slate-700 dark:text-slate-300">{state.mode === 'hardware' ? 'ปุ่ม “ไป” จะขยับแขนกลจริงไปยังพิกัดที่บันทึกไว้ทันที' : 'ปุ่ม “ไป” จะจำลองการเคลื่อนไปยังพิกัดที่บันทึกไว้'}</p>
          </div>
          <label className="ml-auto inline-flex shrink-0 items-center gap-2 text-sm font-semibold text-slate-700 dark:text-slate-100" htmlFor="edit-points">
            แก้ไขพิกัด
            <span className="relative inline-flex shrink-0">
              <input id="edit-points" type="checkbox" role="switch" aria-controls="points-body"
                className="peer absolute inset-0 z-10 h-full w-full cursor-pointer opacity-0 disabled:cursor-not-allowed"
                checked={editingPoints} disabled={disabled} onChange={e => { setEditingPoints(e.target.checked); setMessage(null); }} />
              <span aria-hidden="true" className="h-6 w-11 rounded-full bg-slate-300 transition peer-checked:bg-blue-600 peer-focus-visible:ring-2 peer-focus-visible:ring-blue-500 peer-focus-visible:ring-offset-2 peer-disabled:opacity-50" />
              <span aria-hidden="true" className="pointer-events-none absolute left-0.5 top-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform peer-checked:translate-x-5" />
            </span>
          </label>
          {activePoint && <button type="button" disabled={stopping || state.phase === 'stopping'} onClick={() => void stopMove()}
            className="inline-flex min-h-10 items-center gap-2 rounded-lg bg-red-700 px-3 text-sm font-bold text-white hover:bg-red-800 disabled:opacity-60">
            <Square size={14} fill="currentColor" aria-hidden="true" />หยุดการเคลื่อนที่
          </button>}
          <div role="status" aria-live="polite" className="w-full text-sm font-semibold text-blue-800 empty:hidden dark:text-blue-300">{motionStatus()}</div>
          {!editingPoints && pendingPoints && <p role="status" className="w-full text-xs text-amber-700 dark:text-amber-400">กำลังแสดงพิกัดที่บันทึกไว้ เปิด “แก้ไขพิกัด” เพื่อกลับไปแก้ไขค่าที่ค้างอยู่</p>}
          {motionError && <p role="alert" className="w-full break-words text-sm font-semibold text-red-700 dark:text-red-400">{motionError}</p>}
        </div>
        <table className="block w-full border-collapse text-left md:table">
          <thead className="hidden bg-slate-50 text-xs font-semibold text-slate-500 dark:bg-slate-800 md:table-header-group">
            <tr className="border-y border-slate-200 dark:border-slate-700">
              <th scope="col" className="px-4 py-2.5 sm:px-5">จุดและหน้าที่</th>
              {axes.map(axis => <th key={axis} scope="col" className="px-2 py-2.5 text-right last:pr-5">{axis} ({axis === 'R' ? '°' : 'mm'})</th>)}
              <th scope="col" className="px-4 py-2.5 text-right">จัดการจุด</th>
            </tr>
          </thead>
          <tbody id="points-body" className="block divide-y divide-gray-100 dark:divide-slate-700 md:table-row-group">
            {supportedPoints.map(([name, source, role]) => (
              <tr key={name} className="grid grid-cols-4 gap-2 px-4 py-3 hover:bg-slate-50/70 dark:hover:bg-slate-800/60 md:table-row">
                <th scope="row" className="col-span-4 text-left font-normal md:px-5 md:py-2.5">
                  <span className="mr-2 inline-block font-mono text-sm font-bold text-blue-800 dark:text-blue-300">{name}</span>
                  <span className="text-xs text-slate-700 dark:text-slate-300">{name === 'P13' && !hasBowCycle ? 'จุดผ่านระหว่าง P14 กับ P11 เมื่อวางครบทั้งออเดอร์' : role}</span>
                  {source && source !== name && <span className="ml-2 inline-block text-[11px] text-slate-500">จาก {source} ในภาพ</span>}
                </th>
                {axes.map((axis, i) => (
                  <td key={axis} className="min-w-0 md:w-[11%] md:px-2 md:py-2">
                    <label className="block">
                      <span className="mb-1 block text-[10px] font-semibold text-slate-500 md:hidden">{axis} ({axis === 'R' ? '°' : 'mm'})</span>
                      <input type="number" step="any" name={name + axis} aria-label={name + ' ' + axis} data-point={name}
                        className={input} readOnly={name === 'P17'} disabled={disabled || !editingPoints || name === 'P17'} placeholder="—" value={coordinate(name, i)} title={coordinate(name, i)}
                        onChange={e => edit(name + axis, e.target.value, String(config.points[name]?.[i] ?? ''))} />
                    </label>
                  </td>
                ))}
                <td className="col-span-4 text-right md:px-4 md:py-2">
                  <div className="flex flex-wrap justify-end gap-2">
                    <button type="button" disabled={disabled || hasPendingPose(name) || !config.points[name]}
                      onClick={() => void moveTo(name)} aria-label={'ไป ' + name}
                      title={!config.points[name] ? 'ยังไม่มีพิกัดที่บันทึก' : undefined}
                      className="inline-flex min-h-9 items-center justify-center gap-1.5 whitespace-nowrap rounded-lg border border-blue-200 px-2.5 text-sm font-bold text-blue-800 hover:bg-blue-50 focus-visible:outline-blue-600 disabled:cursor-not-allowed disabled:opacity-45 dark:text-blue-300">
                      <Navigation size={14} aria-hidden="true" /> ไป {name}
                    </button>
                    {name !== 'P17' && <button type="button" onClick={() => copyPose(name)} disabled={disabled || !editingPoints || !currentPose}
                      aria-label={'ใช้พิกัดนี้แก้ไข ' + name} title={'คัดลอก X/Y/Z/R ปัจจุบันลงใน ' + name}
                      className="inline-flex min-h-9 items-center justify-center gap-1.5 whitespace-nowrap rounded-lg border border-slate-300 px-2.5 text-sm font-semibold text-slate-700 hover:bg-slate-100 focus-visible:outline-blue-600 disabled:cursor-not-allowed disabled:opacity-45 dark:border-slate-600 dark:text-slate-200 dark:hover:bg-slate-800">
                      <Copy size={14} aria-hidden="true" /> ใช้พิกัดนี้แก้ไข
                    </button>}
                  </div>
                  {hasPendingPose(name) && <span className="mt-1 block text-xs text-amber-700 dark:text-amber-400">
                    {name === 'P17' ? 'บันทึกพิกัด P11 และ P16 ก่อนเคลื่อนที่' : 'บันทึกก่อนเคลื่อนที่'}
                  </span>}
                  {name === 'P17' && !config.points.P17 && !hasPendingPose(name) && <span className="mt-1 block text-xs text-slate-500">กรอกและบันทึก P11 กับ P16 ให้ครบ</span>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-gray-100 px-4 py-4 dark:border-slate-700 sm:px-5">
          <div className="min-w-0 text-xs">
            {message ? (
              <p role={message.failed ? 'alert' : 'status'} className={'flex items-center gap-1.5 ' + (message.failed ? 'text-red-700 dark:text-red-400' : 'text-emerald-700 dark:text-emerald-400')}>
                {!message.failed && <CheckCircle2 size={15} aria-hidden="true" />}{message.text}
              </p>
            ) : dirty && <p className="text-amber-700 dark:text-amber-400">มีการแก้ไขที่ยังไม่ได้บันทึก</p>}
          </div>
          <button id="save-settings" type="submit" disabled={disabled || !dirty}
            className="inline-flex items-center justify-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-bold text-white transition hover:bg-blue-700 focus-visible:outline-blue-500 disabled:cursor-not-allowed disabled:opacity-45">
            <Save size={16} aria-hidden="true" /> {saving ? 'กำลังบันทึก…' : 'บันทึกพิกัดและการตั้งค่า'}
          </button>
        </div>
      </section>
    </form>
  );
}
