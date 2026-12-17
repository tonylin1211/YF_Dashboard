export interface SessionUser {
  username: string;
  role: 'OPERATOR' | 'VIEWER';
  csrf_token: string;
  expires_at: string;
}

export interface OverviewPayload {
  server_time_utc: string;
  environment: 'REPLAY' | 'SIM' | 'OBSERVE' | 'LIVE';
  allow_live: boolean;
  account: {
    alias: string;
    masked_account_id: string;
    broker_id: string;
    signed: boolean;
  };
  calendar: {
    trading_day: string;
    session_kind: string;
    tradable: boolean;
    reason: string;
    session_end_utc: string | null;
  };
  control: {
    halted: boolean;
    halt_reason: string;
    session_auth_kind: string | null;
    session_auth_until: string | null;
    session_auth_remaining_s: number;
    session_auth_actor: string | null;
    armed_rules_count: number;
    session_orders_used: number;
    session_orders_limit: number;
    unresolved_intents_count: number;
  };
  health: {
    heartbeat_at: string | null;
    position_status: string;
    margin_status: string;
    disk_ok: boolean;
    free_mib: number;
    queue_depth: number;
  };
  margin: {
    status: string;
    error: string | null;
    currency: string;
    equity: string | null;
    equity_amount: string | null;
    available_margin: string | null;
    initial_margin: string | null;
    maintenance_margin: string | null;
    risk_indicator_pct: string | null;
    risk_indicator_verified: boolean;
    daily_net_change_twd: string | null;
    fetched_at: string | null;
  };
  pnl: {
    system_unrealized_gross_twd: string | null;
    broker_unrealized_twd: string | null;
    realized_net_twd: string | null;
    realized_status: string;
    note: string;
  };
  positions_summary: {
    total: number;
    unclassified: number;
    independent: number;
    grouped: number;
  };
  pinned_alerts: Array<{
    alert_id: string;
    severity: string;
    code: string;
    contract_key: string | null;
    message: string;
    created_at: string;
  }>;
}

export interface PositionRow {
  position_key: string;
  contract_key: string;
  broker_code: string;
  side: 'LONG' | 'SHORT';
  qty: number;
  avg_price: string;
  last_price: string | null;
  bid: string | null;
  ask: string | null;
  eval_price: string | null;
  system_gross_pnl_twd: string | null;
  broker_pnl_twd: string | null;
  closeable_qty: number;
  external_open_qty: number;
  system_reserved_qty: number;
  classification: 'UNCLASSIFIED' | 'INDEPENDENT' | 'GROUPED';
  group_id: string | null;
  epoch: number;
  revision: number;
  days_to_expiry: number | null;
  expiry_ts: string | null;
  armed_activation: {
    activation_id: string;
    rule_id: string;
    version: number;
    expires_at: string;
  } | null;
}

export interface PositionsPayload {
  status: string;
  last_success_at: string | null;
  last_error: string | null;
  items: PositionRow[];
  groups: Array<{
    group_id: string;
    purpose: string;
    members: string[];
  }>;
}

export interface RuleItem {
  rule_id: string;
  version: number;
  rule_hash: string;
  created_by: string;
  created_at: string;
  spec: {
    id: string;
    contract_key: string;
    side: 'LONG' | 'SHORT';
    classification: 'INDEPENDENT' | 'GROUPED';
    session: 'DAY' | 'NIGHT';
    metric: 'PRICE' | 'POINTS' | 'PERCENT' | 'TWD';
    stop_loss: string | null;
    take_profit: string | null;
    quantity_mode: 'ALL' | 'FIXED';
    quantity: number | null;
    confirm_events: number;
    confirm_window_ms: number;
    enabled: boolean;
  };
  latest_activation: {
    activation_id: string;
    version: number;
    position_key: string;
    state: string;
    state_reason: string | null;
    expires_at: string;
  } | null;
}

export interface RulePreview {
  rule_id: string;
  rule_version: number;
  position_key: string;
  epoch: number;
  revision: number;
  contract_key: string;
  side: string;
  avg_cost: string;
  eval_price: string | null;
  stop_loss_trigger_price: string | null;
  take_profit_trigger_price: string | null;
  current_gross_twd: string | null;
  closeable_qty: number;
  order_qty: number;
  estimated_limit_price: string | null;
  already_triggered: boolean;
  can_arm: boolean;
  blocking_reasons: string[];
  preview_token: string | null;
  token_expires_at: string | null;
  disclaimer: string;
}

export interface OrdersPayload {
  intents: Array<{
    intent_id: string;
    trace_id: string;
    activation_id: string;
    position_key: string;
    contract_key: string;
    side: string;
    reason: string;
    pre_order_qty: number;
    requested_qty: number;
    reserved_qty: number;
    limit_price: string;
    state: string;
    outcome: string | null;
    detail_message: string | null;
    created_at: string;
    updated_at: string;
    orders: Array<{
      broker_key: string | null;
      status: string;
      cum_filled: number;
      cancelled_qty: number;
      avg_fill_price: string | null;
      reject_reason: string | null;
      sent_at: string | null;
      ack_at: string | null;
    }>;
    fills: Array<{
      fill_id: string;
      deal_id: string;
      broker_key: string;
      qty: number;
      price: string;
      exchange_ts: string;
    }>;
  }>;
  broker_orders: Array<{
    broker_key: string;
    contract_key: string;
    action: string;
    octype: string;
    price_type: string;
    order_type: string;
    price: string;
    qty: number;
    filled_qty: number;
    remaining_qty: number;
    status: string;
    is_owned_by_system: boolean;
  }>;
}

export interface AuditRow {
  event_id: string;
  trace_id: string;
  seq: number;
  event_type: string;
  trading_day: string;
  actor: string;
  contract_key: string | null;
  reason: string;
  ts: string;
}

export interface AlertRow {
  alert_id: string;
  severity: string;
  code: string;
  contract_key: string | null;
  trace_id: string;
  message: string;
  delivery_state: string;
  acknowledged: boolean;
  acknowledged_by: string | null;
  ack_note: string | null;
  created_at: string;
}
