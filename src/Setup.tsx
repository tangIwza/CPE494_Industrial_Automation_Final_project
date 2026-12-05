import { useState, type FormEvent } from 'react';
import { CheckCircle2, Cloud, Lock, MapPin, Navigation, Save, Sliders, Square, Zap } from 'lucide-react';
import type { StationConfig, StationState } from './types';

type Props = {
  state: StationState;
  online: boolean;
  onSave: (config: StationConfig) => Promise<void>;
  onMove: (point: string) => Promise<void>;
  onStop: () => Promise<void>;
};

const axes = ['X', 'Y', 'Z', 'R'] as const;
const points = [
  ['P1', 'P1', 'หยิบช่อง 1 · จุดแรก'],
  ['P2', 'P2', 'หยิบช่อง 1 · จุดที่สอง'],
  ['P3', 'P3', 'หยิบช่อง 2 · จุดแรก'],
  ['P4', 'P5', 'หยิบช่อง 2 · จุดที่สอง'],
  ['P5', 'P6', 'หยิบช่อง 3 · จุดแรก'],
  ['P6', 'P7', 'หยิบช่อง 3 · จุดที่สอง'],
  ['P7', 'P8', 'หยิบช่อง 4'],
  ['P8', 'P9', 'หยิบช่อง 5'],
  ['P9', 'P10', 'หยิบช่อง 6'],
  ['P10', 'P11', 'วางชิ้นงานและเปิด DO10'],
  ['P11', 'P12', 'ผ่านก่อน P12 และกลับมาเปิดสายพาน'],
  ['P12', 'P13', 'ค้าง 1 วินาทีแล้วกลับ P11'],
  ['P13', 'P14 เดิม', 'ผ่านก่อนไปหยิบโบว์ หลังหยิบโบว์ และหลังปล่อยโบว์'],
  ['P14', 'P14', 'ผ่านก่อนและหลังวางที่ P10 ทุกชิ้น'],
  ['P15', '', 'เข้าจากเหนือ P15 10 มม. แล้วลงตรงถึงจุดดูดโบว์ด้วย DO9'],
  ['P16', '', 'ปล่อยโบว์ด้วย DO10 ไป P13 ที่ 30% แล้วไป P11 ที่ 100%'],
  ['P17', '', 'จุดผ่านก่อนปล่อยโบว์ ใช้ X/Y/Z จาก P11 และ R จาก P16 ที่บันทึกไว้'],
] as const;

const card = 'min-w-0 rounded-xl border border-gray-200 bg-white shadow-sm dark:border-slate-700 dark:bg-slate-900';
const input = 'h-9 w-full rounded-lg border border-slate-300 bg-white px-2.5 text-right font-mono text-sm text-slate-800 tabular-nums focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20 disabled:cursor-not-allowed disabled:bg-slate-50 disabled:text-slate-500 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-100 dark:disabled:bg-slate-800';

