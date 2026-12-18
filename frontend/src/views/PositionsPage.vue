<script setup lang="ts">
import { computed, ref } from 'vue';
import type { PositionRow, PositionsPayload, RulePreview, SessionUser, SpreadsPayload } from '../types';
import { api } from '../api';

const props = defineProps<{
  positions: PositionsPayload;
  spreads: SpreadsPayload;
  user: SessionUser;
  wsOffline: boolean;
  currentSession?: 'DAY' | 'NIGHT';
}>();

const emit = defineEmits<{
  (e: 'refresh'): void;
  (e: 'notify', msg: string, isErr?: boolean): void;
}>();

const filterProtection = ref<string>('ALL');
const filterSide = ref<string>('ALL');
const filterExpiringOnly = ref<boolean>(false);

const newGroupId = ref('');
const newGroupPurpose = ref('');
const selectedForGroup = ref<string[]>([]);

// v2.0 垂直價差手動配對精靈
const spLabel = ref('');
const spShortKey = ref('');
const spLongKey = ref('');
const spQty = ref<number>(1);
const spEntryShort = ref('');
const spEntryLong = ref('');

const shortPositions = computed(() => props.positions.items.filter((p) => p.side === 'SHORT'));
const longPositions = computed(() => props.positions.items.filter((p) => p.side === 'LONG'));
const futuresPositions = computed(() => props.positions.items.filter((p) => Boolean(p.is_futures)));

// 期貨移動停損／移動停利設定與預覽彈窗狀態
const futModalPos = ref<PositionRow | null>(null);
const futAutoClassify = ref(true);
const futBusy = ref(false);
const futPreview = ref<RulePreview | null>(null);
const futForm = ref({
  id: '',
  session: 'DAY' as 'DAY' | 'NIGHT',
  stop_loss: '40',
  take_profit: '',
  breakeven_activate_pts: '30',
  breakeven_offset_pts: '2',
  trailing_activate_pts: '0',
  trailing_drawback_pts: '20',
  quantity_mode: 'ALL' as 'ALL' | 'FIXED',
  quantity: 1,
  confirm_events: 2,
  confirm_window_ms: 5000,
});

function openFuturesTrailingModal(p: PositionRow) {
  futModalPos.value = p;
  futPreview.value = null;
  futAutoClassify.value = p.classification === 'UNCLASSIFIED';
  const cleanKey = p.contract_key.toLowerCase().replace(/[^a-z0-9]+/g, '_');
  const existingRuleId = p.armed_activation?.rule_id;
  futForm.value = {
    id: existingRuleId || `fut_trail_${cleanKey}_${p.side.toLowerCase()}`,
    session: props.currentSession === 'NIGHT' ? 'NIGHT' : 'DAY',
    stop_loss: p.trailing?.stop_loss ?? '40',
    take_profit: p.trailing?.take_profit ?? '',
    breakeven_activate_pts: p.trailing?.breakeven_activate_pts ?? '30',
    breakeven_offset_pts: p.trailing?.breakeven_offset_pts ?? '2',
    trailing_activate_pts: p.trailing?.trailing_activate_pts ?? '0',
    trailing_drawback_pts: p.trailing?.trailing_drawback_pts ?? '20',
    quantity_mode: 'ALL',
    quantity: p.qty,
    confirm_events: 2,
    confirm_window_ms: 5000,
  };
}

function closeFuturesTrailingModal() {
  futModalPos.value = null;
  futPreview.value = null;
}

