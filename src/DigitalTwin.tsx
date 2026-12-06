import { useEffect, useRef, useState } from 'react';
import { Activity, Box, Crosshair, Layers, Minus, Move, Plus, RotateCw, SlidersHorizontal, Square } from 'lucide-react';
import TwinScene from './TwinScene';
import { bagPressStage } from './twinBag';
import { useTwinTelemetry, type TwinPayload } from './useTwinTelemetry';
import type { Pose, StationConfig, StationState } from './types';

type Space = 'cartesian' | 'joint';
type Props = { state: StationState | null; online: boolean };
const cartesianAxes = ['X', 'Y', 'Z', 'R'];
const jointAxes = ['J1', 'J2', 'J3', 'J4'];
const emptyPoints: StationConfig['points'] = {};
const card = 'min-w-0 rounded-xl border border-gray-200 bg-white shadow-sm';
const axisButton = 'inline-flex h-10 w-full items-center justify-center gap-1 rounded-lg border font-mono text-sm font-semibold tabular-nums transition focus-visible:outline-blue-500 disabled:cursor-not-allowed disabled:opacity-40';
const feedbackReasons: Record<string, string> = {
  connection: 'ติดต่อระบบ feedback ไม่ได้', coordinate_frame: 'ตรวจสอบ User 0 / Tool 0 ที่คอนโทรลเลอร์',
  invalid_feedback: 'ข้อมูลพิกัดหรือข้อต่อไม่สมบูรณ์', stale: 'ยังไม่ได้รับเฟรมใหม่', hidden: 'พักการอ่านข้อมูล',
  waiting: 'กำลังรอข้อมูลจากสถานี', unreachable: 'พิกัดอยู่นอกช่วงจำลอง'
};

function positionValue(value: number | undefined) {
  if (value === undefined || !Number.isFinite(value)) return '—';
  return (Math.abs(value) < .05 ? 0 : value).toFixed(1);
}

function JogCard({ space, values, disabled, onStep }: {
  space: Space; values: Pose | null; disabled: boolean;
  onStep: (space: Space, axis: string, step: number) => void;
}) {
  const [increment, setIncrement] = useState(1);
  const joint = space === 'joint';
  const axes = joint ? jointAxes : cartesianAxes;
  const Icon = joint ? RotateCw : Move;
  return <section className={card + ' p-4 sm:p-5'} aria-label={joint ? 'Joint Move' : 'Cartesian Jog'}>
    <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
      <h2 className="flex items-center gap-2 font-bold text-slate-900"><Icon size={18} className="text-blue-700" />
        {joint ? 'Joint Move' : 'Cartesian Jog'}
      </h2>
      <label className="flex items-center gap-2 text-xs font-medium text-slate-600">
        ก้าวต่อครั้ง
        <select aria-label={joint ? 'ก้าวต่อครั้ง Joint Move' : 'ก้าวต่อครั้ง Cartesian Jog'}
          value={increment} onChange={e => setIncrement(Number(e.target.value))}
          className="h-8 rounded-md border border-slate-300 bg-white px-2 text-sm font-semibold text-slate-800">
          {[1, 5, 10].map(n => <option key={n} value={n}>{n}{joint ? '°' : ' mm / °'}</option>)}
        </select>
      </label>
    </div>
    <div className="grid grid-cols-4 gap-2">
      {axes.map((axis, index) => <div key={axis} className="min-w-0 space-y-1.5">
        <div className="mb-2 text-center">
          <span className="block text-xs font-bold text-slate-700">{axis}</span>
          <span className="font-mono text-xs tabular-nums text-slate-500">{positionValue(values?.[index])}{joint || axis === 'R' ? '°' : ' mm'}</span>
        </div>
        {[1, -1].map(sign => {
          const positive = sign > 0;
          const label = axis + (positive ? '+' : '−');
          const Icon = positive ? Plus : Minus;
          return <button key={sign} type="button" disabled={disabled} aria-label={label}
            onClick={() => onStep(space, axis.toLowerCase(), sign * increment)}
            className={axisButton + (positive ? ' border-blue-200 bg-blue-50 text-blue-900 hover:bg-blue-100' : ' border-slate-200 bg-white text-slate-700 hover:bg-slate-50')}>
            <span>{axis}</span><Icon aria-hidden="true" size={13} strokeWidth={2.5} />
          </button>;
        })}
      </div>)}
    </div>
  </section>;
}

function payloadDescription(payload?: TwinPayload) {
  if (!payload) return 'รอข้อมูลจากสถานี';
  if (payload.uncertain) return 'ไม่ทราบตำแหน่งชิ้นงาน';
  if (payload.bow === 'tool') return 'กำลังถือโบว์จาก P15';
  if (payload.held) return 'กำลังถืออัญมณีจาก ' + payload.held;
  return 'หัวจับว่าง';
}

