// 与 Gateway 后端（pipeline.build_signal_dict / do_logic）对齐的类型定义

export type SignalType =
  | "open_long" | "open_short"
  | "close_long" | "close_short" | "close_all"
  | "set_stop_loss" | "set_take_profit"
  | "none";

export interface SignalDict {
  trace_id: string;
  signal_type: SignalType;
  is_valid: boolean;
  reason: string;
  symbol: string;
  entry_price: number | null;
  entry_low: number | null;
  entry_high: number | null;
  stop_loss: number | null;
  take_profit: number | null;
  amount: number | null;
  close_ratio: number;
  target_ticket: string;
  tag: string;
  raw_message: string;
  source_name: string;
  collector_name: string;
  source_type: string;
  ts: number;
}

export interface SignalEntry {
  seq: number;
  ts: number;
  signal: SignalDict;
}

export interface OnlineWorker {
  worker_id: string;
  connected_at: number;
  last_seq: number;
}

export interface StateResp {
  workers: OnlineWorker[];
  signal_count: number;
}

export interface WorkerRow {
  worker_id: string;
  api_key: string;          // 掩码形式
  status: "active" | "disabled";
  created_at: number;
  last_seen: number | null;
}

export interface SourceRow {
  name: string;
  source_type: string;
  status: "active" | "disabled";
  msg_count: number;
  last_seen: number;
}

export type RuleKind = "open_long" | "open_short" | "close" | "close_all";

export type RuleSet = Partial<Record<RuleKind, string[]>>;

export interface RulesResp {
  custom: RuleSet;
  defaults: Record<RuleKind, string[]>;
}

export interface ExtractResp {
  kind?: RuleKind | "";
  pattern?: string;
  explanation?: string;
  error?: string;
}

export interface ConfigResp {
  vars: Record<string, string>;
  secrets: Record<string, boolean>;
}

export interface TelemetryPosition {
  ticket: string;
  symbol: string;
  direction: string;
  size: number;
  entry_price: number;
  pnl: number;
}

export interface Telemetry {
  ts: number;
  status: string;
  executor: string;
  symbol: string;
  mt5_connected: boolean;
  equity: number;
  positions: TelemetryPosition[];
  source_rules: Record<string, "disabled" | "test" | "live">;
}

export interface TelemetryResp {
  data: Telemetry;
  updated_at: number;
}

export interface ControlResp {
  control_id: string;
  sent: boolean;
}

export interface ControlResult {
  pending?: boolean;
  ok?: boolean;
  detail?: string;
}
