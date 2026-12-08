import { useRef, useState } from 'react';
import type { ReactNode } from 'react';
import {
  Activity, AlertTriangle, ArrowRight, CheckCircle2, ChevronRight, ClipboardList, Cpu,
  Database, FlaskConical, Gem, ListOrdered, MapPin, Play, Plus, Search,
  Send, Square, Trash2, X, Zap,
} from 'lucide-react';
import type { StationState } from './types';
import { gemSlots } from './gemSlots';

interface OperationsProps {
  state: StationState;
  online: boolean;
  onCommand: (action: 'start' | 'stop') => Promise<void>;
  onSubmitOrder: (slots: number[], orderId: string) => Promise<void>;
  page?: 'control' | 'logs';
}

const phaseText: Record<string, string> = {
  stopped: 'หยุดอยู่', starting: 'กำลังเริ่มระบบ', idle: 'รอออเดอร์', working: 'กำลังหยิบชิ้นงาน',
  manual: 'กำลังเคลื่อนไปตามจุดที่เลือก', maintenance: 'จอย Maintenance ควบคุมแขน', stopping: 'กำลังหยุด', fault: 'ระบบขัดข้อง',
};
const statusText: Record<string, string> = {
  queued: 'อยู่ในคิว', working: 'กำลังทำงาน', completed: 'เสร็จแล้ว', interrupted: 'หยุดกลางคัน', failed: 'ล้มเหลว',
};
const card = 'min-w-0 rounded-xl border border-gray-100 bg-white shadow-sm';
const buttonBase = 'inline-flex min-h-10 items-center justify-center gap-2 rounded-lg px-4 py-2 text-sm font-bold transition-colors disabled:cursor-not-allowed disabled:opacity-50';
const cell = 'px-4 py-3 align-top';

function Heading({ children, accent = 'bg-blue-500' }: { children: ReactNode; accent?: string }) {
  return <h2 className="flex items-center gap-2.5 text-sm font-bold tracking-wide text-slate-800">
    <span aria-hidden="true" className={`h-4 w-1.5 shrink-0 rounded-full ${accent}`} />
    {children}
  </h2>;
}

function badgeColor(status: string) {
  if (['completed', 'idle', 'working'].includes(status)) return 'bg-emerald-50 text-emerald-800 ring-emerald-600/20';
  if (['failed', 'fault'].includes(status)) return 'bg-red-50 text-red-800 ring-red-600/20';
  if (['starting', 'stopping', 'interrupted'].includes(status)) return 'bg-amber-50 text-amber-800 ring-amber-600/20';
  if (['queued', 'manual'].includes(status)) return 'bg-blue-50 text-blue-800 ring-blue-600/20';
  return 'bg-slate-100 text-slate-600 ring-slate-500/20';
}

