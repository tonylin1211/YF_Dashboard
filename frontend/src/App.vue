<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import { api, setCsrfToken } from './api';
import type {
  AlertRow,
  AuditRow,
  HealthPayload,
  OrdersPayload,
  OverviewPayload,
  PositionsPayload,
  RuleItem,
  SessionUser,
  SpreadsPayload,
} from './types';
import OverviewPage from './views/OverviewPage.vue';
import PositionsPage from './views/PositionsPage.vue';
import RulesPage from './views/RulesPage.vue';
import OrdersOpsPage from './views/OrdersOpsPage.vue';

const user = ref<SessionUser | null>(null);
const loginUser = ref('operator');
const loginPass = ref('');
const loginErr = ref('');
const loginUserInput = ref<HTMLInputElement | null>(null);
const loginPassInput = ref<HTMLInputElement | null>(null);

async function focusLoginField() {
  await nextTick();
  if (user.value) return;
  if (loginUser.value.trim().length > 0) {
    loginPassInput.value?.focus();
  } else {
    loginUserInput.value?.focus();
  }
}

watch(user, (val) => {
  if (!val) {
    void focusLoginField();
  }
});

const activeTab = ref<'P01' | 'P02' | 'P03' | 'P04'>('P01');
const healthMeta = ref<HealthPayload | null>(null);
const overview = ref<OverviewPayload | null>(null);

const instanceMeta = computed(() => overview.value?.instance ?? healthMeta.value?.instance ?? null);
const currentEnv = computed(() => overview.value?.environment ?? healthMeta.value?.environment ?? '');
const themeColor = computed(() => instanceMeta.value?.ui_theme_color || '#B91C1C');

function syncDocumentTitle() {
  const inst = instanceMeta.value;
  const env = currentEnv.value;
  if (inst && env) {
    document.title = `[${inst.broker_label}][${env}] ${inst.display_name} - Guard`;
  } else {
    document.title = '期權帳務與自動平倉系統 - Guard v3.0';
  }
}

watch([instanceMeta, currentEnv], () => {
  syncDocumentTitle();
});
const positions = ref<PositionsPayload>({ status: 'STALE', last_success_at: null, last_error: null, items: [], groups: [] });
const rules = ref<RuleItem[]>([]);
const orders = ref<OrdersPayload>({ intents: [], broker_orders: [] });
const audit = ref<AuditRow[]>([]);
const alerts = ref<AlertRow[]>([]);
const realizedItems = ref<Array<Record<string, unknown>>>([]);
const spreads = ref<SpreadsPayload>({
  items: [],
  candidates: { suggestions: [], ambiguous_buckets: [] },
  allocated_by_position: {},
});

const toast = ref<{ text: string; isErr: boolean } | null>(null);
const wsOffline = ref(false);
const lastHeartbeatMs = ref<number>(Date.now());

let ws: WebSocket | null = null;
let pollTimer: number | null = null;
let watchdogTimer: number | null = null;

function showToast(text: string, isErr = false) {
  toast.value = { text, isErr };
  window.setTimeout(() => {
    if (toast.value?.text === text) toast.value = null;
  }, 5000);
}

async function refreshAll() {
  if (!user.value) return;
  try {
    const [ov, pos, rl, ord, aud, al, real, sp] = await Promise.all([
      api.getOverview(),
      api.getPositions(),
      api.getRules(),
      api.getOrders(),
      api.getAudit(),
      api.getAlerts(),
      api.getRealized(),
      api.getSpreads(),
    ]);
    overview.value = ov;
    positions.value = pos;
    rules.value = rl.items;
    orders.value = ord;
    audit.value = aud.items;
    alerts.value = al.items;
    realizedItems.value = real.items;
    spreads.value = sp;
  } catch (err) {
    const msg = (err as Error).message;
    if (msg.includes('401')) {
      user.value = null;
    } else {
      showToast(msg, true);
    }
  }
}

function connectWs() {
  if (ws) {
    ws.close();
    ws = null;
  }
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(`${proto}//${window.location.host}/api/v1/events`);
  ws.onopen = () => {
    lastHeartbeatMs.value = Date.now();
    wsOffline.value = false;
  };
  ws.onmessage = () => {
    lastHeartbeatMs.value = Date.now();
    wsOffline.value = false;
  };
  ws.onclose = () => {
    if (user.value) {
      window.setTimeout(() => {
        if (user.value) connectWs();
      }, 2000);
    }
  };
}

