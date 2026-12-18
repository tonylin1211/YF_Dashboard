<script setup lang="ts">
import { ref } from 'vue';
import type { PositionsPayload, RuleItem, RulePreview, SessionUser, SpreadPreview, SpreadsPayload } from '../types';
import { api } from '../api';

const props = defineProps<{
  rules: RuleItem[];
  positions: PositionsPayload;
  spreads: SpreadsPayload;
  user: SessionUser;
  wsOffline: boolean;
}>();

const emit = defineEmits<{
  (e: 'refresh'): void;
  (e: 'notify', msg: string, isErr?: boolean): void;
}>();

// 新增草稿表單
const form = ref({
  id: 'rule_tmf_sl_1',
  contract_key: 'TMF-20261216',
  side: 'LONG' as 'LONG' | 'SHORT',
  classification: 'INDEPENDENT' as 'INDEPENDENT' | 'GROUPED',
  session: 'DAY' as 'DAY' | 'NIGHT',
  metric: 'POINTS' as 'PRICE' | 'POINTS' | 'PERCENT' | 'TWD',
  stop_loss: '40',
  take_profit: '80',
  breakeven_activate_pts: '',
  breakeven_offset_pts: '',
  trailing_activate_pts: '',
  trailing_drawback_pts: '',
  quantity_mode: 'ALL' as 'ALL' | 'FIXED',
  quantity: null as number | null,
  confirm_events: 2,
  confirm_window_ms: 5000,
  enabled: false,
});

const yamlText = ref('');
const showImport = ref(false);
const previewData = ref<RulePreview | null>(null);
const previewBusy = ref(false);

// v2.0 垂直價差規則表單與預覽
const spForm = ref({
  id: 'spread_rule_1',
  spread_id: '',
  session: 'DAY' as 'DAY' | 'NIGHT',
  quantity_mode: 'ALL' as 'ALL' | 'FIXED',
  quantity: null as number | null,
  hard_sl_pct_of_credit: '100',
  hard_tp_pct_of_credit: '85',
  breakeven_activate_pct: '35',
  breakeven_offset_pts: '2',
  trailing_activate_pct: '50',
  trailing_drawback_pts: '10',
  confirm_events: 2,
  confirm_window_ms: 5000,
});
const spreadPreview = ref<SpreadPreview | null>(null);

