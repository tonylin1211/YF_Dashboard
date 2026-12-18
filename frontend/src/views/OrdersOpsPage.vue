<script setup lang="ts">
import { ref } from 'vue';
import type { AlertRow, AuditRow, OrdersPayload, SessionUser } from '../types';
import { api } from '../api';

defineProps<{
  orders: OrdersPayload;
  audit: AuditRow[];
  alerts: AlertRow[];
  user: SessionUser;
}>();

const emit = defineEmits<{
  (e: 'refresh'): void;
  (e: 'notify', msg: string, isErr?: boolean): void;
}>();

const lastHaltResult = ref<Record<string, unknown> | null>(null);

async function doHalt(cancelOwned: boolean) {
  try {
    const res = await api.halt(cancelOwned, cancelOwned ? 'OPERATOR_HALT_AND_CANCEL' : 'OPERATOR_PAUSE_NEW_ORDERS');
    lastHaltResult.value = res;
    emit('notify', `緊急停止已完成：${String(res.summary || 'OK')}`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function doReconcile() {
  try {
    const res = await api.reconcile();
    emit('notify', `已送出全量唯讀對帳請求 (trace_id=${res.trace_id})`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function ackAlert(alertId: string) {
  try {
    await api.ackAlert(alertId, '於 P04 異常處理頁確認已讀');
    emit('notify', `已記錄告警 ${alertId} 已讀`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function testTelegram() {
  try {
    const res = await api.testTelegram();
    emit('notify', `${res.message} (trace_id=${res.trace_id})`);
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}
</script>

<template>
  <div>
    <!-- 控制與緊急操作面板 -->
    <div v-if="user.role === 'OPERATOR'" class="card">
      <div class="card-title">異常處置與緊急控制（緊急停止最高優先，不受版本鎖阻擋）</div>
      <div style="display:flex;gap:10px;flex-wrap:wrap">
        <button class="btn btn-warn" @click="doHalt(false)">暫停所有新單 (保留在途)</button>
        <button class="btn btn-danger" @click="doHalt(true)">緊急停止並撤銷本系統自有掛單</button>
        <button class="btn btn-primary" @click="doReconcile">立即執行全量唯讀對帳</button>
        <button class="btn btn-ok" @click="testTelegram">發送 Telegram 測試訊息</button>
      </div>
      <div v-if="lastHaltResult" style="margin-top:10px;padding:8px;background:#0b1220;border-radius:6px" class="mono">
        最近停止回報：{{ JSON.stringify(lastHaltResult) }}
      </div>
    </div>

    <!-- 平倉意圖與委託成交追蹤鏈 -->
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
        <div class="card-title" style="margin:0">平倉意圖與完整追蹤鏈 ({{ orders.intents.length }})</div>
        <a href="/api/v1/orders?format=csv" class="btn btn-sm" style="text-decoration:none">匯出安全 CSV</a>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>時間</th>
              <th>trace_id</th>
              <th>契約 / 方向</th>
              <th>原因</th>
              <th>申請量 / 保留量</th>
              <th>限價</th>
              <th>狀態 / 結果</th>
              <th>委託 / 成交摘要</th>
              <th>詳細說明</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="orders.intents.length === 0">
              <td colspan="9" style="text-align:center;color:var(--muted)">目前尚無平倉意圖紀錄</td>
            </tr>
            <tr v-for="it in orders.intents" :key="it.intent_id">
              <td class="mono">{{ it.created_at }}</td>
              <td class="mono">{{ it.trace_id }}</td>
              <td class="mono">{{ it.contract_key }} ({{ it.side }})</td>
              <td>{{ it.reason }}</td>
              <td class="mono">{{ it.requested_qty }} / {{ it.reserved_qty }}</td>
              <td class="mono">{{ it.limit_price }}</td>
              <td>
                <span class="badge" :class="it.state === 'MANUAL' || it.state === 'UNKNOWN' ? 'badge-err' : 'badge-ok'">
                  {{ it.state }}
                </span>
                <span v-if="it.outcome" style="margin-left:4px;font-size:12px">{{ it.outcome }}</span>
              </td>
              <td class="mono">
                委託 {{ it.orders.length }} / 成交 {{ it.fills.length }} 筆
              </td>
              <td>{{ it.detail_message ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 告警歷史 -->
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
        <div class="card-title" style="margin:0">系統與風控告警紀錄 ({{ alerts.length }})</div>
        <a href="/api/v1/alerts?format=csv" class="btn btn-sm" style="text-decoration:none">匯出安全 CSV</a>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>時間</th>
              <th>等級</th>
              <th>代碼</th>
              <th>契約</th>
              <th>訊息</th>
              <th>外送狀態</th>
              <th>確認已讀</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="alerts.length === 0">
              <td colspan="7" style="text-align:center;color:var(--muted)">尚無告警紀錄</td>
            </tr>
            <tr v-for="al in alerts" :key="al.alert_id">
              <td class="mono">{{ al.created_at }}</td>
              <td><span class="badge" :class="al.severity === 'CRITICAL' || al.severity === 'HIGH' ? 'badge-err' : 'badge-warn'">{{ al.severity }}</span></td>
              <td class="mono">{{ al.code }}</td>
              <td class="mono">{{ al.contract_key ?? '—' }}</td>
              <td>{{ al.message }}</td>
              <td>
                <div>{{ al.delivery_state }}</div>
                <div v-if="al.channels && al.channels.length" style="display:flex;gap:4px;margin-top:2px;flex-wrap:wrap">
                  <span v-for="ch in al.channels" :key="ch.channel" class="badge badge-muted" style="font-size:10px">
                    {{ ch.channel }}:{{ ch.delivery_state }}
                  </span>
                </div>
              </td>
              <td>
                <template v-if="al.acknowledged">
                  <span style="color:var(--muted)">已讀 ({{ al.acknowledged_by }})</span>
                </template>
                <button v-else-if="user.role === 'OPERATOR'" class="btn btn-sm" @click="ackAlert(al.alert_id)">確認已讀</button>
                <span v-else>未讀</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 不可變稽核日誌 -->
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
        <div class="card-title" style="margin:0">稽核事件日誌 (最新 {{ audit.length }} 筆)</div>
        <a href="/api/v1/audit?format=csv" class="btn btn-sm" style="text-decoration:none">匯出安全 CSV</a>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>序號</th>
              <th>時間</th>
              <th>trace_id</th>
              <th>事件類型</th>
              <th>操作者</th>
              <th>契約</th>
              <th>說明</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="ev in audit" :key="ev.event_id">
              <td class="mono">{{ ev.seq }}</td>
              <td class="mono">{{ ev.ts }}</td>
              <td class="mono">{{ ev.trace_id }}</td>
              <td class="mono">{{ ev.event_type }}</td>
              <td>{{ ev.actor }}</td>
              <td class="mono">{{ ev.contract_key ?? '—' }}</td>
              <td>{{ ev.reason }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>