async function handleLogin() {
  loginErr.value = '';
  try {
    const s = await api.login(loginUser.value, loginPass.value);
    setCsrfToken(s.csrf_token);
    user.value = s;
    loginPass.value = '';
    await refreshAll();
    connectWs();
  } catch (err) {
    loginErr.value = (err as Error).message;
    void focusLoginField();
  }
}

async function handleLogout() {
  try {
    await api.logout();
  } finally {
    user.value = null;
    setCsrfToken('');
    if (ws) ws.close();
  }
}

async function quickEmergencyHalt() {
  try {
    const res = await api.halt(true, 'HEADER_EMERGENCY_HALT');
    showToast(`緊急停止完成：${String(res.summary || 'OK')}`);
    await refreshAll();
  } catch (err) {
    showToast((err as Error).message, true);
  }
}

function envBadgeClass(env: string) {
  if (env === 'LIVE') return 'badge-live';
  if (env === 'SIM') return 'badge-sim';
  if (env === 'OBSERVE') return 'badge-observe';
  return 'badge-replay';
}

onMounted(async () => {
  void focusLoginField();
  try {
    healthMeta.value = await api.getHealth();
    syncDocumentTitle();
  } catch {
    // 忽略 health 載入失敗
  }
  try {
    const s = await api.getSession();
    setCsrfToken(s.csrf_token);
    user.value = s;
    await refreshAll();
    syncDocumentTitle();
    connectWs();
  } catch {
    // 尚未登入，將鍵盤焦點依帳號是否有值導向帳號或密碼欄
    void focusLoginField();
  }
  pollTimer = window.setInterval(() => {
    if (user.value) refreshAll();
  }, 3000);
  watchdogTimer = window.setInterval(() => {
    if (user.value && Date.now() - lastHeartbeatMs.value > 6000) {
      wsOffline.value = true;
    }
  }, 1000);
});

onUnmounted(() => {
  if (pollTimer) clearInterval(pollTimer);
  if (watchdogTimer) clearInterval(watchdogTimer);
  if (ws) ws.close();
});
</script>

