<script setup>
import { computed, nextTick, ref, shallowRef, useId, watch } from 'vue'
import { useDisplay } from '../i18n.js'
import { dateOk, tempColor } from './sectorsHistory.js'
import TempGauge from './TempGauge.vue'
const props = defineProps({ rows: Array, idField: String, columns: Array })
// 不同展示列可以读取同一数据字段，固定列与 Vue 列表按展示列标识区分。
const columnId = column => column.id ?? column.key
// sub 列（名称）并到代码下方，不单独占一列。
const shown = computed(() => props.columns.filter(column => !column.sub))
const under = computed(() => props.columns.filter(column => column.sub))
const TEXT_KEYS = ['gics_sector', 'date']
const numeric = column => column.id === undefined && column.key !== props.idField && !TEXT_KEYS.includes(column.key)
const { t, number } = useDisplay()
const sort = shallowRef({})
const selected = ref([])
const open = ref(null)
const panelId = useId()
const closeButton = ref(null)
let trigger
async function toggle(id, event) {
  if (open.value === id) return closeDetails()
  trigger = event.currentTarget
  open.value = id
  await nextTick()
  closeButton.value?.focus()
}
function closeDetails() {
  open.value = null
  trigger?.focus()
}
const page = ref(1)
const scored = (column, row) => column.temp && Number.isInteger(row[column.key]) && row[column.key] >= -4 && row[column.key] <= 4
const limit = 30
const byId = computed(() => new Map(props.rows.map(row => [row[props.idField], row])))
const mixed = computed(() => {
  const dates = selected.value.map(id => byId.value.get(id)?.date)
  return dates.length > 1 && (dates.some(day => !dateOk(day)) || new Set(dates).size > 1)
})
const ordered = computed(() => [...props.rows].sort((a, b) => {
  const column = sort.value.column
  if (!column) return a[props.idField].localeCompare(b[props.idField], 'en')
  const x = a[column.key], y = b[column.key]
  if (x == null || y == null) return x == null && y == null ? 0 : x == null ? 1 : -1
  return sort.value.direction * (x < y ? -1 : x > y ? 1 : 0)
}))
const pages = computed(() => Math.max(1, Math.ceil(ordered.value.length / limit)))
const paging = computed(() => ordered.value.slice((page.value - 1) * limit, page.value * limit))
watch(byId, (next, previous) => {
  selected.value = selected.value.filter(id => next.has(id) && next.get(id) === previous.get(id))
  if (open.value && next.get(open.value) !== previous.get(open.value)) open.value = null
  page.value = 1
})
function choose(column) {
  sort.value = { column, direction: sort.value.column === column ? -sort.value.direction : 1 }
  page.value = 1
}
</script>

<template>
  <p v-if="!rows.length">{{ t('empty') }}</p>
  <div v-else class="table-scroll">
    <table class="market-table">
      <thead><tr>
        <th v-for="col in shown" :key="columnId(col)" :class="{ identifier: columnId(col) === idField, n: numeric(col) }" :aria-sort="sort.column === col ? (sort.direction === 1 ? 'ascending' : 'descending') : undefined">
          <button class="sort" @click="choose(col)">{{ t(col.label) }} <span aria-hidden="true">{{ sort.column === col ? (sort.direction === 1 ? '↑' : '↓') : '↕' }}</span></button>
        </th>
        <th class="c">{{ t('market.compare') }}</th>
      </tr></thead>
      <tbody><tr v-for="row in paging" :key="row[idField]">
        <template v-for="col in shown" :key="columnId(col)">
          <th v-if="columnId(col) === idField" scope="row"><button class="text-button" :aria-expanded="open === row[idField]" :aria-controls="panelId" @click="toggle(row[idField], $event)">{{ col.format(row) }}</button><span v-for="extra in under" :key="columnId(extra)" class="row-name">{{ extra.format(row) }}</span></th>
          <td v-else :class="{ n: numeric(col) }"><TempGauge v-if="scored(col, row)" :score="row[col.key]" :color="tempColor(row[col.key]).bg" :text="col.format(row)" /><span v-else>{{ col.format(row) }}</span></td>
        </template>
        <td class="c"><input v-model="selected" :value="row[idField]" type="checkbox" :disabled="selected.length >= 3 && !selected.includes(row[idField])" :aria-label="`${t('market.compare')} · ${row[idField]}`" /></td>
      </tr></tbody>
    </table>
  </div>
  <div v-if="pages > 1" class="pagination"><button class="btn" :disabled="page <= 1" @click="page--">{{ t('history.previous') }}</button><span>{{ t('history.page', { page: number(page), total: number(pages) }) }}</span><button class="btn" :disabled="page >= pages" @click="page++">{{ t('history.next') }}</button></div>
  <div :id="panelId" aria-live="polite">
    <section v-if="open && byId.has(open)" class="inset" @keydown.esc="closeDetails">
      <div class="inset-head"><h3>{{ t('market.details') }} · {{ open }}</h3><button ref="closeButton" class="btn quiet" @click="closeDetails">{{ t('market.close') }}</button></div>
      <dl class="measure-grid"><div v-for="col in columns.slice(1)" :key="columnId(col)"><dt>{{ t(col.label) }}</dt><dd><TempGauge v-if="scored(col, byId.get(open))" :score="byId.get(open)[col.key]" :color="tempColor(byId.get(open)[col.key]).bg" :text="col.format(byId.get(open))" /><span v-else>{{ col.format(byId.get(open)) }}</span></dd></div></dl>
    </section>
  </div>
  <section v-if="selected.length" class="inset">
    <h3>{{ t('market.compare') }}</h3><p v-if="mixed" class="muted">{{ t('market.mixed') }}</p>
    <div class="table-scroll">
      <table>
        <thead><tr><th class="identifier">{{ t('market.metric') }}</th><th v-for="id in selected" :key="id">{{ id }}</th></tr></thead>
        <tbody><tr v-for="col in columns.slice(1)" :key="columnId(col)"><th scope="row">{{ t(col.label) }}</th><td v-for="id in selected" :key="id"><template v-if="byId.has(id)"><TempGauge v-if="scored(col, byId.get(id))" :score="byId.get(id)[col.key]" :color="tempColor(byId.get(id)[col.key]).bg" :text="col.format(byId.get(id))" /><span v-else>{{ col.format(byId.get(id)) }}</span></template></td></tr></tbody>
      </table>
    </div>
  </section>
</template>
