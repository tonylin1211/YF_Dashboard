export interface SessionUser {
  username: string;
  role: 'OPERATOR' | 'VIEWER';
  csrf_token: string;
  expires_at: string;
}

export interface InstanceMeta {
  instance_id: string;
  display_name: string;
  ui_theme_color: string;
  broker_type: 'sinopac' | 'kgi' | 'replay' | string;
  broker_label: string;
  bind_host?: string;
  bind_port?: number;
  account_alias?: string;
  masked_account_id?: string;
}

export interface BrokerCapabilitiesMeta {
  broker_type: string;
  broker_label: string;
  supports_sim_combo_order: boolean;
  supports_native_spread_key: boolean;
  sim_trading_hours_only: boolean;
  sim_hours_note: string;
  min_order_interval_ms: number;
  max_quote_subscriptions: number;
  ca_signing_ok: boolean;
  ca_signing_detail: string;
}

export interface HealthPayload {
  status: string;
  environment: 'REPLAY' | 'SIM' | 'OBSERVE' | 'LIVE';
  instance?: InstanceMeta;
  halted: boolean;
  heartbeat_at: string | null;
}

export interface OverviewPayload {
  server_time_utc: string;
  environment: 'REPLAY' | 'SIM' | 'OBSERVE' | 'LIVE';
  allow_live: boolean;
  instance?: InstanceMeta;
  capabilities?: BrokerCapabilitiesMeta;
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
  product_code?: string;
  is_futures?: boolean;
  multiplier?: string;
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
    state?: string;
    expires_at: string;
  } | null;
  trailing?: {
    enabled: boolean;
    hwm_profit_pts: string | null;
    hwm_eval_price: string | null;
    breakeven_armed: boolean;
    trailing_armed: boolean;
    dynamic_trigger_price: string | null;
    stop_loss: string | null;
    take_profit: string | null;
    breakeven_activate_pts: string | null;
    breakeven_offset_pts: string | null;
    trailing_activate_pts: string | null;
    trailing_drawback_pts: string | null;
  };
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
    breakeven_activate_pts?: string | null;
    breakeven_offset_pts?: string | null;
    trailing_activate_pts?: string | null;
    trailing_drawback_pts?: string | null;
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
  breakeven_activate_price?: string | null;
  trailing_activate_price?: string | null;
  initial_trailing_stop_price?: string | null;
  observe_mode?: boolean;
  warnings?: string[];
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
  channels?: Array<{
    channel: string;
    delivery_state: string;
    attempts: number;
    last_error: string | null;
  }>;
  acknowledged: boolean;
  acknowledged_by: string | null;
  ack_note: string | null;
  created_at: string;
}

export interface SpreadRuleVersionItem {
  rule_id: string;
  version: number;
  rule_hash: string;
  spec: Record<string, unknown>;
  created_at: string;
}

export interface SpreadItem {
  spread_id: string;
  label: string;
  strategy_type: 'BEAR_CALL_SPREAD' | 'BULL_PUT_SPREAD';
  status: 'ACTIVE' | 'BROKEN_PAIR' | 'CLOSED';
  status_reason: string | null;
  short_contract_key: string;
  long_contract_key: string;
  expiry_date: string;
  strike_width: string;
  allocated_qty: number;
  entry_short_price: string;
  entry_long_price: string;
  entry_net_credit: string;
  cost_source: string;
  max_profit_twd: string;
  max_risk_twd: string;
  live: {
    valid_quote: boolean;
    reject_reason: string | null;
    eval_net_cost: string | null;
    net_profit_pts: string | null;
    profit_pct: string | null;
    gross_twd: string | null;
    dynamic_trigger_cost: string | null;
    short_spread_ticks: number | null;
    long_spread_ticks: number | null;
    combo_spread_ticks: number | null;
    leg_skew_ms: number | null;
  };
  trailing: {
    hwm_profit_pts: string | null;
    lowest_close_cost: string | null;
    breakeven_armed: boolean;
    trailing_armed: boolean;
  };
  latest_activation: {
    activation_id: string;
    rule_id: string;
    version: number;
    state: string;
    state_reason: string | null;
    expires_at: string;
  } | null;
  rules: SpreadRuleVersionItem[];
}

export interface SpreadsPayload {
  items: SpreadItem[];
  candidates: {
    suggestions: Array<{
      unambiguous: boolean;
      expiry_date: string;
      right: string;
      strategy_type: string;
      strike_width: string;
      suggested_qty: number;
      short_leg: Record<string, unknown>;
      long_leg: Record<string, unknown>;
      entry_net_credit: string;
    }>;
    ambiguous_buckets: Array<{
      ambiguous: boolean;
      expiry_date: string;
      right: string;
      reason: string;
      short_legs: Array<Record<string, unknown>>;
      long_legs: Array<Record<string, unknown>>;
    }>;
  };
  allocated_by_position: Record<string, number>;
}

export interface SpreadPreview {
  spread_id: string;
  rule_id: string;
  rule_version: number;
  strategy_type: string;
  short_contract_key: string;
  long_contract_key: string;
  entry_net_credit: string;
  max_profit_twd: string;
  max_risk_twd: string;
  eval_net_cost: string | null;
  current_gross_twd: string | null;
  hard_sl_net_cost: string | null;
  hard_tp_net_cost: string | null;
  order_qty: number;
  estimated_combo_limit_price: string | null;
  max_total_limit_price: string | null;
  max_retry_attempts: number;
  retry_interval_ms: number;
  already_triggered: boolean;
  can_arm: boolean;
  blocking_reasons: string[];
  warnings: string[];
  preview_token: string | null;
  token_expires_at: string | null;
  mode_note: string;
}
