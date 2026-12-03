import { useCallback, useEffect, useRef, useState } from 'react';
import type { StationState } from './types';

export function useStation() {
  const [state, setState] = useState<StationState | null>(null);
  const [online, setOnline] = useState(false);
  const [readError, setReadError] = useState('');
  const latest = useRef(0);
  const refresh = useCallback(async () => {
    const request = ++latest.current;
    try {
      const response = await fetch('/api/state', { cache: 'no-store', signal: AbortSignal.timeout(5000) });
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const data: StationState = await response.json();
      if (request === latest.current) {
        setState(data);
        setOnline(true);
        setReadError('');
      }
    } catch (error) {
      if (request === latest.current) {
        setOnline(false);
        setReadError(error instanceof Error ? error.message : 'ขาดการเชื่อมต่อ');
      }
    }
  }, []);

  useEffect(() => {
    let mounted = true;
    let timer: number;
    async function poll() {
      await refresh();
      if (mounted) timer = window.setTimeout(poll, 600);
    }
    void poll();
    return () => { mounted = false; ++latest.current; window.clearTimeout(timer); };
  }, [refresh]);

  const mutate = useCallback(async (path: string, data: object, method = 'POST') => {
    const response = await fetch('/api/' + path, {
      method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data)
    });
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      throw new Error(result.detail || 'HTTP ' + response.status);
    }
    await refresh();
  }, [refresh]);
  return { state, online, readError, refresh, mutate };
}