async function saveSpreadRuleDraft() {
  if (!spForm.value.spread_id) {
    emit('notify', '請先選擇一個有效的垂直價差組', true);
    return;
  }
  const payload = {
    id: spForm.value.id,
    spread_id: spForm.value.spread_id,
    session: spForm.value.session,
    quantity_mode: spForm.value.quantity_mode,
    quantity: spForm.value.quantity_mode === 'ALL' ? null : Number(spForm.value.quantity || 1),
    hard_sl_pct_of_credit: spForm.value.hard_sl_pct_of_credit.trim() || null,
    hard_sl_twd: null,
    hard_tp_pct_of_credit: spForm.value.hard_tp_pct_of_credit.trim() || null,
    breakeven_activate_pct: spForm.value.breakeven_activate_pct.trim() || null,
    breakeven_offset_pts: spForm.value.breakeven_offset_pts.trim() || null,
    trailing_activate_pct: spForm.value.trailing_activate_pct.trim() || null,
    trailing_drawback_pts: spForm.value.trailing_drawback_pts.trim() || null,
    trailing_drawback_pct: null,
    confirm_events: spForm.value.confirm_events,
    confirm_window_ms: spForm.value.confirm_window_ms,
    enabled: false,
  };
  try {
    await api.createSpreadRule(spForm.value.spread_id, payload);
    emit('notify', `已儲存垂直價差規則草稿 ${payload.id}`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function openSpreadPreview(spreadId: string, ruleId: string, version: number) {
  try {
    spreadPreview.value = await api.previewSpreadRule(spreadId, ruleId, version);
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function confirmArmSpread() {
  if (!spreadPreview.value || !spreadPreview.value.preview_token) return;
  try {
    await api.armSpreadRule(
      spreadPreview.value.spread_id,
      spreadPreview.value.rule_id,
      spreadPreview.value.rule_version,
      spreadPreview.value.preview_token,
    );
    emit('notify', `已啟用垂直價差模擬監控規則 ${spreadPreview.value.rule_id}（Phase 1 OBSERVE_ARMED 零實單）`);
    spreadPreview.value = null;
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function disableSpreadRule(spreadId: string, ruleId: string) {
  try {
    await api.disableSpreadRule(spreadId, ruleId);
    emit('notify', `已停用垂直價差規則 ${ruleId}`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function saveDraft() {
  const payload = {
    ...form.value,
    stop_loss: form.value.stop_loss?.trim() || null,
    take_profit: form.value.take_profit?.trim() || null,
    breakeven_activate_pts: form.value.breakeven_activate_pts?.trim() || null,
    breakeven_offset_pts: form.value.breakeven_offset_pts?.trim() || null,
    trailing_activate_pts: form.value.trailing_activate_pts?.trim() || null,
    trailing_drawback_pts: form.value.trailing_drawback_pts?.trim() || null,
    quantity: form.value.quantity_mode === 'ALL' ? null : Number(form.value.quantity || 1),
    enabled: false,
  };
  try {
    await api.createRule(payload);
    emit('notify', `已儲存規則草稿 ${payload.id}（需經預覽試算才可啟用）`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function importYaml() {
  try {
    const res = (await api.importRulesYaml(yamlText.value)) as { imported_rules: unknown[]; imported_groups: number };
    emit('notify', `匯入成功：群組 ${res.imported_groups} 筆，規則草稿 ${res.imported_rules.length} 筆`);
    showImport.value = false;
    yamlText.value = '';
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function openPreview(rule: RuleItem) {
  const matchingPos = props.positions.items.find(
    (p) => p.contract_key === rule.spec.contract_key && p.side === rule.spec.side,
  );
  if (!matchingPos) {
    emit('notify', `目前查無對應持倉 ${rule.spec.contract_key} (${rule.spec.side})，無法試算預覽`, true);
    return;
  }
  previewBusy.value = true;
  try {
    previewData.value = await api.previewRule(rule.rule_id, rule.version, matchingPos.position_key);
  } catch (err) {
    emit('notify', (err as Error).message, true);
  } finally {
    previewBusy.value = false;
  }
}

async function confirmArm() {
  if (!previewData.value || !previewData.value.preview_token) return;
  try {
    await api.armRule(previewData.value.rule_id, previewData.value.rule_version, previewData.value.preview_token);
    emit('notify', `規則 ${previewData.value.rule_id} v${previewData.value.rule_version} 已成功啟用 (ARMED)`);
    previewData.value = null;
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}

async function disableRule(ruleId: string) {
  try {
    await api.disableRule(ruleId, 'DISABLED_FROM_P03');
    emit('notify', `已停用規則 ${ruleId}`);
    emit('refresh');
  } catch (err) {
    emit('notify', (err as Error).message, true);
  }
}
</script>

<template>
  <div>
    <!-- 規則列表 -->
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px">
        <div class="card-title" style="margin:0">規則版本清單 ({{ rules.length }})</div>
        <div style="display:flex;gap:8px">
          <a href="/api/v1/rules/export" class="btn btn-sm" style="text-decoration:none">安全匯出 YAML (enabled=false)</a>
          <button v-if="user.role === 'OPERATOR'" class="btn btn-sm btn-primary" @click="showImport = !showImport">
            {{ showImport ? '關閉匯入' : '匯入規則 YAML' }}
          </button>
        </div>
      </div>

      <div v-if="showImport" style="margin-bottom:12px">
        <textarea v-model="yamlText" rows="6" class="input mono" style="width:100%" placeholder="貼上符合 schema_version: '1.0' 之規則 YAML..."></textarea>
        <button class="btn btn-primary btn-sm" style="margin-top:6px" @click="importYaml">驗證並匯入草稿</button>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>規則 ID / 版本</th>
              <th>契約 / 方向</th>
              <th>分類 / 盤別</th>
              <th>指標與門檻 (SL / TP)</th>
              <th>口數模式</th>
              <th>確認防抖</th>
              <th>授權狀態</th>
              <th v-if="user.role === 'OPERATOR'">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="rules.length === 0">
              <td colspan="8" style="text-align:center;color:var(--muted)">尚未建立任何規則草稿</td>
            </tr>
            <tr v-for="r in rules" :key="r.rule_id">
              <td class="mono">
                <strong>{{ r.rule_id }}</strong>
                <span style="color:var(--muted)"> v{{ r.version }}</span>
              </td>
              <td class="mono">{{ r.spec.contract_key }} ({{ r.spec.side }})</td>
              <td>{{ r.spec.classification }} / {{ r.spec.session }}</td>
              <td class="mono">
                <div>{{ r.spec.metric }}｜SL: {{ r.spec.stop_loss ?? '—' }} ｜TP: {{ r.spec.take_profit ?? '—' }}</div>
                <div
                  v-if="r.spec.breakeven_activate_pts || r.spec.trailing_drawback_pts"
                  style="font-size:11px;color:#6ee7b7"
                >
                  保本: {{ r.spec.breakeven_activate_pts ?? '—' }}點(+{{ r.spec.breakeven_offset_pts ?? '0' }}) ｜移動: {{ r.spec.trailing_activate_pts ?? '0' }}點啟動 / 回吐{{ r.spec.trailing_drawback_pts ?? '—' }}點
                </div>
              </td>
              <td class="mono">{{ r.spec.quantity_mode }} {{ r.spec.quantity ?? '' }}</td>
              <td class="mono">{{ r.spec.confirm_events }} 筆 / {{ r.spec.confirm_window_ms }}ms</td>
              <td>
                <span
                  v-if="r.latest_activation"
                  class="badge"
                  :class="
                    r.latest_activation.state === 'ARMED'
                      ? 'badge-ok'
                      : r.latest_activation.state === 'OBSERVE_ARMED'
                      ? 'badge-observe'
                      : 'badge-muted'
                  "
                >
                  {{ r.latest_activation.state }}
                </span>
                <span v-else class="badge badge-muted">DRAFT</span>
              </td>
              <td v-if="user.role === 'OPERATOR'">
                <div style="display:flex;gap:6px">
                  <button
                    class="btn btn-sm btn-primary"
                    :disabled="previewBusy || wsOffline"
                    @click="openPreview(r)"
                  >
                    預覽試算並啟用
                  </button>
                  <button
                    v-if="r.latest_activation?.state === 'ARMED' || r.latest_activation?.state === 'OBSERVE_ARMED'"
                    class="btn btn-sm btn-danger"
                    @click="disableRule(r.rule_id)"
                  >
                    停用
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 建立／更新草稿 -->
    <div v-if="user.role === 'OPERATOR'" class="card">
      <div class="card-title">新增／更新規則草稿（只存為新版本草稿，必須經預覽才可啟用）</div>
      <form @submit.prevent="saveDraft" class="form-grid">
        <div>
          <label style="font-size:12px;color:var(--muted)">規則 ID</label>
          <input v-model="form.id" class="input mono" style="width:100%" required />
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">契約代碼 (contract_key)</label>
          <input v-model="form.contract_key" class="input mono" style="width:100%" required />
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">持倉方向</label>
          <select v-model="form.side" class="input" style="width:100%">
            <option value="LONG">LONG</option>
            <option value="SHORT">SHORT</option>
          </select>
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">分類</label>
          <select v-model="form.classification" class="input" style="width:100%">
            <option value="INDEPENDENT">INDEPENDENT (可自動平倉)</option>
            <option value="GROUPED">GROUPED (僅告警)</option>
          </select>
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">盤別</label>
          <select v-model="form.session" class="input" style="width:100%">
            <option value="DAY">DAY</option>
            <option value="NIGHT">NIGHT</option>
          </select>
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">指標 (Metric)</label>
          <select v-model="form.metric" class="input" style="width:100%">
            <option value="POINTS">POINTS (點數)</option>
            <option value="PRICE">PRICE (目標價)</option>
            <option value="PERCENT">PERCENT (%)</option>
            <option value="TWD">TWD (整列毛損益)</option>
          </select>
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">停損門檻 (SL，可留空)</label>
          <input v-model="form.stop_loss" class="input mono" style="width:100%" placeholder="例如 40" />
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">停利門檻 (TP，可留空)</label>
          <input v-model="form.take_profit" class="input mono" style="width:100%" placeholder="例如 80" />
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">期貨移動保本啟動 (獲利點數，選填)</label>
          <input v-model="form.breakeven_activate_pts" class="input mono" style="width:100%" placeholder="如 30" />
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">期貨保本緩衝點數 (選填)</label>
          <input v-model="form.breakeven_offset_pts" class="input mono" style="width:100%" placeholder="如 2" />
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">期貨移動停損/停利啟動點數 (0=立即)</label>
          <input v-model="form.trailing_activate_pts" class="input mono" style="width:100%" placeholder="0 或如 50" />
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">期貨高水位回吐點數 (Drawback，選填)</label>
          <input v-model="form.trailing_drawback_pts" class="input mono" style="width:100%" placeholder="如 20" />
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">口數模式</label>
          <select v-model="form.quantity_mode" class="input" style="width:100%">
            <option value="ALL">ALL (全部可平量)</option>
            <option value="FIXED">FIXED (固定口數)</option>
          </select>
        </div>
        <div v-if="form.quantity_mode === 'FIXED'">
          <label style="font-size:12px;color:var(--muted)">固定口數</label>
          <input v-model.number="form.quantity" type="number" min="1" class="input mono" style="width:100%" />
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">連續確認筆數 (1-20)</label>
          <input v-model.number="form.confirm_events" type="number" min="1" max="20" class="input mono" style="width:100%" />
        </div>
        <div>
          <label style="font-size:12px;color:var(--muted)">確認時間窗 (ms)</label>
          <input v-model.number="form.confirm_window_ms" type="number" min="100" class="input mono" style="width:100%" />
        </div>
        <div style="grid-column:1 / -1">
          <button type="submit" class="btn btn-primary" :disabled="wsOffline">儲存規則新版本草稿</button>
        </div>
      </form>
    </div>

    <!-- v2.0 垂直價差移動停利／保本／硬停損規則區 -->
    <div class="card" style="border-color:#3b82f6">
      <div class="card-title" style="color:#93c5fd">v2.0 垂直價差移動停利／保本／硬停損規則（Phase 1 OBSERVE 模擬監控 + Telegram 推播）</div>
      <div v-for="sp in spreads.items.filter((x) => x.status === 'ACTIVE')" :key="sp.spread_id" style="margin-bottom:10px;padding:10px;background:var(--surface-2);border-radius:8px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
          <strong>{{ sp.label }} ({{ sp.short_contract_key }} / {{ sp.long_contract_key }} × {{ sp.allocated_qty }})</strong>
          <span v-if="sp.latest_activation" class="badge badge-ok">{{ sp.latest_activation.state }}: {{ sp.latest_activation.rule_id }}</span>
        </div>
        <div v-if="sp.rules.length === 0" style="font-size:12px;color:var(--muted)">尚未替此組建立規則草稿</div>
        <div v-for="sr in sp.rules" :key="sr.rule_id" style="display:flex;justify-content:space-between;align-items:center;padding:4px 0;font-size:12px;border-top:1px solid var(--border)">
          <span class="mono">
            <strong>{{ sr.rule_id }}</strong> v{{ sr.version }} ｜SL={{ sr.spec.hard_sl_pct_of_credit ?? '—' }}% ｜TP={{ sr.spec.hard_tp_pct_of_credit ?? '—' }}% ｜保本={{ sr.spec.breakeven_activate_pct ?? '—' }}% ｜移動={{ sr.spec.trailing_activate_pct ?? '—' }}%/回吐{{ sr.spec.trailing_drawback_pts ?? '—' }}點
          </span>
          <div v-if="user.role === 'OPERATOR'" style="display:flex;gap:6px">
            <button class="btn btn-sm btn-primary" :disabled="wsOffline" @click="openSpreadPreview(sp.spread_id, sr.rule_id, sr.version)">預覽並啟用</button>
            <button class="btn btn-sm btn-danger" @click="disableSpreadRule(sp.spread_id, sr.rule_id)">停用</button>
          </div>
        </div>
      </div>

      <form v-if="user.role === 'OPERATOR'" @submit.prevent="saveSpreadRuleDraft" class="form-grid" style="margin-top:10px">
        <input v-model="spForm.id" class="input mono" placeholder="規則 ID" required />
        <select v-model="spForm.spread_id" class="input">
          <option value="">選擇有效垂直價差組</option>
          <option v-for="sp in spreads.items.filter((x) => x.status === 'ACTIVE')" :key="sp.spread_id" :value="sp.spread_id">
            {{ sp.label }} ({{ sp.spread_id }})
          </option>
        </select>
        <select v-model="spForm.session" class="input">
          <option value="DAY">DAY 日盤</option>
          <option value="NIGHT">NIGHT 夜盤</option>
        </select>
        <input v-model="spForm.hard_sl_pct_of_credit" class="input mono" placeholder="硬停損 % (如 100)" />
        <input v-model="spForm.hard_tp_pct_of_credit" class="input mono" placeholder="直接停利 % (如 85)" />
        <input v-model="spForm.breakeven_activate_pct" class="input mono" placeholder="保本啟動 % (如 35)" />
        <input v-model="spForm.breakeven_offset_pts" class="input mono" placeholder="保本緩衝點 (如 2)" />
        <input v-model="spForm.trailing_activate_pct" class="input mono" placeholder="移動停利啟動 % (如 50)" />
        <input v-model="spForm.trailing_drawback_pts" class="input mono" placeholder="高水位回吐點數 (如 10)" />
        <button type="submit" class="btn btn-primary" :disabled="wsOffline">儲存垂直價差規則草稿</button>
      </form>
    </div>

    <!-- v2.0 垂直價差預覽確認視窗 -->
    <div v-if="spreadPreview" class="modal-backdrop" @click.self="spreadPreview = null">
      <div class="modal-box">
        <h3 style="margin-top:0">垂直價差規則預覽：{{ spreadPreview.rule_id }} v{{ spreadPreview.rule_version }}</h3>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:13px" class="mono">
          <div>策略: {{ spreadPreview.strategy_type }}</div>
          <div>口數: {{ spreadPreview.order_qty }} 口</div>
          <div>開倉淨收: {{ spreadPreview.entry_net_credit }} 點</div>
          <div>目前平倉淨價: {{ spreadPreview.eval_net_cost ?? '—' }}</div>
          <div>最大獲利: +{{ spreadPreview.max_profit_twd }} TWD</div>
          <div>最大風險: -{{ spreadPreview.max_risk_twd }} TWD</div>
          <div>硬停損淨價線: {{ spreadPreview.hard_sl_net_cost ?? '—' }}</div>
          <div>封頂停利淨價線: {{ spreadPreview.hard_tp_net_cost ?? '—' }}</div>
          <div>預估複式限價: {{ spreadPreview.estimated_combo_limit_price ?? '—' }}</div>
          <div>總滑價硬頂: {{ spreadPreview.max_total_limit_price ?? '—' }} (重試 {{ spreadPreview.max_retry_attempts }} 次)</div>
        </div>
        <div v-if="spreadPreview.warnings.length > 0" class="banner banner-warn" style="margin-top:10px">
          <div v-for="(w, i) in spreadPreview.warnings" :key="i">⚠ {{ w }}</div>
        </div>
        <div v-if="spreadPreview.blocking_reasons.length > 0" class="banner banner-danger" style="margin-top:10px">
          <div v-for="(b, i) in spreadPreview.blocking_reasons" :key="i">✕ {{ b }}</div>
        </div>
        <div class="disclaimer-box">{{ spreadPreview.mode_note }}</div>
        <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:14px">
          <button class="btn" @click="spreadPreview = null">關閉</button>
          <button class="btn btn-ok" :disabled="!spreadPreview.can_arm || !spreadPreview.preview_token || wsOffline" @click="confirmArmSpread">
            確認啟用 (30 秒一次性憑證)
          </button>
        </div>
      </div>
    </div>

    <!-- 預覽試算與一次性 30 秒 Token 確認視窗 -->
    <div v-if="previewData" class="modal-backdrop" @click.self="previewData = null">
      <div class="modal-box">
        <h3 style="margin-top:0">規則預覽試算：{{ previewData.rule_id }} v{{ previewData.rule_version }}</h3>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:13px">
          <div>契約：<strong class="mono">{{ previewData.contract_key }} ({{ previewData.side }})</strong></div>
          <div>部位版本：<span class="mono">epoch {{ previewData.epoch }} · rev {{ previewData.revision }}</span></div>
          <div>平均成本：<strong class="mono">{{ previewData.avg_cost }}</strong></div>
          <div>目前對手評估價：<strong class="mono">{{ previewData.eval_price ?? '缺報價' }}</strong></div>
          <div>反推停損觸發價：<strong class="mono">{{ previewData.stop_loss_trigger_price ?? '—' }}</strong></div>
          <div>反推停利觸發價：<strong class="mono">{{ previewData.take_profit_trigger_price ?? '—' }}</strong></div>
          <div v-if="previewData.breakeven_activate_price">移動保本啟動價：<strong class="mono">{{ previewData.breakeven_activate_price }}</strong></div>
          <div v-if="previewData.trailing_activate_price">移動停損/停利啟動價：<strong class="mono">{{ previewData.trailing_activate_price }}</strong></div>
          <div v-if="previewData.initial_trailing_stop_price">初始動態觸發價：<strong class="mono">{{ previewData.initial_trailing_stop_price }}</strong></div>
          <div>當下整列毛損益：<strong class="mono">{{ previewData.current_gross_twd ?? '—' }} TWD</strong></div>
          <div>預計送單口數 / 可平量：<strong class="mono">{{ previewData.order_qty }} / {{ previewData.closeable_qty }}</strong></div>
          <div>預估保護限價 (IOC)：<strong class="mono">{{ previewData.estimated_limit_price ?? '—' }}</strong></div>
          <div>憑證有效至：<span class="mono">{{ previewData.token_expires_at ?? '未核發' }}</span></div>
        </div>

        <div v-if="previewData.already_triggered" class="banner banner-danger" style="margin-top:12px">
          警告：目前市場行情已達或越過此規則觸發門檻！系統拒絕直接啟用，請先調整門檻或改以人工評估。
        </div>

        <div v-if="previewData.blocking_reasons.length > 0" class="banner banner-warn" style="margin-top:12px">
          <div>阻擋啟用原因：</div>
          <ul style="margin:6px 0 0 18px;padding:0">
            <li v-for="(br, idx) in previewData.blocking_reasons" :key="idx">{{ br }}</li>
          </ul>
        </div>

        <div class="disclaimer-box">
          <strong>重要風險聲明：</strong>{{ previewData.disclaimer }}
        </div>

        <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:14px">
          <button class="btn" @click="previewData = null">關閉</button>
          <button
            class="btn btn-ok"
            :disabled="!previewData.can_arm || !previewData.preview_token || wsOffline"
            @click="confirmArm"
          >
            確認啟用規則 (使用 30 秒一次性憑證)
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
