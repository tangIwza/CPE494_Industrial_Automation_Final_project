import { lazy, Suspense, useEffect, useRef, useState } from 'react';
import { AlertTriangle, ArrowUpRight, Box, ClipboardList, Cpu, Gamepad2, Gem, LayoutDashboard, Menu, PanelLeftClose, PanelLeftOpen, Radio, Server, X } from 'lucide-react';
import Operations from './Operations';
import Maintenance from './Maintenance';
import Setup from './Setup';
import { useStation } from './useStation';
import type { StationConfig } from './types';

const DigitalTwin = lazy(() => import('./DigitalTwin'));

const pages = [
  { id: 'control', label: 'ควบคุมงาน', title: 'ควบคุมสถานีหยิบอัญมณี', icon: LayoutDashboard },
  { id: 'digital-twin', label: 'Digital twin', title: 'Digital twin', icon: Box },
  { id: 'logs', label: 'คิวและประวัติ', title: 'คิวและประวัติออเดอร์', icon: ClipboardList },
  { id: 'setup', label: 'ตั้งค่าสถานี', title: 'พิกัดและการตั้งค่าสถานี', icon: Cpu },
] as const;
const maintenancePage = { id: 'maintenance', title: 'Maintenance · Meta Quest 3' } as const;
const controlViews = [
  { id: 'control', label: 'งานออเดอร์', icon: LayoutDashboard },
  { id: 'maintenance', label: 'Maintenance · Quest 3', icon: Gamepad2 },
] as const;
function currentPage() {
  if (window.location.hash === '#maintenance') return maintenancePage;
  return pages.find(page => '#' + page.id === window.location.hash) ?? pages[0];
}