function Badge({ status, children }: { status: string; children: ReactNode }) {
  return <span className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-1 text-xs font-bold ring-1 ring-inset ${badgeColor(status)}`}>
    <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-current" />{children}
  </span>;
}

function OrderLog({ state, full }: { state: StationState; full: boolean }) {
  const [search, setSearch] = useState('');
  const orders = [
    ...(state.active ? [{ ...state.active, status: 'working' }] : []),
    ...state.queue.map(order => ({ ...order, status: 'queued' })),
    ...state.history,
  ];
  const query = full ? search.trim().toLocaleLowerCase() : '';
  const matches = orders.filter(order => [order.order_id, order.source, statusText[order.status], order.status, order.slots.join(',')]
    .some(value => value?.toLocaleLowerCase().includes(query)));
  const visible = full ? matches : matches.slice(0, 5);
  const events = full ? state.events : state.events.slice(0, 5);
  return <>
    <section className={card} aria-label="คิวและประวัติออเดอร์">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-gray-100 px-4 py-4 sm:px-5">
        <Heading accent="bg-blue-900">คิวและประวัติออเดอร์</Heading>
        {full
          ? <label className="relative"><Search size={14} className="pointer-events-none absolute left-3 top-3 text-slate-400" />
              <input aria-label="ค้นหาออเดอร์" className="w-full rounded-lg border border-slate-200 bg-white py-2 pl-9 pr-3 text-sm text-slate-800" placeholder="ค้นหาเลขออเดอร์หรือสถานะ" value={search} onChange={e => setSearch(e.target.value)} />
            </label>
          : <a className="inline-flex items-center gap-1 text-xs font-bold text-blue-800 dark:text-blue-300" href="#logs">ดูทั้งหมด <ChevronRight size={14} /></a>}
      </div>
      <div className="modern-scrollbar overflow-x-auto">
        <table className="w-full min-w-[560px] text-left text-sm">
          <thead className="border-b border-gray-100 bg-slate-50 text-xs font-semibold text-slate-500">
            <tr>{['ออเดอร์', 'ลำดับช่อง', 'แหล่งข้อมูล', 'สถานะ'].map(label => <th key={label} className="px-4 py-2.5">{label}</th>)}</tr>
          </thead>
          <tbody className="divide-y divide-gray-100 text-slate-700">
            {visible.map(order => <tr key={order.seq ?? order.order_id}>
              <td className={cell}>
                <span className="break-all font-mono text-xs font-bold">{order.order_id}</span>
                {order.timestamp && <span className="mt-1 block break-all text-xs text-slate-500">{order.timestamp}</span>}
              </td>
              <td className={cell}><span className="font-mono text-xs">{order.slots.join(' → ')}</span></td>
              <td className={cell}>{order.source === 'firebase' ? 'Firebase' : 'Dashboard'}</td>
              <td className={cell}>
                <Badge status={order.status}>{statusText[order.status] || order.status}</Badge>
                {['failed', 'interrupted'].includes(order.status) && <p className="mt-1 max-w-72 text-xs leading-relaxed text-slate-600">
                  {order.item_index ? `ชิ้นที่ ${order.item_index}/${order.slots.length}` : 'ก่อนเริ่มชิ้นแรก'}
                  {order.point && ` · ${order.point}`}{order.step && ` · ${order.step}`}
                </p>}
                {order.error && <p className="mt-1 max-w-72 break-words text-xs text-red-700 dark:text-red-300">{order.error}</p>}
              </td>
            </tr>)}
          </tbody>
        </table>
      </div>
      {!visible.length && <p className="flex items-center justify-center gap-2 px-4 py-6 text-sm text-slate-500"><ClipboardList size={16} />{query ? 'ไม่พบออเดอร์ที่ค้นหา' : 'ยังไม่มีออเดอร์'}</p>}
    </section>
    <section className={`${card} p-4 sm:p-5`} aria-label="บันทึกการทำงาน">
      <Heading accent="bg-slate-500">บันทึกการทำงาน</Heading>
      {events.length ? <ol className="modern-scrollbar mt-3 max-h-96 divide-y divide-gray-100 overflow-y-auto">
        {events.map((event, index) => <li key={`${event.time}-${index}`} className="flex items-baseline gap-3 py-2 text-xs">
          <time className="shrink-0 font-mono text-slate-500" dateTime={event.time} title={event.time}>{new Date(event.time).toLocaleTimeString('th-TH', { hour12: false })}</time>
          <span className="min-w-0 break-words text-slate-700">{event.message}</span>
        </li>)}
      </ol> : <p className="mt-3 text-sm text-slate-500">ยังไม่มีบันทึก</p>}
    </section>
  </>;
}

export default function Operations({ state, online, onCommand, onSubmitOrder, page = 'control' }: OperationsProps) {
  const [draft, setDraft] = useState<number[]>([]);
  const id = useRef<string | null>(null);
  const [sending, setSending] = useState(false);
  const [command, setCommand] = useState<'start' | 'stop' | null>(null);
  const [message, setMessage] = useState<{ text: string; error: boolean } | null>(null);
  const real = state.mode === 'hardware';
  const canStart = ['stopped', 'fault'].includes(state.phase);
  const configHeld = state.config_pause === 'paused' || state.config_pause === 'pending';
  const active = state.active;

  function changeDraft(next: number[]) {
    id.current = null;
    setDraft(next);
  }
  async function submit() {
    if (!online || !draft.length || sending || configHeld) return;
    id.current ??= `TEST-${crypto.randomUUID()}`;
    const orderId = id.current;
    setSending(true);
    try {
      await onSubmitOrder([...draft], orderId);
      setMessage({ text: `ส่งออเดอร์ ${orderId} เข้าคิวแล้ว${!real && canStart ? ' · กดเริ่มระบบจำลองเพื่อเดินงาน' : ''}`, error: false });
      changeDraft([]);
    } catch (error) {
      setMessage({ text: error instanceof Error ? error.message : 'ส่งออเดอร์ไม่สำเร็จ', error: true });
    } finally {
      setSending(false);
    }
  }
  async function control(action: 'start' | 'stop') {
    setCommand(action);
    try {
      await onCommand(action);
      setMessage({ text: action === 'start' ? 'ส่งคำสั่งเริ่มระบบแล้ว' : 'ส่งคำสั่งหยุดระบบแล้ว', error: false });
    } catch (error) {
      setMessage({ text: error instanceof Error ? error.message : 'ส่งคำสั่งไม่สำเร็จ', error: true });
    } finally {
      setCommand(current => current === action ? null : current);
    }
  }

  if (page === 'logs') return <div className="space-y-4"><OrderLog state={state} full /></div>;

  return <div className="space-y-4">
    <section aria-label="ควบคุมเครื่อง" className={`${card} p-4 sm:p-5`}>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <Heading>Machine Command Panel</Heading>
        <Badge status={state.phase}><span lang="en" className="font-mono uppercase">{state.phase}</span> · {phaseText[state.phase]}</Badge>
      </div>
      <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-center">
        <div className="flex min-w-0 items-center gap-3">
          <span className={`grid h-11 w-11 shrink-0 place-items-center rounded-lg ${real ? 'bg-indigo-100 text-indigo-800' : 'bg-amber-100 text-amber-800'}`}>
            {real ? <Cpu size={23} /> : <FlaskConical size={23} />}
          </span>
          <div className="min-w-0"><span className="block text-base font-bold text-slate-800">{real ? 'ควบคุมแขนกลจริง' : 'เครื่องจำลอง'}</span>
            <span className="block text-xs text-slate-500">{!real ? 'คำสั่งจากหน้านี้ทำงานในโหมดจำลอง'
              : state.config_pause === 'pending' ? 'กำลังรอพักสถานีเพื่อตั้งค่า'
              : state.config_pause === 'paused' ? 'พักรับออเดอร์เพื่อตั้งค่า'
              : state.phase === 'maintenance' ? 'รอออกจาก Maintenance เพื่อกลับมารับออเดอร์'
              : canStart ? 'หยุดรับออเดอร์อยู่'
              : 'Dobot MG400 รับออเดอร์อัตโนมัติ'}</span>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {real && (canStart || configHeld) && <a href="#setup" className={`${buttonBase} border border-slate-200 text-blue-900 hover:bg-slate-50`}>ไปที่ตั้งค่าสถานี <ArrowRight size={15} /></a>}
          {!real && <button id="start" className={`${buttonBase} bg-emerald-600 text-white hover:bg-emerald-700`} disabled={!online || !canStart || command !== null} onClick={() => void control('start')}>
            <Play size={17} fill="currentColor" />เริ่มระบบจำลอง
          </button>}
          <button id="stop" className={`${buttonBase} bg-slate-700 text-white hover:bg-slate-800 disabled:bg-slate-200 disabled:text-slate-600`}
            disabled={!online || ['stopped', 'stopping', 'fault'].includes(state.phase) || command === 'stop'} onClick={() => void control('stop')}>
            <Square size={15} fill="currentColor" />หยุดระบบ
          </button>
        </div>
      </div>
      {state.error && <div role="alert" className="mt-3 flex items-start gap-2 rounded-lg bg-red-50 p-3 text-sm text-red-800"><AlertTriangle size={17} className="mt-0.5 shrink-0" />{state.error}</div>}
    </section>

    {message && <div role={message.error ? 'alert' : 'status'} className={`flex items-start gap-2 rounded-lg border px-3 py-2.5 text-sm ${message.error ? 'border-red-200 bg-red-50 text-red-800' : 'border-emerald-200 bg-emerald-50 text-emerald-800'}`}>
      {message.error ? <AlertTriangle size={16} className="mt-0.5 shrink-0" /> : <CheckCircle2 size={16} className="mt-0.5 shrink-0" />}
      <span className="min-w-0 flex-1 break-words">{message.text}</span>
      <button type="button" aria-label="ปิดข้อความ" onClick={() => setMessage(null)}><X size={16} /></button>
    </div>}

    <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,1.7fr)_minmax(250px,1fr)]">
      <section className={`${card} p-4 sm:p-5`}>
        <Heading accent="bg-amber-500">สร้างออเดอร์ทดสอบ</Heading>
        <p className="mb-3 mt-1.5 text-sm text-slate-500">กดช่องตามลำดับที่ต้องการหยิบ กดช่องเดิมซ้ำเพื่อเพิ่มชิ้น</p>
        <div id="slots" className="grid grid-cols-2 gap-2 sm:grid-cols-3">
          {gemSlots.map((slot, index) => {
            const n = index + 1;
            return <button type="button" key={n} disabled={sending} aria-label={`เพิ่มช่อง ${n} ${slot.name}`}
              className={`group min-w-0 rounded-xl border border-slate-200 border-l-4 bg-white p-2.5 text-left transition hover:border-blue-400 hover:bg-blue-50/40 focus-visible:ring-2 focus-visible:ring-blue-600 disabled:opacity-50 sm:p-3 ${slot.accent}`}
              onClick={() => changeDraft([...draft, n])}>
              <span className="flex items-center gap-2"><span className={`grid h-7 w-7 place-items-center rounded-lg ${slot.color}`}><Gem size={16} /></span>
                <span className="text-sm font-bold text-slate-800">ช่อง {n}</span><Plus size={13} className="ml-auto text-slate-400 group-hover:text-blue-700" /></span>
              <span className="mt-2 block text-xs font-semibold leading-tight text-slate-700">{slot.name}</span>
              <span className="mt-1 block text-[11px] leading-tight text-slate-500"><span className="font-mono">{slot.points.join(' / ')}</span>{slot.points.length > 1 && <> · ถัดไป <b className="text-blue-800 dark:text-blue-300">{state.next_points[n]}</b></>}</span>
            </button>;
          })}
        </div>
        <div className="mt-4 rounded-xl border border-slate-200 bg-slate-50 p-3">
          <div className="mb-2 flex items-center justify-between text-xs"><span className="flex items-center gap-1.5 font-bold text-slate-700"><ListOrdered size={14} />ลำดับการหยิบ</span>
            <span id="draft-count" className="font-mono text-slate-500">{draft.length} ชิ้น</span></div>
          <div id="draft" className="flex min-h-9 flex-wrap items-center gap-1.5" aria-label="ลำดับช่องที่เลือก">
            {draft.length ? draft.map((n, i) =>
              <button key={i} disabled={sending} type="button" aria-label={`ลบชิ้นที่ ${i + 1} ช่อง ${n}`}
                onClick={() => changeDraft(draft.filter((_, index) => index !== i))}
                className={`inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs font-bold ${gemSlots[n-1].color}`}>{n}<X size={11} /></button>
            ) : <span className="text-sm text-slate-500">ยังไม่ได้เลือกช่อง</span>}
          </div>
        </div>
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
          <button disabled={!draft.length || sending} onClick={() => changeDraft([])} className="flex items-center gap-1.5 text-xs font-semibold text-slate-600 disabled:opacity-50"><Trash2 size={14} />ล้างรายการ</button>
          <button id="submit" disabled={!online || !draft.length || sending || configHeld} onClick={() => void submit()} className={`${buttonBase} bg-blue-900 text-white hover:bg-blue-950`}><Send size={15} />{sending ? 'กำลังส่ง…' : 'ส่งออเดอร์'}</button>
        </div>
        {configHeld && <p role="status" className="mt-2 text-right text-xs text-amber-800">เลือกช่องไว้ได้ แล้วส่งออเดอร์เมื่อสถานีกลับมารับงาน</p>}
      </section>

      <div className="grid min-w-0 gap-4 md:grid-cols-2 xl:grid-cols-1">
        <section className={`${card} p-4 sm:p-5`}>
          <Heading accent="bg-indigo-600">สถานะเครื่องจักร</Heading>
          {real && state.robot && <div className="mt-3 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs">
            <p className="flex flex-wrap items-center justify-between gap-1 font-semibold"><span>การเชื่อมต่อ Dobot</span><span className={state.robot.connected && online ? 'text-emerald-700' : 'text-slate-600'}>{!online ? 'ขาดการเชื่อมต่อกับ backend' : state.robot.connected ? 'เชื่อมต่อแล้ว' : phaseText[state.phase]}</span></p>
            <p className="mt-1 font-mono">{state.robot.ip} · DO {state.robot.dashboard_port} / Motion {state.robot.motion_port}</p>
          </div>}
          <div className="mt-3 flex items-start gap-2.5">
            <span className="grid h-9 w-9 shrink-0 place-items-center rounded-lg bg-indigo-100 text-indigo-700"><Activity size={17} /></span>
            <div className="min-w-0"><p className="text-xs text-slate-500">ออเดอร์ปัจจุบัน</p>
              <p className={`break-all text-sm font-bold text-slate-800 ${active ? 'font-mono' : ''}`}>{active?.order_id || 'ยังไม่มีงาน'}</p>
            </div>
          </div>
          <dl className="mt-3 grid grid-cols-2 gap-2 rounded-lg bg-slate-50 p-3">
            <div><dt className="flex items-center gap-1 text-xs text-slate-500"><MapPin size={12} />จุดเป้าหมาย</dt><dd className="mt-0.5 font-mono text-base font-bold text-indigo-700 dark:text-indigo-300">{active?.point || '—'}</dd></div>
            <div><dt className="text-xs text-slate-500">ลำดับชิ้น</dt><dd className="mt-0.5 font-mono text-base font-bold text-slate-800">{active ? `${active.item_index} / ${active.slots.length}` : '—'}</dd></div>
          </dl>
          {active?.step && <p className="mt-2 break-words text-xs font-semibold text-slate-700">{active.step}</p>}
          <div className="mt-3 border-t border-gray-100 pt-3">
            <h3 className="mb-2 flex items-center gap-1.5 text-xs font-bold text-slate-700"><Zap size={14} className="text-amber-600" />คำสั่งเอาต์พุตล่าสุด</h3>
            {[[9, 'หัวดูด'], [10, 'ปล่อยชิ้นงาน'], [state.config.conveyor_do, 'สายพาน']].map(([pin, label]) => {
              const value = state.outputs[String(pin)];
              return <div key={pin} className="flex items-center justify-between gap-2 py-1 text-xs">
                <span className="text-slate-600"><b className="mr-2 font-mono text-slate-800">DO{pin}</b>{label}</span>
                <span className={`font-mono font-bold ${value === true ? 'text-emerald-700 dark:text-emerald-300' : 'text-slate-500'}`}>{value === true ? 'ON' : value === false ? 'OFF' : 'ไม่ทราบ'}</span>
              </div>;
            })}
          </div>
        </section>
        <section className={`${card} p-4 sm:p-5`}>
          <div className="flex items-center justify-between gap-2"><Heading accent="bg-orange-400">Firebase RTDB</Heading><Database size={16} className="text-orange-500" /></div>
          <p className="mt-3 break-all rounded-lg bg-slate-50 px-2.5 py-2 font-mono text-xs text-slate-600">/robot_queue/latest.json</p>
          <dl className="mt-2 space-y-1.5 text-xs">
            <div className="flex justify-between gap-3"><dt className="text-slate-500">รับออเดอร์</dt><dd className="font-semibold text-slate-800">{state.config.firebase_enabled ? 'เปิด' : 'ปิด'}</dd></div>
            <div className="flex justify-between gap-3"><dt className="shrink-0 text-slate-500">ออเดอร์ล่าสุด</dt><dd className="break-all text-right font-mono font-semibold text-slate-800">{state.firebase.last_seen || '—'}</dd></div>
          </dl>
          <p className="mt-2 break-words text-xs text-slate-600">{state.firebase.status}</p>
          <a className="mt-3 inline-flex items-center gap-1 text-xs font-bold text-blue-800 dark:text-blue-300" href="#setup">ตั้งค่าการรับออเดอร์ <ArrowRight size={13} /></a>
        </section>
      </div>
    </div>
    <OrderLog state={state} full={false} />
  </div>;
}