<template>
  <!-- 登入畫面 -->
  <div v-if="!user" style="min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px">
    <div class="card" :style="{ maxWidth: '440px', width: '100%', padding: '24px', borderTop: '5px solid ' + themeColor }">
      <div v-if="instanceMeta" style="display:flex;gap:8px;align-items:center;margin-bottom:8px;flex-wrap:wrap">
        <span class="badge" :style="{ background: themeColor, color: '#fff' }">[{{ instanceMeta.broker_label }}]</span>
        <span class="badge" :class="envBadgeClass(currentEnv)">{{ currentEnv }}</span>
        <span class="mono" style="font-size:12px;color:var(--muted)">{{ instanceMeta.display_name }}</span>
      </div>
      <h2 style="margin:0 0 6px">多券商期權帳務與自動平倉系統</h2>
      <p style="margin:0 0 16px;color:var(--muted);font-size:13px">
        Guard v3.0 獨立實例 ｜ 僅限授權操作者或唯讀檢視者登入
      </p>
      <div v-if="loginErr" class="banner banner-danger">{{ loginErr }}</div>
      <form @submit.prevent="handleLogin" style="display:flex;flex-direction:column;gap:12px">
        <div>
          <label style="display:block;font-size:12px;color:var(--muted)">帳號</label>
          <input ref="loginUserInput" v-model="loginUser" class="input" style="width:100%" autocomplete="username" required />
        </div>
        <div>
          <label style="display:block;font-size:12px;color:var(--muted)">密碼</label>
          <input ref="loginPassInput" v-model="loginPass" type="password" class="input" style="width:100%" autocomplete="current-password" required />
        </div>
        <button type="submit" class="btn btn-primary">登入儀表板</button>
      </form>
      <div style="margin-top:14px;font-size:12px;color:var(--muted)">
        離線 REPLAY 展示預設帳號：<code>operator / operator-replay-123</code> 或唯讀 <code>viewer / viewer-replay-123</code>
      </div>
    </div>
  </div>

  <!-- 主系統畫面 -->
  <div v-else>
    <!-- 固定頂部安全狀態列 (SA v3.0 第 3 節：券商專屬識別色與標籤防誤操作) -->
    <header class="sticky-header" :style="{ borderBottom: '3px solid ' + themeColor }">
      <div class="header-group">
        <span
          v-if="instanceMeta"
          class="badge"
          :style="{ background: themeColor, color: '#fff', fontWeight: 700 }"
        >
          [{{ instanceMeta.broker_label }}] {{ instanceMeta.display_name }}
        </span>
        <strong v-else style="font-size:15px">Guard</strong>
        <template v-if="overview">
          <span class="badge" :class="envBadgeClass(overview.environment)">
            {{ overview.environment }}
          </span>
          <span class="badge badge-muted mono">
            {{ overview.account.alias }} ({{ overview.account.masked_account_id }})
          </span>
          <span class="badge badge-muted mono">
            {{ overview.calendar.trading_day }} · {{ overview.calendar.session_kind }}
          </span>
          <span class="badge" :class="overview.control.halted ? 'badge-err' : 'badge-ok'">
            {{ overview.control.halted ? 'HALTED 停單中' : `ARMED 倒數 ${overview.control.session_auth_remaining_s}s` }}
          </span>
          <span class="badge badge-muted mono">
            啟用規則: {{ overview.control.armed_rules_count }}
          </span>
          <span class="badge" :class="wsOffline ? 'badge-err' : 'badge-ok'">
            {{ wsOffline ? 'WS 離線 (>6s)' : '心跳正常' }}
          </span>
        </template>
      </div>

      <div class="header-group">
        <span style="font-size:12px;color:var(--muted)">{{ user.username }} ({{ user.role }})</span>
        <button
          v-if="user.role === 'OPERATOR'"
          class="btn btn-danger"
          @click="quickEmergencyHalt"
        >
          緊急停止並撤單
        </button>
        <button class="btn btn-sm" @click="handleLogout">登出</button>
      </div>
    </header>

    <!-- 頁籤導覽 P01-P04 -->
    <nav class="nav-bar">
      <button class="nav-tab" :class="{ active: activeTab === 'P01' }" @click="activeTab = 'P01'">P01 帳戶與風險總覽</button>
      <button class="nav-tab" :class="{ active: activeTab === 'P02' }" @click="activeTab = 'P02'">P02 即時部位管理</button>
      <button class="nav-tab" :class="{ active: activeTab === 'P03' }" @click="activeTab = 'P03'">P03 規則與預覽啟用</button>
      <button class="nav-tab" :class="{ active: activeTab === 'P04' }" @click="activeTab = 'P04'">P04 委託稽核與異常處置</button>
    </nav>

    <main class="main-container">
      <div v-if="wsOffline" class="banner banner-danger">
        警告：與伺服器 WebSocket 心跳中斷已超過 6 秒！已自動鎖定前端送單與啟用按鈕，僅保留緊急停止功能。
      </div>
      <div v-if="toast" class="banner" :class="toast.isErr ? 'banner-danger' : 'banner-info'">
        {{ toast.text }}
      </div>

      <OverviewPage
        v-if="activeTab === 'P01' && overview"
        :overview="overview"
        :user="user"
        :ws-offline="wsOffline"
        :realized-items="realizedItems"
        @refresh="refreshAll"
        @notify="showToast"
      />
      <PositionsPage
        v-else-if="activeTab === 'P02'"
        :positions="positions"
        :spreads="spreads"
        :user="user"
        :ws-offline="wsOffline"
        :current-session="overview?.calendar.session_kind === 'NIGHT' ? 'NIGHT' : 'DAY'"
        @refresh="refreshAll"
        @notify="showToast"
      />
      <RulesPage
        v-else-if="activeTab === 'P03'"
        :rules="rules"
        :positions="positions"
        :spreads="spreads"
        :user="user"
        :ws-offline="wsOffline"
        @refresh="refreshAll"
        @notify="showToast"
      />
      <OrdersOpsPage
        v-else-if="activeTab === 'P04'"
        :orders="orders"
        :audit="audit"
        :alerts="alerts"
        :user="user"
        @refresh="refreshAll"
        @notify="showToast"
      />
    </main>
  </div>
</template>
