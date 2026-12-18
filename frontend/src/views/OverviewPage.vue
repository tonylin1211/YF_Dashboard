<script setup lang="ts">
import { ref } from 'vue';
import type { OverviewPayload, SessionUser } from '../types';
import { api } from '../api';

const props = defineProps<{
  overview: OverviewPayload;
  user: SessionUser;
  wsOffline: boolean;
  realizedItems: Array<Record<string, unknown>>;
}>();

const emit = defineEmits<{
  (e: 'refresh'): void;
  (e: 'notify', msg: string, isErr?: boolean): void;
}>();

const armPassword = ref('');
const armLast4 = ref('');
const armSessionKind = ref<'DAY' | 'NIGHT'>('DAY');
const armMinutes = ref<number>(240);
const armLoading = ref(false);

async function handleArmSession() {
  armLoading.value = true;
  try {
    await api.armSession(armPassword.value, armLast4.value, armSessionKind.value, armMinutes.value);
    armPassword.value = '';
    emit('notify', '已通過二次驗證並啟用本次交易時段授權');
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  } finally {
    armLoading.value = false;
  }
}

async function ackAlert(alertId: string) {
  try {
    await api.ackAlert(alertId, '於 P01 總覽確認已讀');
    emit('notify', `已記錄告警 ${alertId} 已讀（不解除任何交易鎖定）`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

function fmtNum(v: string | null | undefined) {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (Number.isNaN(n)) return v;
  return n.toLocaleString('zh-TW', { maximumFractionDigits: 2 });
}

function numClass(v: string | null | undefined) {
  if (!v) return '';
  const n = Number(v);
  if (Number.isNaN(n) || n === 0) return '';
  return n > 0 ? 'pos-num' : 'neg-num';
}
</script>

<template>
  <div>
    <!-- 高嚴重度置頂告警 -->
    <div v-if="overview.pinned_alerts.length > 0" class="card" style="border-color: #ef4444">
      <div class="card-title" style="color: #fca5a5">
        置頂高嚴重度未確認告警 ({{ overview.pinned_alerts.length }})
      </div>
      <div v-for="al in overview.pinned_alerts" :key="al.alert_id" style="display:flex;justify-content:space-between;align-items:center;padding:6px 0;border-bottom:1px solid var(--border)">
        <div>
          <span class="badge badge-err">{{ al.severity }}</span>
          <strong style="margin-left:8px">{{ al.code }}</strong>
          <span style="margin-left:8px">{{ al.message }}</span>
          <span class="mono" style="margin-left:8px;color:var(--muted);font-size:12px">{{ al.created_at }}</span>
        </div>
        <button
          v-if="user.role === 'OPERATOR'"
          class="btn btn-sm"
          @click="ackAlert(al.alert_id)"
        >
          確認已讀
        </button>
      </div>
    </div>

    <!-- KPI 卡片區 -->
    <div class="grid-cards">
      <div class="card">
        <div class="card-title">權益數 / 權益總值 ({{ overview.margin.currency }})</div>
        <div class="kpi-value mono">{{ fmtNum(overview.margin.equity) }}</div>
        <div style="color:var(--muted);font-size:12px;margin-top:4px">
          權益總值: <span class="mono">{{ fmtNum(overview.margin.equity_amount) }}</span>
          ｜ 狀態: <strong>{{ overview.margin.status }}</strong>
        </div>
      </div>

      <div class="card">
        <div class="card-title">可用保證金 / 原始與維持保證金</div>
        <div class="kpi-value mono">{{ fmtNum(overview.margin.available_margin) }}</div>
        <div style="color:var(--muted);font-size:12px;margin-top:4px">
          原始: <span class="mono">{{ fmtNum(overview.margin.initial_margin) }}</span>
          ｜ 維持: <span class="mono">{{ fmtNum(overview.margin.maintenance_margin) }}</span>
        </div>
      </div>

      <div class="card">
        <div class="card-title">風險指標 (%) / 單日淨變動</div>
        <div class="kpi-value mono">
          {{ overview.margin.risk_indicator_pct ? overview.margin.risk_indicator_pct + '%' : '未驗證 / 缺值' }}
        </div>
        <div style="color:var(--muted);font-size:12px;margin-top:4px">
          單位驗證: {{ overview.margin.risk_indicator_verified ? '已驗證' : '未驗證(不評估門檻)' }}
          ｜ 當日淨變動:
          <span class="mono" :class="numClass(overview.margin.daily_net_change_twd)">
            {{ fmtNum(overview.margin.daily_net_change_twd) }}
          </span>
        </div>
      </div>

      <div class="card">
        <div class="card-title">損益分列（未實現毛損益 vs 已實現淨損益）</div>
        <div style="display:flex;flex-direction:column;gap:4px">
          <div>
            本系統即時估值(毛):
            <strong class="mono" :class="numClass(overview.pnl.system_unrealized_gross_twd)">
              {{ fmtNum(overview.pnl.system_unrealized_gross_twd) }} TWD
            </strong>
          </div>
          <div>
            券商未實現參考:
            <strong class="mono" :class="numClass(overview.pnl.broker_unrealized_twd)">
              {{ fmtNum(overview.pnl.broker_unrealized_twd) }} TWD
            </strong>
          </div>
          <div>
            已實現淨損益(30日):
            <strong class="mono" :class="numClass(overview.pnl.realized_net_twd)">
              {{ fmtNum(overview.pnl.realized_net_twd) }} TWD
            </strong>
          </div>
        </div>
        <div style="color:var(--muted);font-size:11px;margin-top:6px">{{ overview.pnl.note }}</div>
      </div>
    </div>

    <!-- 部位與交易時段授權卡片 -->
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:14px">
      <div class="card">
        <div class="card-title">部位分類與執行摘要</div>
        <div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:10px">
          <span class="badge badge-muted">總部位: {{ overview.positions_summary.total }}</span>
          <span class="badge badge-warn">未分類(禁平倉): {{ overview.positions_summary.unclassified }}</span>
          <span class="badge badge-ok">獨立部位: {{ overview.positions_summary.independent }}</span>
          <span class="badge badge-observe">保護群組(僅告警): {{ overview.positions_summary.grouped }}</span>
        </div>
        <div style="font-size:13px;color:var(--muted)">
          <div>本時段已送單次數：<span class="mono">{{ overview.control.session_orders_used }} / {{ overview.control.session_orders_limit }}</span></div>
          <div>未解案件 (UNKNOWN/MANUAL)：<strong class="mono">{{ overview.control.unresolved_intents_count }}</strong></div>
          <div>本機剩餘磁碟空間：<span class="mono">{{ overview.health.free_mib }} MiB</span>（{{ overview.health.disk_ok ? '正常' : '空間不足停單' }}）</div>
          <div>事件佇列深度：<span class="mono">{{ overview.health.queue_depth }}</span></div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">啟用本次交易時段授權 (二次驗證)</div>
        <div v-if="overview.instance" class="banner banner-info" style="margin-bottom:10px;font-size:13px">
          <strong>目前操作券商與帳戶：</strong>
          [{{ overview.instance.broker_label }}] {{ overview.instance.display_name }} ／
          <strong class="mono">{{ overview.account.alias }} ({{ overview.account.masked_account_id }})</strong>
          <div v-if="overview.capabilities?.sim_hours_note" style="font-size:12px;margin-top:4px;color:var(--muted)">
            能力提示：{{ overview.capabilities.sim_hours_note }}
          </div>
        </div>
        <div v-if="overview.environment === 'OBSERVE'" class="banner banner-warn">
          目前為 OBSERVE 唯讀觀察模式，系統禁止啟用任何自動平倉授權。
        </div>
        <div v-else-if="user.role !== 'OPERATOR'" class="banner banner-info">
          目前登入為 VIEWER 唯讀檢視者，無法操作交易授權。
        </div>
        <form v-else @submit.prevent="handleArmSession" class="form-grid">
          <div>
            <label style="display:block;font-size:12px;color:var(--muted)">操作者密碼再次確認</label>
            <input v-model="armPassword" type="password" class="input" style="width:100%" required placeholder="輸入密碼" />
          </div>
          <div>
            <label style="display:block;font-size:12px;color:var(--muted)">帳戶末四碼 ({{ overview.account.masked_account_id }})</label>
            <input v-model="armLast4" type="text" class="input mono" style="width:100%" required placeholder="例如 9888" />
          </div>
          <div>
            <label style="display:block;font-size:12px;color:var(--muted)">授權盤別</label>
            <select v-model="armSessionKind" class="input" style="width:100%">
              <option value="DAY">DAY 日盤</option>
              <option value="NIGHT">NIGHT 夜盤</option>
            </select>
          </div>
          <div>
            <label style="display:block;font-size:12px;color:var(--muted)">有效分鐘數 (上限 720)</label>
            <input v-model.number="armMinutes" type="number" min="1" max="720" class="input mono" style="width:100%" />
          </div>
          <div style="grid-column:1 / -1;display:flex;align-items:center;gap:10px">
            <button
              type="submit"
              class="btn btn-ok"
              :disabled="armLoading || wsOffline"
            >
              {{ armLoading ? '驗證中...' : '確認啟用本時段授權' }}
            </button>
            <span style="font-size:12px;color:var(--muted)">
              目前狀態：{{ overview.control.halted ? '停單中 (HALTED)' : `已授權至 ${overview.control.session_auth_until}` }}
            </span>
          </div>
        </form>
      </div>
    </div>

    <!-- 已實現損益歷史表 -->
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
        <div class="card-title" style="margin:0">歷史已平倉／已結算紀錄（近 30 日已實現損益，非目前持倉｜共 {{ realizedItems.length }} 筆）</div>
        <a href="/api/v1/realized?format=csv" class="btn btn-sm" style="text-decoration:none">匯出安全 CSV</a>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>交易日</th>
              <th>契約</th>
              <th>方向</th>
              <th>口數</th>
              <th>開倉價</th>
              <th>平倉價</th>
              <th>毛損益</th>
              <th>手續費</th>
              <th>稅</th>
              <th>淨損益</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="realizedItems.length === 0">
              <td colspan="10" style="text-align:center;color:var(--muted)">近 30 日尚無已實現平倉紀錄</td>
            </tr>
            <tr v-for="(r, i) in realizedItems" :key="i">
              <td class="mono">{{ r.trading_day }}</td>
              <td class="mono">{{ r.contract_key }}</td>
              <td>{{ r.side }}</td>
              <td class="mono">{{ r.qty }}</td>
              <td class="mono">{{ r.open_price }}</td>
              <td class="mono">{{ r.close_price }}</td>
              <td class="mono">{{ r.gross_pnl }}</td>
              <td class="mono">{{ r.fee }}</td>
              <td class="mono">{{ r.tax }}</td>
              <td class="mono" :class="numClass(String(r.net_pnl))">{{ r.net_pnl }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>
