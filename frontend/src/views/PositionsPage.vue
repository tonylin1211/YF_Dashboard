<script setup lang="ts">
import { computed, ref } from 'vue';
import type { PositionsPayload, SessionUser } from '../types';
import { api } from '../api';

const props = defineProps<{
  positions: PositionsPayload;
  user: SessionUser;
  wsOffline: boolean;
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
                <div class="mono" style="font-weight:700">{{ p.contract_key }}</div>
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
                  <span class="badge badge-ok">ARMED: {{ p.armed_activation.rule_id }} v{{ p.armed_activation.version }}</span>
                </template>
                <span v-else style="color:var(--muted)">未啟用</span>
              </td>
              <td v-if="user.role === 'OPERATOR'">
                <div style="display:flex;gap:6px">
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