async function saveAndPreviewFuturesTrailing() {
  const p = futModalPos.value;
  if (!p) return;
  futBusy.value = true;
  try {
    if (p.classification === 'UNCLASSIFIED' && futAutoClassify.value) {
      await api.classifyPosition(p.position_key, 'INDEPENDENT');
    }
    const payload = {
      id: futForm.value.id.trim(),
      contract_key: p.contract_key,
      side: p.side,
      classification: 'INDEPENDENT',
      session: futForm.value.session,
      metric: 'POINTS',
      stop_loss: futForm.value.stop_loss.trim() || null,
      take_profit: futForm.value.take_profit.trim() || null,
      breakeven_activate_pts: futForm.value.breakeven_activate_pts.trim() || null,
      breakeven_offset_pts: futForm.value.breakeven_offset_pts.trim() || null,
      trailing_activate_pts: futForm.value.trailing_activate_pts.trim() || null,
      trailing_drawback_pts: futForm.value.trailing_drawback_pts.trim() || null,
      quantity_mode: futForm.value.quantity_mode,
      quantity: futForm.value.quantity_mode === 'ALL' ? null : Number(futForm.value.quantity || 1),
      confirm_events: Number(futForm.value.confirm_events || 2),
      confirm_window_ms: Number(futForm.value.confirm_window_ms || 5000),
      enabled: false,
    };
    const saved = (await api.createRule(payload)) as { rule_id: string; version: number };
    futPreview.value = await api.previewRule(saved.rule_id, saved.version, p.position_key);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  } finally {
    futBusy.value = false;
  }
}

async function confirmArmFuturesTrailing() {
  if (!futPreview.value || !futPreview.value.preview_token) return;
  futBusy.value = true;
  try {
    // 若該期貨部位原本已有舊授權，先停用舊授權再套用新版
    if (futModalPos.value?.armed_activation) {
      await api.disableRule(futModalPos.value.armed_activation.rule_id, 'REPLACED_BY_NEW_FUTURES_TRAILING');
    }
    await api.armRule(futPreview.value.rule_id, futPreview.value.rule_version, futPreview.value.preview_token);
    emit(
      'notify',
      futPreview.value.observe_mode
        ? `已啟用期貨移動停損停利模擬監控 ${futPreview.value.rule_id}（OBSERVE_ARMED 零實單 + Telegram）`
        : `已啟用期貨移動停損停利規則 ${futPreview.value.rule_id} v${futPreview.value.rule_version}`,
    );
    closeFuturesTrailingModal();
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  } finally {
    futBusy.value = false;
  }
}