function Readout({ title, values, axes, joint = false }: { title: string; values: Pose | null; axes: string[]; joint?: boolean }) {
  return <div>
    <h3 className="mb-2 text-sm font-bold text-slate-800">{title}</h3>
    <dl className="grid grid-cols-2 gap-2">
      {axes.map((axis, i) => <div key={axis} className={joint ? 'rounded-lg border border-slate-200 px-3 py-2' : 'rounded-lg bg-slate-100 px-3 py-2.5'}>
        <dt className="text-xs font-semibold text-slate-600">{axis} <span className="font-normal">{joint || axis === 'R' ? '(°)' : '(mm)'}</span></dt>
        <dd className={'mt-0.5 font-mono font-semibold tabular-nums text-slate-900 ' + (joint ? 'text-base' : 'text-xl')}>{positionValue(values?.[i])}</dd>
      </div>)}
    </dl>
  </div>;
}

export default function DigitalTwin({ state, online }: Props) {
  const { reading, snapshot, live, ageMs, receivedAt, reason } = useTwinTelemetry(state?.mode);
  const [speed, setSpeed] = useState(20);
  const [sent, setSent] = useState<{ id: string; acknowledgedAt: number | null } | null>(null);
  const [stopping, setStopping] = useState(false);
  const [message, setMessage] = useState<{ text: string; failed?: boolean } | null>(null);
  const locked = useRef(false);
  const jog = snapshot?.jog;

  useEffect(() => {
    if (!sent || !jog || sent.acknowledgedAt === null || receivedAt < sent.acknowledgedAt || jog.active_id === sent.id) return;
    const result = jog.last?.id === sent.id ? jog.last : null;
    if (result) {
      const statusText = result.status === 'completed' ? 'ขยับครบหนึ่งก้าวแล้ว' : result.status === 'stopped' ? 'หยุดก้าวแล้ว' : 'ขยับไม่สำเร็จ';
      setMessage({ text: result.error || statusText, failed: result.status === 'failed' });
    } else {
      setMessage({ text: 'สถานีจบการประมวลผลก้าวนี้แล้ว' });
    }
    locked.current = false;
    setSent(null);
  }, [sent, jog, receivedAt]);

  const measured = reading?.frame;
  const movingId = (snapshot ? jog?.active_id : measured?.jog.active_id) ?? (sent?.acknowledgedAt != null ? sent.id : null);
  const blocked = !online ? 'ติดต่อ backend ไม่ได้' : !live ? feedbackReasons[reason] || 'รอ feedback ของแขนกล'
    : sent || jog?.active_id ? 'กำลังขยับหนึ่งก้าว'
    : !jog?.available ? jog?.reason || 'สถานีกำลังใช้งานแขน' : speed === 0 ? 'ความเร็วอยู่ที่ 0%' : '';
  const payload = (snapshot ?? measured)?.payload;
  const outputs = (snapshot ?? measured)?.outputs;
  const conveyorOn = state ? outputs?.[state.config.conveyor_do] : null;
  const phaseText: Record<StationState['phase'], string> = {
    stopped: 'หยุดสถานี', idle: 'รอออเดอร์', working: 'กำลังทำออเดอร์', maintenance: 'Maintenance',
    manual: 'ควบคุมด้วยมือ', fault: 'สถานีขัดข้อง', starting: 'กำลังเริ่ม', stopping: 'กำลังหยุด'
  };

  async function post(path: string, body: object) {
    const response = await fetch('/api/robot/' + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: AbortSignal.timeout(5000)
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(typeof error.detail === 'string' ? error.detail : 'ส่งคำสั่งไม่สำเร็จ (HTTP ' + response.status + ')');
    }
  }
  async function step(space: Space, axis: string, amount: number) {
    if (blocked || locked.current || !reading || document.hidden || performance.now() - reading.measuredAt >= 1000) return;
    locked.current = true;
    const id = typeof crypto.randomUUID === 'function' ? crypto.randomUUID() : Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, '0')).join('');
    setSent({ id, acknowledgedAt: null }); setMessage(null);
    try {
      await post('jog-step', { id, space, axis, step: amount, speed_pct: speed });
      setSent({ id, acknowledgedAt: performance.now() });
    } catch (e) {
      locked.current = false; setSent(null);
      setMessage({ text: e instanceof Error ? e.message : 'ส่งคำสั่งไม่สำเร็จ', failed: true });
    }
  }
  async function stop() {
    if (!movingId || stopping) return;
    setStopping(true);
    try { await post('jog-stop', { id: movingId }); setMessage({ text: 'ส่งคำสั่งหยุดก้าวแล้ว' }); }
    catch (e) { setMessage({ text: e instanceof Error ? e.message : 'ส่งคำสั่งหยุดไม่สำเร็จ', failed: true }); }
    finally { setStopping(false); }
  }
  const indicateLive = live && online;
  const stationMode = state?.mode === 'simulation' ? 'ตัวจำลอง' : 'MG400';
  const signal = indicateLive ? (state?.mode === 'simulation' ? 'ข้อมูลจำลอง' : 'Feedback สด') : reading ? 'ข้อมูลค้าง' : 'รอข้อมูล';
  return <div className="space-y-4">
    <section className={card + ' overflow-hidden'} aria-label="สถานี MG400 สามมิติ">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-gray-100 px-4 py-3.5 sm:px-5">
        <h2 className="flex items-center gap-2 text-base font-bold text-slate-900"><Box size={19} className="text-blue-700" /> สถานี Dobot MG400</h2>
        <div className="flex items-center gap-2">
          {!indicateLive && ageMs !== null && <span className="text-xs text-slate-500">เฟรมล่าสุด {(ageMs / 1000).toFixed(1)} วินาที</span>}
          <span className={'inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-semibold ' +
            (indicateLive ? 'bg-emerald-50 text-emerald-800' : 'bg-amber-50 text-amber-800')}>
            <span className={'h-2 w-2 rounded-full ' + (indicateLive ? 'bg-emerald-500' : 'bg-amber-500')} />{signal}
          </span>
        </div>
      </div>
      <div className="grid items-start gap-4 p-3 sm:p-4 xl:grid-cols-[minmax(0,1fr)_250px]">
        <TwinScene reading={reading} live={indicateLive} payload={payload} conveyorOn={conveyorOn === true}
          points={state?.config.points ?? emptyPoints} bagStage={bagPressStage(payload, state?.active, state?.events ?? [])} />
        <aside className="grid gap-4 sm:grid-cols-2 xl:grid-cols-1" aria-label="พิกัดและมุมข้อต่อ">
          <Readout title={'พิกัด TCP · ' + stationMode} axes={cartesianAxes} values={measured?.pose ?? null} />
          <Readout title={'มุมข้อต่อ · ' + stationMode} axes={jointAxes} values={measured?.joints ?? null} joint />
        </aside>
      </div>
      <div className="flex flex-wrap items-start gap-x-6 gap-y-2 border-t border-gray-100 bg-slate-50 px-4 py-3 text-xs sm:px-5">
        <div><span className="text-slate-500">สถานี</span><strong className="ml-2">{state ? phaseText[state.phase] : '—'}</strong></div>
        {state?.active && <div><span className="text-slate-500">{state.active.order_id}</span><strong className="ml-2">{state.active.step}</strong></div>}
        <div><span className="text-slate-500">สายพาน</span><strong className="ml-2">{conveyorOn == null || !indicateLive ? '—' : conveyorOn ? 'กำลังเดิน' : 'หยุด'}</strong></div>
        <div className="flex flex-wrap items-center gap-x-2"><Layers size={14} className="text-slate-500" /><strong>{payloadDescription(payload)}</strong>
          <span className="text-slate-500">อิงจากคำสั่งหัวดูด</span></div>
        {payload && <div><span className="text-slate-500">ในถุง</span><strong className="ml-2">{payload.drops.length} ชิ้น</strong>
          {payload.bow_on_bag && <span className="ml-2 text-rose-700">ติดโบว์แล้ว</span>}</div>}
      </div>
    </section>
    <section className={card + ' flex flex-wrap items-center gap-x-5 gap-y-3 px-4 py-3 sm:px-5'} aria-label="ความเร็วและการหยุด">
      <label htmlFor="twin-speed" className="flex items-center gap-2 text-sm font-bold text-slate-900"><SlidersHorizontal size={17} className="text-blue-700" /> ความเร็ว Jog</label>
      <div className="flex min-w-[125px] flex-1 items-center gap-3 sm:max-w-xs">
        <input id="twin-speed" className="h-5 w-full cursor-pointer accent-blue-800" type="range" min="0" max="100" step="1" value={speed}
          aria-valuetext={speed + '%'} onChange={e => setSpeed(Number(e.target.value))} />
        <output htmlFor="twin-speed" className="w-12 shrink-0 text-right font-mono text-base font-bold tabular-nums">{speed}%</output>
      </div>
      <div className="ml-auto flex flex-wrap items-center gap-3">
        <span className={'inline-flex items-center gap-1.5 text-xs font-semibold ' + (blocked ? 'text-amber-800' : 'text-emerald-700')}>
          {blocked ? <Activity size={14}/> : <Crosshair size={14}/>}
          {blocked || (state?.mode === 'hardware' ? 'พร้อมขยับแขนจริง' : 'พร้อมขยับตัวจำลอง')}
        </span>
        <button type="button" disabled={!movingId || stopping} onClick={() => void stop()}
          className="inline-flex min-h-9 items-center gap-1.5 rounded-lg border border-red-300 bg-red-50 px-3 text-sm font-semibold text-red-700 disabled:opacity-40">
          <Square size={14} /> หยุดก้าว
        </button>
      </div>
    </section>
    {message && <p role={message.failed ? 'alert' : 'status'} className={'rounded-md px-3 py-2 text-sm ' + (message.failed ? 'bg-red-50 text-red-800' : 'bg-blue-50 text-blue-800')}>{message.text}</p>}
    <div className="grid gap-4 lg:grid-cols-2">
      <JogCard space="cartesian" disabled={Boolean(blocked)} values={measured?.pose ?? null} onStep={step} />
      <JogCard space="joint" disabled={Boolean(blocked)} values={measured?.joints ?? null} onStep={step} />
    </div>
  </div>;
}
