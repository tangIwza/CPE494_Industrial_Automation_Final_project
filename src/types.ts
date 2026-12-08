export type Pose = [number, number, number, number];

export interface StationConfig {
  points: Record<string, Pose | null>;
  conveyor_do: number;
  firebase_enabled: boolean;
}

export interface StationOrder {
  seq?: number;
  order_id: string;
  timestamp?: string;
  source: string;
  slots: number[];
  status: string;
  item_index: number;
  step: string;
  point: string | null;
  error: string | null;
}

export interface StationState {
  robot?: { ip: string; dashboard_port: number; motion_port: number; connected: boolean };
  mode: 'hardware' | 'simulation';
  automatic_orders: boolean;
  config_pause: 'none' | 'pending' | 'paused';
  phase: 'starting' | 'idle' | 'working' | 'manual' | 'maintenance' | 'stopping' | 'stopped' | 'fault';
  manual_point: string | null;
  manual_result: { point: string; status: 'completed' | 'stopped' | 'failed' } | null;
  running: boolean;
  error: string | null;
  active: StationOrder | null;
  queue: StationOrder[];
  history: StationOrder[];
  next_points: Record<string, string>;
  outputs: Record<string, boolean | null>;
  config: StationConfig;
  firebase: { url: string; status: string; last_seen: string | null };
  events: { time: string; message: string }[];
}