async function quickBindCandidate(cand: SpreadsPayload['candidates']['suggestions'][number]) {
  try {
    await api.bindSpread({
      label: `${cand.strategy_type} ${cand.expiry_date}`,
      short_contract_key: String(cand.short_leg.contract_key),
      long_contract_key: String(cand.long_leg.contract_key),
      allocated_qty: cand.suggested_qty,
      entry_short_price: String(cand.short_leg.avg_price),
      entry_long_price: String(cand.long_leg.avg_price),
      cost_source: 'BROKER_AVG',
      binding_source: 'CANDIDATE_CONFIRMED',
    });
    emit('notify', `已確認並硬持久化垂直價差配對 (${cand.strategy_type})`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function manualBindSpread() {
  try {
    await api.bindSpread({
      label: spLabel.value || `${spShortKey.value} / ${spLongKey.value}`,
      short_contract_key: spShortKey.value,
      long_contract_key: spLongKey.value,
      allocated_qty: spQty.value,
      entry_short_price: spEntryShort.value.trim() || null,
      entry_long_price: spEntryLong.value.trim() || null,
      cost_source: spEntryShort.value.trim() ? 'OPERATOR_CONFIRMED' : 'BROKER_AVG',
      binding_source: 'OPERATOR_MANUAL',
    });
    spLabel.value = '';
    spEntryShort.value = '';
    spEntryLong.value = '';
    emit('notify', '已建立並硬持久化賣近買遠垂直價差組');
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function unbindSpread(spreadId: string) {
  try {
    await api.unbindSpread(spreadId);
    emit('notify', `已解除價差組 ${spreadId} 配對`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

const filteredItems = computed(() => {
  return props.positions.items.filter((item) => {
    if (filterProtection.value !== 'ALL' && item.classification !== filterProtection.value) return false;
    if (filterSide.value !== 'ALL' && item.side !== filterSide.value) return false;
    if (filterExpiringOnly.value && (item.days_to_expiry === null || item.days_to_expiry > 3)) return false;
    return true;
  });
});

async function classify(positionKey: string, cls: 'INDEPENDENT' | 'UNCLASSIFIED') {
  try {
    await api.classifyPosition(positionKey, cls);
    emit('notify', `部位已分類為 ${cls}`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function disableRule(ruleId: string) {
  try {
    await api.disableRule(ruleId, 'DISABLED_FROM_P02');
    emit('notify', `已停用規則 ${ruleId}`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function handleCreateGroup() {
  if (!newGroupId.value || !newGroupPurpose.value || selectedForGroup.value.length === 0) {
    emit('notify', '請填寫群組代號、用途並勾選至少一個部位', true);
    return;
  }
  const members = selectedForGroup.value
    .map((pk) => props.positions.items.find((p) => p.position_key === pk))
    .filter((p): p is NonNullable<typeof p> => Boolean(p))
    .map((p) => ({ contract_key: p.contract_key, side: p.side }));
  try {
    await api.createGroup(newGroupId.value, newGroupPurpose.value, members);
    emit('notify', `已建立保護群組 ${newGroupId.value}（群組成員僅告警，嚴禁自動單腿平倉）`);
    newGroupId.value = '';
    newGroupPurpose.value = '';
    selectedForGroup.value = [];
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}
</script>

<template>
  <div>
    <!-- 篩選列 -->
    <div class="card" style="display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between">
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <label>
          保護分類：
          <select v-model="filterProtection" class="input">
            <option value="ALL">全部</option>
            <option value="UNCLASSIFIED">未分類 (UNCLASSIFIED)</option>
            <option value="INDEPENDENT">獨立部位 (INDEPENDENT)</option>
            <option value="GROUPED">保護群組 (GROUPED)</option>
          </select>
        </label>
        <label>
          方向：
          <select v-model="filterSide" class="input">
            <option value="ALL">全部</option>
            <option value="LONG">多方 (LONG)</option>
            <option value="SHORT">空方 (SHORT)</option>
          </select>
        </label>
        <label style="display:inline-flex;align-items:center;gap:4px;cursor:pointer">
          <input type="checkbox" v-model="filterExpiringOnly" />
          僅顯示 3 日內到期
        </label>
      </div>
      <div style="font-size:12px;color:var(--muted)">
        快照狀態：<strong>{{ positions.status }}</strong>
        <span v-if="positions.last_success_at">｜更新：{{ positions.last_success_at }}</span>
      </div>
    </div>

    <div v-if="positions.last_error" class="banner banner-danger">
      最近一次部位查詢失敗（系統保留前次已知持倉並暫停自動平倉，絕不視為空倉）：{{ positions.last_error }}
    </div>

    <!-- 部位主表 -->
    <div class="card">
      <div class="card-title">即時部位與保護分類清單 ({{ filteredItems.length }})</div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th v-if="user.role === 'OPERATOR'">群組選取</th>
              <th>契約</th>
              <th>方向</th>
              <th>總口數 / 可平量</th>
              <th>外部掛單 / 保留</th>
              <th>平均成本</th>
              <th>買一 / 賣一 (評估價)</th>
              <th>本系統估計毛損益</th>
              <th>到期剩餘</th>
              <th>保護分類</th>
              <th>規則授權</th>
              <th v-if="user.role === 'OPERATOR'">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="filteredItems.length === 0">
              <td colspan="12" style="text-align:center;color:var(--muted)">無符合條件之持倉部位</td>
            </tr>
            <tr v-for="p in filteredItems" :key="p.position_key">
              <td v-if="user.role === 'OPERATOR'">
                <input
                  type="checkbox"
                  :value="p.position_key"
                  v-model="selectedForGroup"
                  :disabled="p.classification === 'GROUPED'"
                />
              </td>
              <td>
                <div class="mono" style="font-weight:700;display:flex;align-items:center;gap:6px">
                  <span>{{ p.contract_key }}</span>
                  <span v-if="p.is_futures" class="badge badge-sim">期貨</span>
                </div>
                <div style="font-size:11px;color:var(--muted)">epoch {{ p.epoch }} · rev {{ p.revision }}</div>
              </td>
              <td>
                <span class="badge" :class="p.side === 'LONG' ? 'badge-ok' : 'badge-err'">
                  {{ p.side }}
                </span>
              </td>
              <td class="mono">
                <strong>{{ p.qty }}</strong> / <span style="color:#60a5fa">{{ p.closeable_qty }}</span>
              </td>
              <td class="mono">{{ p.external_open_qty }} / {{ p.system_reserved_qty }}</td>
              <td class="mono">{{ p.avg_price }}</td>
              <td class="mono">
                {{ p.bid ?? '—' }} / {{ p.ask ?? '—' }}
                <span style="color:#93c5fd">({{ p.eval_price ?? '—' }})</span>
              </td>
              <td
                class="mono"
                :class="p.system_gross_pnl_twd && Number(p.system_gross_pnl_twd) >= 0 ? 'pos-num' : 'neg-num'"
              >
                {{ p.system_gross_pnl_twd ?? '缺報價' }}
              </td>
              <td class="mono">{{ p.days_to_expiry !== null ? p.days_to_expiry + ' 天' : '—' }}</td>
              <td>
                <span
                  class="badge"
                  :class="
                    p.classification === 'INDEPENDENT'
                      ? 'badge-ok'
                      : p.classification === 'GROUPED'
                      ? 'badge-observe'
                      : 'badge-warn'
                  "
                >
                  {{ p.classification }}{{ p.group_id ? ` (${p.group_id})` : '' }}
                </span>
              </td>
              <td>
                <template v-if="p.armed_activation">
                  <span
                    class="badge"
                    :class="p.armed_activation.state === 'OBSERVE_ARMED' ? 'badge-observe' : 'badge-ok'"
                  >
                    {{ p.armed_activation.state || 'ARMED' }}: {{ p.armed_activation.rule_id }} v{{ p.armed_activation.version }}
                  </span>
                  <div v-if="p.trailing?.enabled" class="mono" style="font-size:11px;margin-top:4px;color:#93c5fd">
                    HWM: {{ p.trailing.hwm_profit_pts ?? '—' }}點 ｜動態線: {{ p.trailing.dynamic_trigger_price ?? '待啟動' }}
                    <span v-if="p.trailing.breakeven_armed" class="badge badge-ok" style="margin-left:4px">保本</span>
                    <span v-if="p.trailing.trailing_armed" class="badge badge-ok" style="margin-left:4px">移動中</span>
                  </div>
                </template>
                <span v-else style="color:var(--muted)">未啟用</span>
              </td>
              <td v-if="user.role === 'OPERATOR'">
                <div style="display:flex;gap:6px;flex-wrap:wrap">
                  <button
                    v-if="p.is_futures && p.classification !== 'GROUPED'"
                    class="btn btn-sm btn-ok"
                    :disabled="wsOffline"
                    @click="openFuturesTrailingModal(p)"
                  >
                    {{ p.trailing?.enabled ? '調整移動停損/停利' : '移動停損/停利' }}
                  </button>
                  <button
                    v-if="p.classification === 'UNCLASSIFIED'"
                    class="btn btn-sm btn-primary"
                    :disabled="wsOffline"
                    @click="classify(p.position_key, 'INDEPENDENT')"
                  >
                    設為獨立
                  </button>
                  <button
                    v-if="p.classification === 'INDEPENDENT'"
                    class="btn btn-sm"
                    :disabled="wsOffline || Boolean(p.armed_activation)"
                    @click="classify(p.position_key, 'UNCLASSIFIED')"
                  >
                    取消分類
                  </button>
                  <button
                    v-if="p.armed_activation"
                    class="btn btn-sm btn-danger"
                    @click="disableRule(p.armed_activation.rule_id)"
                  >
                    停用規則
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 期貨部位移動停損／移動停利即時監控卡片區 -->
    <div class="card" style="border-color:#10b981">
      <div class="card-title" style="color:#6ee7b7">
        期貨部位移動停損／移動停利監控（TXF / MXF / TMF · HWM 硬持久化 · 僅以合法五檔對手價觸發）
      </div>
      <div v-if="futuresPositions.length === 0" style="color:var(--muted);font-size:13px">
        目前尚無持倉中之期貨部位；開倉期貨後將自動於此與上方部位列提供「移動停損／停利」即時設定與 HWM 追蹤。
      </div>
      <div v-else class="grid-cards">
        <div
          v-for="fp in futuresPositions"
          :key="'fut-' + fp.position_key"
          class="card"
          style="background:var(--surface-2);margin:0"
        >
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
            <strong class="mono">{{ fp.contract_key }} ({{ fp.side }} × {{ fp.qty }}口)</strong>
            <span
              v-if="fp.armed_activation"
              class="badge"
              :class="fp.armed_activation.state === 'OBSERVE_ARMED' ? 'badge-observe' : 'badge-ok'"
            >
              {{ fp.armed_activation.state || 'ARMED' }}
            </span>
            <span v-else class="badge badge-muted">未設移動停損停利</span>
          </div>
          <div class="mono" style="font-size:12px">
            <div>成本: <strong>{{ fp.avg_price }}</strong> ｜對手評估價: <strong>{{ fp.eval_price ?? '—' }}</strong></div>
            <div>
              估計毛損益:
              <strong :class="fp.system_gross_pnl_twd && Number(fp.system_gross_pnl_twd) >= 0 ? 'pos-num' : 'neg-num'">
                {{ fp.system_gross_pnl_twd ?? '缺報價' }} TWD
              </strong>
            </div>
            <template v-if="fp.trailing?.enabled">
              <div style="margin-top:4px">
                HWM 最高獲利: <strong>{{ fp.trailing.hwm_profit_pts ?? '—' }}</strong> 點
                (最佳價 {{ fp.trailing.hwm_eval_price ?? '—' }})
              </div>
              <div>
                即時動態觸發價: <strong style="color:#fbbf24">{{ fp.trailing.dynamic_trigger_price ?? '待達啟動門檻' }}</strong>
              </div>
              <div style="color:var(--muted);font-size:11px;margin-top:2px">
                硬停損: {{ fp.trailing.stop_loss ?? '—' }}點 ｜封頂停利: {{ fp.trailing.take_profit ?? '—' }}點 ｜保本: {{ fp.trailing.breakeven_activate_pts ?? '—' }}點(+{{ fp.trailing.breakeven_offset_pts ?? '0' }}) ｜移動: {{ fp.trailing.trailing_activate_pts ?? '0' }}點啟動 / 回吐 {{ fp.trailing.trailing_drawback_pts ?? '—' }}點
              </div>
              <div style="margin-top:4px;display:flex;gap:4px;flex-wrap:wrap">
                <span v-if="fp.trailing.breakeven_armed" class="badge badge-ok">移動保本已啟動</span>
                <span v-if="fp.trailing.trailing_armed" class="badge badge-ok">移動停損/停利追蹤中</span>
              </div>
            </template>
          </div>
          <div v-if="user.role === 'OPERATOR' && fp.classification !== 'GROUPED'" style="margin-top:8px;display:flex;gap:6px">
            <button class="btn btn-sm btn-ok" :disabled="wsOffline" @click="openFuturesTrailingModal(fp)">
              {{ fp.trailing?.enabled ? '調整參數' : '設定移動停損/停利' }}
            </button>
            <button v-if="fp.armed_activation" class="btn btn-sm btn-danger" @click="disableRule(fp.armed_activation.rule_id)">
              停用
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 期貨移動停損／停利設定與預覽確認彈窗 -->
    <div v-if="futModalPos" class="modal-backdrop" @click.self="closeFuturesTrailingModal">
      <div class="modal-box">
        <h3 style="margin-top:0">
          期貨移動停損／停利設定：{{ futModalPos.contract_key }} ({{ futModalPos.side }} × {{ futModalPos.qty }}口)
        </h3>
        <div class="mono" style="font-size:12px;color:var(--muted);margin-bottom:10px">
          平均成本: <strong>{{ futModalPos.avg_price }}</strong> ｜對手評估價: <strong>{{ futModalPos.eval_price ?? '—' }}</strong> ｜分類: <strong>{{ futModalPos.classification }}</strong>
        </div>

        <form v-if="!futPreview" @submit.prevent="saveAndPreviewFuturesTrailing" class="form-grid">
          <div>
            <label style="font-size:12px;color:var(--muted)">規則 ID</label>
            <input v-model="futForm.id" class="input mono" style="width:100%" required />
          </div>
          <div>
            <label style="font-size:12px;color:var(--muted)">盤別</label>
            <select v-model="futForm.session" class="input" style="width:100%">
              <option value="DAY">DAY 日盤</option>
              <option value="NIGHT">NIGHT 夜盤</option>
            </select>
          </div>
          <div>
            <label style="font-size:12px;color:var(--muted)">固定硬停損 (點數，選填)</label>
            <input v-model="futForm.stop_loss" class="input mono" style="width:100%" placeholder="如 40" />
          </div>
          <div>
            <label style="font-size:12px;color:var(--muted)">固定封頂停利 (點數，選填)</label>
            <input v-model="futForm.take_profit" class="input mono" style="width:100%" placeholder="留空不設上限" />
          </div>
          <div>
            <label style="font-size:12px;color:var(--muted)">移動保本啟動 (獲利點數，選填)</label>
            <input v-model="futForm.breakeven_activate_pts" class="input mono" style="width:100%" placeholder="如 30" />
          </div>
          <div>
            <label style="font-size:12px;color:var(--muted)">保本緩衝點數 (覆蓋費稅)</label>
            <input v-model="futForm.breakeven_offset_pts" class="input mono" style="width:100%" placeholder="如 2" />
          </div>
          <div>
            <label style="font-size:12px;color:var(--muted)">移動停損/停利啟動 (0=立即移動停損)</label>
            <input v-model="futForm.trailing_activate_pts" class="input mono" style="width:100%" placeholder="0 或如 50" />
          </div>
          <div>
            <label style="font-size:12px;color:var(--muted)">高水位回吐點數 (Drawback)</label>
            <input v-model="futForm.trailing_drawback_pts" class="input mono" style="width:100%" placeholder="如 20" />
          </div>
          <div>
            <label style="font-size:12px;color:var(--muted)">口數模式</label>
            <select v-model="futForm.quantity_mode" class="input" style="width:100%">
              <option value="ALL">ALL 全部可平量</option>
              <option value="FIXED">FIXED 固定口數</option>
            </select>
          </div>
          <div v-if="futForm.quantity_mode === 'FIXED'">
            <label style="font-size:12px;color:var(--muted)">固定口數</label>
            <input v-model.number="futForm.quantity" type="number" min="1" class="input mono" style="width:100%" />
          </div>
          <div>
            <label style="font-size:12px;color:var(--muted)">連續確認筆數 (防抖)</label>
            <input v-model.number="futForm.confirm_events" type="number" min="1" max="20" class="input mono" style="width:100%" />
          </div>
          <div v-if="futModalPos.classification === 'UNCLASSIFIED'" style="grid-column:1 / -1">
            <label style="display:inline-flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
              <input type="checkbox" v-model="futAutoClassify" />
              送出預覽前先將此期貨部位分類為 <strong>INDEPENDENT</strong>（允許獨立監控／自動平倉）
            </label>
          </div>
          <div style="grid-column:1 / -1;display:flex;justify-content:flex-end;gap:10px;margin-top:8px">
            <button type="button" class="btn" @click="closeFuturesTrailingModal">取消</button>
            <button type="submit" class="btn btn-primary" :disabled="futBusy || wsOffline">
              儲存並預覽試算
            </button>
          </div>
        </form>

        <!-- 預覽確認畫面 -->
        <div v-else>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:13px" class="mono">
            <div>平均成本: <strong>{{ futPreview.avg_cost }}</strong></div>
            <div>對手評估價: <strong>{{ futPreview.eval_price ?? '缺報價' }}</strong></div>
            <div>固定硬停損價: <strong>{{ futPreview.stop_loss_trigger_price ?? '—' }}</strong></div>
            <div>固定封頂停利價: <strong>{{ futPreview.take_profit_trigger_price ?? '—' }}</strong></div>
            <div>移動保本啟動價: <strong>{{ futPreview.breakeven_activate_price ?? '—' }}</strong></div>
            <div>移動停損/停利啟動價: <strong>{{ futPreview.trailing_activate_price ?? '—' }}</strong></div>
            <div>初始動態觸發價: <strong style="color:#fbbf24">{{ futPreview.initial_trailing_stop_price ?? '達啟動線後生成' }}</strong></div>
            <div>預估保護限價 (IOC): <strong>{{ futPreview.estimated_limit_price ?? '—' }}</strong></div>
            <div>當下毛損益: <strong>{{ futPreview.current_gross_twd ?? '—' }} TWD</strong></div>
            <div>預計口數 / 可平量: <strong>{{ futPreview.order_qty }} / {{ futPreview.closeable_qty }}</strong></div>
          </div>

          <div v-if="futPreview.warnings && futPreview.warnings.length > 0" class="banner banner-warn" style="margin-top:10px">
            <div v-for="(w, i) in futPreview.warnings" :key="i">⚠ {{ w }}</div>
          </div>
          <div v-if="futPreview.blocking_reasons.length > 0" class="banner banner-danger" style="margin-top:10px">
            <div v-for="(b, i) in futPreview.blocking_reasons" :key="i">✕ {{ b }}</div>
          </div>
          <div class="disclaimer-box" style="margin-top:10px">{{ futPreview.disclaimer }}</div>

          <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:14px">
            <button class="btn" @click="futPreview = null">返回修改</button>
            <button class="btn" @click="closeFuturesTrailingModal">關閉</button>
            <button
              class="btn btn-ok"
              :disabled="!futPreview.can_arm || !futPreview.preview_token || futBusy || wsOffline"
              @click="confirmArmFuturesTrailing"
            >
              {{ futPreview.observe_mode ? '確認啟用模擬監控 (OBSERVE)' : '確認啟用 (30 秒一次性憑證)' }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- v2.0 賣近買遠垂直價差組合卡片區 -->
    <div class="card" style="border-color: #3b82f6">
      <div class="card-title" style="color: #93c5fd">
        v2.0 賣近買遠垂直價差組合 (硬持久化 SQLite WAL · 斷線／重啟自動復原)
      </div>

      <!-- 一鍵無歧義候選建議 -->
      <div
        v-for="(cand, ci) in spreads.candidates.suggestions"
        :key="'sug-' + ci"
        class="banner banner-info"
        style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px"
      >
        <div>
          偵測到無歧義候選配對：<strong>{{ cand.strategy_type }}</strong>（到期 {{ cand.expiry_date }}）
          賣腳 <code class="mono">{{ cand.short_leg.contract_key }}</code> / 買腳 <code class="mono">{{ cand.long_leg.contract_key }}</code>
          × {{ cand.suggested_qty }} 口（開倉淨收 {{ cand.entry_net_credit }} 點）
        </div>
        <button v-if="user.role === 'OPERATOR'" class="btn btn-sm btn-ok" :disabled="wsOffline" @click="quickBindCandidate(cand)">
          確認綁定並硬持久化
        </button>
      </div>

      <!-- 多組歧義拒猜提醒 -->
      <div v-for="(amb, ai) in spreads.candidates.ambiguous_buckets" :key="'amb-' + ai" class="banner banner-warn">
        <strong>多組配對歧義提醒（到期 {{ amb.expiry_date }} {{ amb.right }}）：</strong>{{ amb.reason }}
        （賣腳候選 {{ amb.short_legs.length }} 支 / 買腳候選 {{ amb.long_legs.length }} 支，請使用下方手動配對精靈）
      </div>

      <!-- 已綁定價差組清單 -->
      <div v-if="spreads.items.length === 0" style="color:var(--muted);margin-bottom:10px">
        目前尚無已綁定之賣近買遠垂直價差組
      </div>
      <div v-else class="grid-cards">
        <div
          v-for="sp in spreads.items"
          :key="sp.spread_id"
          class="card"
          :style="sp.status === 'BROKEN_PAIR' ? 'border-color:#ef4444;margin:0' : 'background:var(--surface-2);margin:0'"
        >
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
            <strong>{{ sp.label }}</strong>
            <span
              class="badge"
              :class="sp.status === 'ACTIVE' ? 'badge-ok' : sp.status === 'BROKEN_PAIR' ? 'badge-err' : 'badge-muted'"
            >
              {{ sp.status }}
            </span>
          </div>
          <div style="font-size:12px" class="mono">
            <div>類型: {{ sp.strategy_type }} × {{ sp.allocated_qty }} 口（寬 {{ sp.strike_width }}）</div>
            <div>賣腳(S): {{ sp.short_contract_key }} @ {{ sp.entry_short_price }}</div>
            <div>買腳(L): {{ sp.long_contract_key }} @ {{ sp.entry_long_price }}</div>
            <div>開倉淨收: <strong>{{ sp.entry_net_credit }}</strong> 點（上限 +{{ sp.max_profit_twd }} / 最大風險 -{{ sp.max_risk_twd }} TWD）</div>
            <div style="margin-top:4px">
              即時平倉淨價: <strong>{{ sp.live.eval_net_cost ?? '—' }}</strong>
              ｜毛損益:
              <strong :class="sp.live.gross_twd && Number(sp.live.gross_twd) >= 0 ? 'pos-num' : 'neg-num'">
                {{ sp.live.gross_twd ?? '—' }} TWD ({{ sp.live.profit_pct ?? '—' }}%)
              </strong>
            </div>
            <div>
              HWM 最高獲利: <strong>{{ sp.trailing.hwm_profit_pts ?? '—' }}</strong> 點 (最低淨成本 {{ sp.trailing.lowest_close_cost ?? '—' }})
              ｜動態線: <strong>{{ sp.live.dynamic_trigger_cost ?? '—' }}</strong>
            </div>
            <div style="margin-top:4px;display:flex;gap:4px;flex-wrap:wrap">
              <span v-if="sp.trailing.breakeven_armed" class="badge badge-ok">保本已啟動</span>
              <span v-if="sp.trailing.trailing_armed" class="badge badge-ok">移動停利已啟動</span>
              <span v-if="!sp.live.valid_quote" class="badge badge-warn">報價過濾: {{ sp.live.reject_reason }}</span>
              <span v-if="sp.latest_activation" class="badge badge-sim">{{ sp.latest_activation.state }}: {{ sp.latest_activation.rule_id }}</span>
            </div>
          </div>
          <div v-if="user.role === 'OPERATOR' && sp.status !== 'CLOSED'" style="margin-top:8px">
            <button class="btn btn-sm btn-danger" @click="unbindSpread(sp.spread_id)">解除配對</button>
          </div>
        </div>
      </div>

      <!-- 手動配對精靈（支援多組與共用腳位） -->
      <div v-if="user.role === 'OPERATOR'" style="margin-top:10px;padding-top:10px;border-top:1px solid var(--border)">
        <div style="font-size:12px;color:var(--muted);margin-bottom:6px">手動綁定垂直價差精靈（支援多組同時並存與共用履約價拆分配對）</div>
        <div class="form-grid">
          <input v-model="spLabel" class="input" placeholder="自訂組別名稱，如 12W4 Call價差#1" />
          <select v-model="spShortKey" class="input mono">
            <option value="">選擇賣方腳 (SHORT)</option>
            <option v-for="p in shortPositions" :key="p.position_key" :value="p.contract_key">
              {{ p.contract_key }} (總{{ p.qty }}/已配{{ spreads.allocated_by_position[p.position_key] || 0 }})
            </option>
          </select>
          <select v-model="spLongKey" class="input mono">
            <option value="">選擇買方腳 (LONG 保護腳)</option>
            <option v-for="p in longPositions" :key="p.position_key" :value="p.contract_key">
              {{ p.contract_key }} (總{{ p.qty }}/已配{{ spreads.allocated_by_position[p.position_key] || 0 }})
            </option>
          </select>
          <input v-model.number="spQty" type="number" min="1" class="input mono" placeholder="配對口數" />
          <input v-model="spEntryShort" class="input mono" placeholder="賣腳進場價(留空用券商均價)" />
          <input v-model="spEntryLong" class="input mono" placeholder="買腳進場價(留空用券商均價)" />
          <button class="btn btn-primary" :disabled="wsOffline || !spShortKey || !spLongKey" @click="manualBindSpread">
            綁定並寫入 SQLite
          </button>
        </div>
      </div>
    </div>

    <!-- 建立保護群組表單 -->
    <div v-if="user.role === 'OPERATOR'" class="card">
      <div class="card-title">建立避險／價差保護群組 (GROUPED — 第一版僅告警，嚴禁自動單腿平倉)</div>
      <div class="form-grid">
        <input v-model="newGroupId" class="input" placeholder="群組代號，例如 hedge_spread_1" />
        <input v-model="newGroupPurpose" class="input" placeholder="群組用途，例如 價差保護組合" />
        <button class="btn btn-primary" :disabled="wsOffline || selectedForGroup.length === 0" @click="handleCreateGroup">
          將已勾選 {{ selectedForGroup.length }} 筆部位加入保護群組
        </button>
      </div>
    </div>
  </div>
</template>