export default function Setup({ state, online, onSave, onMove, onStop }: Props) {
  // Keep individual edits while allowing untouched fields to follow server updates.
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<{ text: string; failed: boolean } | null>(null);
  const [sendingPoint, setSendingPoint] = useState<string | null>(null);
  const [stopping, setStopping] = useState(false);
  const [moveError, setMoveError] = useState('');
  const dirty = Object.keys(edits).length > 0;
  const canEdit = online && !state.active && ['stopped', 'fault'].includes(state.phase);
  const disabled = !canEdit || saving || sendingPoint !== null || stopping;
  const config = state.config;
  const supportedPoints = points.filter(([name]) => name in config.points);
  const hasBowCycle = 'P16' in config.points;
  const conveyor = edits.conveyor ?? String(config.conveyor_do);
  const firebase = (edits.firebase ?? String(config.firebase_enabled)) === 'true';
  const activePoint = state.manual_point;
  const result = state.manual_result;
  const motionError = moveError || (result?.status === 'failed' ? state.error || 'เคลื่อนที่ไป ' + result.point + ' ไม่สำเร็จ' : '');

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
    return edits[name + axes[axis]] ?? String(config.points[name]?.[axis] ?? '');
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
      setEdits({});
      setMessage({ text: 'บันทึกพิกัดและการตั้งค่าแล้ว', failed: false });
    } catch (error) {
      setMessage({ text: error instanceof Error ? error.message : 'บันทึกการตั้งค่าไม่สำเร็จ', failed: true });
    } finally {
      setSaving(false);
    }
  }

  return (
    <form id="settings-form" onSubmit={submit} className="min-w-0 space-y-5">
      <section className={card} aria-labelledby="station-config-title">
        <div className="flex items-center justify-between gap-3 border-b border-gray-100 px-4 py-4 dark:border-slate-700 sm:px-5">
          <h2 id="station-config-title" className="flex items-center gap-2 text-base font-bold text-slate-800 dark:text-white">
            <Sliders size={18} className="text-blue-600" aria-hidden="true" /> การตั้งค่าสถานี
          </h2>
          {!canEdit && <span className="flex items-center gap-1 text-xs font-medium text-slate-500"><Lock size={14} aria-hidden="true" /> {online ? 'หยุดระบบเพื่อแก้ไข' : 'ขาดการเชื่อมต่อ'}</span>}
        </div>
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
          {activePoint && <button type="button" disabled={stopping || state.phase === 'stopping'} onClick={() => void stopMove()}
            className="inline-flex min-h-10 items-center gap-2 rounded-lg bg-red-700 px-3 text-sm font-bold text-white hover:bg-red-800 disabled:opacity-60">
            <Square size={14} fill="currentColor" aria-hidden="true" />หยุดการเคลื่อนที่
          </button>}
          <div role="status" aria-live="polite" className="w-full text-sm font-semibold text-blue-800 empty:hidden dark:text-blue-300">{motionStatus()}</div>
          {motionError && <p role="alert" className="w-full break-words text-sm font-semibold text-red-700 dark:text-red-400">{motionError}</p>}
        </div>
        <table className="block w-full border-collapse text-left md:table">
          <thead className="hidden bg-slate-50 text-xs font-semibold text-slate-500 dark:bg-slate-800 md:table-header-group">
            <tr className="border-y border-slate-200 dark:border-slate-700">
              <th scope="col" className="px-4 py-2.5 sm:px-5">จุดและหน้าที่</th>
              {axes.map(axis => <th key={axis} scope="col" className="px-2 py-2.5 text-right last:pr-5">{axis} ({axis === 'R' ? '°' : 'mm'})</th>)}
              <th scope="col" className="px-4 py-2.5 text-right">เคลื่อนที่</th>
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
                  <td key={axis} className="min-w-0 md:w-[13%] md:px-2 md:py-2">
                    <label className="block">
                      <span className="mb-1 block text-[10px] font-semibold text-slate-500 md:hidden">{axis} ({axis === 'R' ? '°' : 'mm'})</span>
                      <input type="number" step="any" name={name + axis} aria-label={name + ' ' + axis} data-point={name}
                        className={input} readOnly={name === 'P17'} disabled={disabled || name === 'P17'} placeholder="—" value={coordinate(name, i)}
                        onChange={e => edit(name + axis, e.target.value, String(config.points[name]?.[i] ?? ''))} />
                    </label>
                  </td>
                ))}
                <td className="col-span-4 text-right md:px-4 md:py-2">
                  <button type="button" disabled={disabled || hasPendingPose(name) || !config.points[name]}
                    onClick={() => void moveTo(name)} aria-label={'ไป ' + name}
                    title={!config.points[name] ? 'ยังไม่มีพิกัดที่บันทึก' : undefined}
                    className="inline-flex min-h-9 items-center justify-center gap-1.5 whitespace-nowrap rounded-lg border border-blue-200 px-2.5 text-sm font-bold text-blue-800 hover:bg-blue-50 focus-visible:outline-blue-600 disabled:cursor-not-allowed disabled:opacity-45 dark:text-blue-300">
                    <Navigation size={14} aria-hidden="true" /> ไป {name}
                  </button>
                  {hasPendingPose(name) && <span className="mt-1 block text-xs text-amber-700 dark:text-amber-400">
                    {name === 'P17' ? 'บันทึกการแก้ไข P11 หรือ P16 เพื่ออัปเดต P17' : 'บันทึกก่อนเคลื่อนที่'}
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
