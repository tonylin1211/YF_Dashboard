import type {
  AlertRow,
  AuditRow,
  HealthPayload,
  OrdersPayload,
  OverviewPayload,
  PositionsPayload,
  RuleItem,
  RulePreview,
  SessionUser,
  SpreadPreview,
  SpreadsPayload,
} from './types';

let csrfToken = '';

export function setCsrfToken(token: string) {
  csrfToken = token;
}

async function request<T>(
  path: string,
  options: RequestInit & { idempotencyKey?: string; ifMatch?: string } = {},
): Promise<T> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(options.headers as Record<string, string> | undefined),
  };
  if (csrfToken && options.method && options.method !== 'GET') {
    headers['X-CSRF-Token'] = csrfToken;
  }
  if (options.idempotencyKey) {
    headers['Idempotency-Key'] = options.idempotencyKey;
  }
  if (options.ifMatch) {
    headers['If-Match'] = options.ifMatch;
  }

  const res = await fetch(path, {
    ...options,
    headers,
    credentials: 'same-origin',
  });

  if (!res.ok) {
    let errMsg = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      errMsg = `[${data.code || res.status}] ${data.message || errMsg}`;
    } catch {
      /* ignore */
    }
    throw new Error(errMsg);
  }

  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    return (await res.json()) as T;
  }
  return (await res.text()) as unknown as T;
}

export const api = {
  login(username: string, password: string): Promise<SessionUser> {
    return request('/api/v1/session', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    });
  },
  getSession(): Promise<SessionUser> {
    return request('/api/v1/session');
  },
  logout(): Promise<{ logged_out: boolean }> {
    return request('/api/v1/session', { method: 'DELETE' });
  },
  getHealth(): Promise<HealthPayload> {
    return request('/api/v1/health');
  },
  getOverview(): Promise<OverviewPayload> {
    return request('/api/v1/overview');
  },
  getPositions(params?: { side?: string; protection?: string; expiry_within_days?: number }): Promise<PositionsPayload> {
    const q = new URLSearchParams();
    if (params?.side) q.set('side', params.side);
    if (params?.protection) q.set('protection', params.protection);
    if (params?.expiry_within_days !== undefined) q.set('expiry_within_days', String(params.expiry_within_days));
    const qs = q.toString();
    return request(`/api/v1/positions${qs ? `?${qs}` : ''}`);
  },
  classifyPosition(positionKey: string, classification: 'UNCLASSIFIED' | 'INDEPENDENT' | 'GROUPED') {
    return request(`/api/v1/positions/${encodeURIComponent(positionKey)}/classify`, {
      method: 'POST',
      body: JSON.stringify({ classification }),
    });
  },
  createGroup(group_id: string, purpose: string, members: Array<{ contract_key: string; side: string }>) {
    return request('/api/v1/groups', {
      method: 'POST',
      body: JSON.stringify({ group_id, purpose, members }),
    });
  },
  getRealized(): Promise<{ status: string; items: Array<Record<string, unknown>> }> {
    return request('/api/v1/realized');
  },
  getRules(): Promise<{ items: RuleItem[] }> {
    return request('/api/v1/rules');
  },
  createRule(spec: Record<string, unknown>) {
    return request('/api/v1/rules', {
      method: 'POST',
      body: JSON.stringify(spec),
    });
  },
  updateRule(ruleId: string, spec: Record<string, unknown>, expectedVersion: number) {
    return request(`/api/v1/rules/${encodeURIComponent(ruleId)}`, {
      method: 'PUT',
      ifMatch: String(expectedVersion),
      body: JSON.stringify(spec),
    });
  },
  importRulesYaml(yaml_text: string) {
    return request('/api/v1/rules/import', {
      method: 'POST',
      body: JSON.stringify({ yaml_text }),
    });
  },
  previewRule(ruleId: string, version: number, position_key: string): Promise<RulePreview> {
    return request(`/api/v1/rules/${encodeURIComponent(ruleId)}/preview`, {
      method: 'POST',
      body: JSON.stringify({ version, position_key }),
    });
  },
  armRule(ruleId: string, version: number, preview_token: string) {
    return request(`/api/v1/rules/${encodeURIComponent(ruleId)}/arm`, {
      method: 'POST',
      idempotencyKey: `arm-${ruleId}-${Date.now()}`,
      body: JSON.stringify({ version, preview_token }),
    });
  },
  disableRule(ruleId: string, reason = 'OPERATOR_DISABLED') {
    return request(`/api/v1/rules/${encodeURIComponent(ruleId)}/disable`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    });
  },
  armSession(password: string, account_last4: string, session_kind: 'DAY' | 'NIGHT', expires_minutes?: number) {
    return request('/api/v1/control/arm', {
      method: 'POST',
      idempotencyKey: `sess-arm-${Date.now()}`,
      body: JSON.stringify({ password, account_last4, session_kind, expires_minutes }),
    });
  },
  halt(cancel_owned: boolean, reason = 'OPERATOR_EMERGENCY_HALT'): Promise<Record<string, unknown>> {
    return request('/api/v1/control/halt', {
      method: 'POST',
      body: JSON.stringify({ cancel_owned, reason }),
    });
  },
  reconcile(): Promise<{ accepted: boolean; trace_id: string }> {
    return request('/api/v1/reconcile', { method: 'POST' });
  },
  getOrders(): Promise<OrdersPayload> {
    return request('/api/v1/orders');
  },
  getAudit(): Promise<{ items: AuditRow[] }> {
    return request('/api/v1/audit');
  },
  getAlerts(): Promise<{ items: AlertRow[] }> {
    return request('/api/v1/alerts');
  },
  ackAlert(alertId: string, note: string) {
    return request(`/api/v1/alerts/${encodeURIComponent(alertId)}/ack`, {
      method: 'POST',
      body: JSON.stringify({ note }),
    });
  },
  getSpreads(): Promise<SpreadsPayload> {
    return request('/api/v1/spreads');
  },
  bindSpread(payload: Record<string, unknown>) {
    return request('/api/v1/spreads', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  unbindSpread(spreadId: string) {
    return request(`/api/v1/spreads/${encodeURIComponent(spreadId)}`, {
      method: 'DELETE',
    });
  },
  createSpreadRule(spreadId: string, spec: Record<string, unknown>) {
    return request(`/api/v1/spreads/${encodeURIComponent(spreadId)}/rules`, {
      method: 'POST',
      body: JSON.stringify(spec),
    });
  },
  previewSpreadRule(spreadId: string, ruleId: string, version: number): Promise<SpreadPreview> {
    return request(`/api/v1/spreads/${encodeURIComponent(spreadId)}/rules/${encodeURIComponent(ruleId)}/preview`, {
      method: 'POST',
      body: JSON.stringify({ version }),
    });
  },
  armSpreadRule(spreadId: string, ruleId: string, version: number, preview_token: string) {
    return request(`/api/v1/spreads/${encodeURIComponent(spreadId)}/rules/${encodeURIComponent(ruleId)}/arm`, {
      method: 'POST',
      idempotencyKey: `sparm-${ruleId}-${Date.now()}`,
      body: JSON.stringify({ version, preview_token }),
    });
  },
  disableSpreadRule(spreadId: string, ruleId: string, reason = 'OPERATOR_DISABLED') {
    return request(`/api/v1/spreads/${encodeURIComponent(spreadId)}/rules/${encodeURIComponent(ruleId)}/disable`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    });
  },
  testTelegram(): Promise<{ ok: boolean; trace_id: string; message: string }> {
    return request('/api/v1/notifications/telegram/test', { method: 'POST' });
  },
};