export default function App() {
  const { state, online, readError, refresh, mutate } = useStation();
  const [page, setPage] = useState(currentPage);
  const [collapsed, setCollapsed] = useState(false);
  const [drawer, setDrawer] = useState(false);
  const main = useRef<HTMLElement>(null);
  const menu = useRef<HTMLButtonElement>(null);
  const hardware = state?.mode === 'hardware';
  const maintenance = page.id === 'maintenance';
  const twin = page.id === 'digital-twin';
  const section = maintenance ? 'control' : page.id;
  const peerPort = hardware ? '8013' : '8014';
  const knownPort = (hardware && ['8014', '5173'].includes(location.port)) ||
    (state?.mode === 'simulation' && ['8013', '5174'].includes(location.port));
  const peerLabel = hardware ? 'เปิดสถานีจำลอง' : 'เปิดสถานีแขนกลจริง';

  useEffect(() => {
    const navigate = () => { setPage(currentPage()); setDrawer(false); main.current?.scrollTo(0, 0); };
    window.addEventListener('hashchange', navigate);
    return () => window.removeEventListener('hashchange', navigate);
  }, []);
  useEffect(() => {
    if (!drawer) return;
    const escape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { setDrawer(false); menu.current?.focus(); }
    };
    document.addEventListener('keydown', escape);
    return () => document.removeEventListener('keydown', escape);
  }, [drawer]);

  return <div className="flex h-dvh min-h-0 overflow-hidden bg-gray-50 text-slate-800">
    {drawer && <button className="fixed inset-0 z-30 bg-slate-900/40 lg:hidden" aria-label="ปิดเมนู" onClick={() => setDrawer(false)} />}
    <aside id="site-navigation" aria-label="เมนูสถานี" className={`fixed inset-y-0 left-0 z-40 flex w-60 shrink-0 flex-col border-r border-gray-200 bg-white transition-[width,transform] duration-200 lg:static lg:visible lg:translate-x-0 ${collapsed ? 'lg:w-16' : 'lg:w-60'} ${drawer ? 'visible translate-x-0' : 'invisible -translate-x-full'}`}>
      <div className="flex h-[74px] shrink-0 items-center gap-3 border-b border-gray-200 px-4">
        <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-blue-900 text-white"><Gem size={20} /></div>
        <div className={collapsed ? 'lg:hidden' : ''}><span className="block font-extrabold tracking-tight text-slate-900">Gem Station</span><span className="text-xs text-slate-500">Dobot MG400</span></div>
        <button aria-label="ปิดเมนู" className="ml-auto p-1 lg:hidden" onClick={() => setDrawer(false)}><X size={18} /></button>
      </div>
      <button className="mx-2 mt-3 hidden items-center gap-3 rounded-lg px-3 py-2 text-xs text-gray-500 hover:bg-gray-100 lg:flex" aria-label={collapsed ? 'ขยายเมนู' : 'ย่อเมนู'} onClick={() => setCollapsed(!collapsed)}>
        {collapsed ? <PanelLeftOpen size={17} /> : <><PanelLeftClose size={17} /> ย่อเมนู</>}
      </button>
      <nav className="flex-1 space-y-1 p-2 pt-3">{pages.map(({ id, label, icon: Icon }) =>
        <a key={id} href={'#' + id} title={label} aria-label={label} aria-current={section === id ? 'location' : undefined} onClick={() => setDrawer(false)}
           className={`flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm font-medium ${section === id ? 'bg-blue-900 text-white shadow-sm' : 'text-gray-600 hover:bg-gray-100'}`}>
          <Icon size={17} className="shrink-0" /><span className={collapsed ? 'lg:hidden' : ''}>{label}</span>
        </a>)}</nav>
      <div className={`m-3 space-y-3 rounded-xl border border-slate-200 bg-slate-50 p-3 text-xs ${collapsed ? 'lg:hidden' : ''}`}>
        <div className="flex items-center justify-between gap-2"><span className="flex items-center gap-2 font-bold text-slate-600"><Server size={14} /> Backend</span><span className={online ? 'text-emerald-700' : 'text-slate-500'}>{online ? 'เชื่อมต่อแล้ว' : 'กำลังเชื่อมต่อ'}</span></div>
        <div className="flex items-center justify-between text-slate-500"><span>Dashboard port</span><span className="font-mono text-slate-800">{location.port || '80'}</span></div>
        {knownPort && <a className="flex items-center justify-between border-t border-slate-200 pt-2 font-semibold text-blue-900 hover:underline" href={location.protocol + '//' + location.hostname + ':' + peerPort + '/#control'}>{peerLabel}<ArrowUpRight size={15} /></a>}
      </div>
    </aside>
    <div className="flex min-w-0 flex-1 flex-col overflow-hidden">
      <header className="flex min-h-[64px] shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-gray-200 bg-white px-4 py-3 sm:px-6">
        <div className="flex min-w-0 items-center gap-2"><button ref={menu} aria-label="เปิดเมนู" aria-expanded={drawer} aria-controls="site-navigation" className="rounded p-1 text-slate-600 lg:hidden" onClick={() => setDrawer(true)}><Menu size={19} /></button><h1 className="text-base font-bold tracking-tight sm:text-xl">{page.title}</h1></div>
        {state && <span id="station-mode" className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-bold ring-1 ring-inset ${hardware ? 'bg-amber-50 text-amber-800 ring-amber-300' : 'bg-blue-50 text-blue-800 ring-blue-200'}`}><Radio size={14} />{hardware ? 'สถานีแขนกลจริง' : 'สถานีจำลอง'}</span>}
      </header>
      <main ref={main} className="min-w-0 flex-1 space-y-4 overflow-y-auto px-3 py-4 sm:p-6">
        {section === 'control' && <nav aria-label="แท็บย่อยควบคุมงาน" className="flex flex-wrap gap-1 border-b border-slate-200">
          {controlViews.map(({ id, label, icon: Icon }) => <a key={id} href={'#' + id} aria-current={page.id === id ? 'page' : undefined}
            className={`inline-flex items-center gap-2 border-b-2 px-3 py-2 text-sm font-semibold ${page.id === id ? 'border-blue-800 text-blue-900' : 'border-transparent text-slate-600 hover:text-blue-900'}`}>
            <Icon size={16} aria-hidden="true" />{label}
          </a>)}
        </nav>}
        {(!state || !online) && <div className="flex flex-wrap items-center gap-3 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900" role="status">
          <AlertTriangle size={17} />{readError ? 'ติดต่อ backend ไม่ได้ · ' + readError : 'กำลังเชื่อมต่อสถานี…'}
          {readError && <button className="font-bold underline" onClick={() => void refresh()}>เชื่อมต่ออีกครั้ง</button>}
        </div>}
        {state && <>
          <div hidden={page.id === 'setup' || maintenance || twin}><Operations state={state} online={online} page={page.id === 'logs' ? 'logs' : 'control'}
            onCommand={action => mutate(action, {})} onSubmitOrder={(slots, orderId) => mutate('orders', { order_id: orderId, slots })} /></div>
          <div hidden={page.id !== 'setup'}><Setup state={state} online={online} visible={page.id === 'setup'}
            onMove={point => mutate('move', { point })} onStop={() => mutate('stop', {})}
            onConfigMode={action => mutate('config/' + action, {})}
            onSave={(config: StationConfig) => mutate('config', config, 'PUT')} /></div>
        </>}
        {maintenance && <Maintenance station={state} online={online} />}
        {twin && <Suspense fallback={<div role="status" className="panel p-5 text-sm text-slate-600">กำลังโหลด Digital twin…</div>}>
          <DigitalTwin state={state} online={online} />
        </Suspense>}
      </main>
    </div>
  </div>;
}
