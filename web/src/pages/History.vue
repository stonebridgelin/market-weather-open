<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch, nextTick } from 'vue'
import TrendChart from '../components/TrendChart.vue'
import { buildOption } from '../chart.js'
import RangeNav from '../components/RangeNav.vue'
import { SwitchRoot, SwitchThumb, ToggleGroupItem, ToggleGroupRoot } from 'reka-ui'
import CalendarButton from '../components/CalendarButton.vue'
import Icon from '../components/Icon.vue'
import Lamp from '../components/Lamp.vue'
import { maskDay, parseDay } from '../dateInput.js'
import { indexRange, presetRange, PRESETS, selectRange } from '../range.js'
import { combineSources, FORWARD_START, sourceState } from '../continuous.js'
import { laneText } from '../rows.js'
import { fitBoundaries } from '../boundaryLabels.js'
import { loadReplay } from '../replay.js'
import { useDisplay } from '../i18n.js'
import { dayLimit, narrow } from '../viewport.js'

const props = defineProps({ d: Object })
const { t, locale, number, decimal, flag, raw, enumText } = useDisplay()
const display = computed(() => props.d.wp?.display)
const split = computed(() => display.value?.forward_start || display.value?.launch_date || FORWARD_START)
const showTrendR = computed(() => props.d?.build?.trend_display === true)
const trendRByDate = computed(() => {
  if (!showTrendR.value || !props.d?.trendR || props.d.trendR.degraded) return {}
  return Object.fromEntries(
    (props.d.trendR.rows || [])
      .filter((r) => r && typeof r === 'object' && typeof r.date === 'string')
      .map((r) => [r.date, r])
  )
})
const trendRCellKey = (date) => {
  const rv = trendRByDate.value[date]?.r
  return rv === 1 ? 'trendR.on' : rv === 0 ? 'trendR.off' : 'trendR.missing'
}
const archive = ref(null)
const archiveFailed = ref(false)
let controller = null
async function readArchive() {
  controller?.abort()
  const request = new AbortController()
  controller = request
  archiveFailed.value = false
  try {
    const url = new URL('../archive/historical_replay_v2.json', import.meta.url)
    const replay = await loadReplay(url, { signal: request.signal })
    if (request === controller) archive.value = replay
  } catch {
    if (request === controller && !request.signal.aborted) archiveFailed.value = true
  }
}
onMounted(() => { if (!display.value) readArchive() })
onBeforeUnmount(() => controller?.abort())
const effective = computed(() => display.value?.effective_date)
const onlyLit = ref(false)
const fromDraft = ref('')
const toDraft = ref('')
const applied = ref({ from: '', to: '', lit: false })
const draft = computed(() => {
  const start = parseDay(fromDraft.value)
  const end = parseDay(toDraft.value)
  const reversed = start.value && end.value && start.value > end.value
  return {
    from: start.value, to: end.value, lit: onlyLit.value,
    startError: Boolean(start.error || reversed),
    endError: Boolean(end.error || reversed),
    error: start.error || end.error || (reversed ? 'order' : ''),
  }
})
const inside = day => (!applied.value.from || day >= applied.value.from) &&
  (!applied.value.to || day <= applied.value.to)
// 用户是否动过区间：单独记录，不从日期框的值推断。
let touched = false
function clearFilters() {
  touched = true
  fromDraft.value = toDraft.value = ''
  onlyLit.value = false
  page.value = 1
}
const page = ref(1)
const limit = 30
const dataRows = computed(() => {
  const chartData = display.value
  if (!chartData) {
    const replay = sourceState({ status: 'fulfilled', value: archive.value }, 'replay')
    const forward = sourceState({ status: 'fulfilled', value: props.d }, 'forward')
    return combineSources(replay, forward).rows.map(row => ({
      ...row, w_prime: row.W, source: row.source === 'replay' ? 'backtest' : 'record',
    }))
  }
  const main = new Map(chartData.rows.map(row => [row.date, row]))
  const bt = chartData.backtest_rows.map(row => ({ ...row, source: 'backtest' }))
  const forward = props.d.rows.filter(row => row.date >= split.value).map(r => ({
    ...main.get(r.date), date: r.date, spx_close: r.spx_close, source: 'record',
    gap: !main.has(r.date), status: main.get(r.date)?.status || (r.date === props.d.latest.date ? 'not_computed' : 'missing'),
  }))
  return [...bt, ...forward]
})
const red = (row) => effective.value ? row.red_display : row.w_prime
const filtered = computed(() => dataRows.value.filter(row => inside(row.date)))
const table = computed(() => filtered.value.filter(row => !applied.value.lit || red(row) === 1 || row.w_prime === 1 || row.g2 === 1).reverse())
const pages = computed(() => Math.max(1, Math.ceil(table.value.length / limit)))
const visibleRows = computed(() => table.value.slice((page.value - 1) * limit, page.value * limit))
watch(draft, ({ error, from, to, lit }) => {
  if (error) return
  applied.value = { from, to, lit }
  page.value = 1
})
// 日期框：值改由 setter 写入，补 "-" 只在光标位于末尾时进行。
const startInput = ref(null)
const endInput = ref(null)
const masked = (draftRef, element) => computed({
  get: () => draftRef.value,
  set: (text) => {
    const input = element.value
    touched = true
    draftRef.value = maskDay(text, input?.selectionStart == null || input.selectionStart === text.length)
  },
})
const fromText = masked(fromDraft, startInput)
const toText = masked(toDraft, endInput)
// 离开输入框时有效日期统一显示为 YYYY-MM-DD；无效内容原样保留。
const normalized = text => parseDay(text).value || text

// 区间只有一个状态：两个日期框。按钮、拖选、滑块都写回日期框。交易日只数实际数据行。
const days = computed(() => dataRows.value.map(row => row.date))
const span = computed(() => indexRange(days.value, applied.value.from, applied.value.to))
const count = computed(() => Math.max(0, span.value[1] - span.value[0] + 1))
// 滑块拖动前的两个日期框原文（可能是无效内容），中断时原样放回。
let before = null
const holdDraft = () => { before = { draft: [fromDraft.value, toDraft.value], applied: applied.value, page: page.value, touched, length: days.value.length } }
async function restoreDraft() {
  if (!before) return
  const old = before
  // 拖动中数据条数改变（回算归档到达）且此前没动过区间：原来那段是旧数据上的首次区间，按完整数据重取。
  if (!old.touched && old.length !== days.value.length) return openDefault()
  touched = old.touched
  ;[fromDraft.value, toDraft.value] = old.draft
  await nextTick()
  applied.value = old.applied
  page.value = old.page
}
function pickDays(from, to) { touched = true; fromDraft.value = from; toDraft.value = to }
function setRange(lo, hi) {
  touched = true
  const all = days.value
  const full = lo <= 0 && hi >= all.length - 1
  fromDraft.value = full ? '' : all[lo]
  toDraft.value = full ? '' : all[hi]
  page.value = 1
}
const usePreset = size => setRange(...presetRange(days.value.length, size))
// 首次打开取最近 6 个月（手机 3 个月），灯按日可辨。旧格式的回算归档晚到时，用户没动过区间才重取。
function openDefault() {
  usePreset(narrow.value ? 63 : 126)
  touched = false
}
watch(() => days.value.length, count => { if (count && !touched) openDefault() }, { immediate: true })
const showAll = () => setRange(0, days.value.length - 1)
const full = computed(() => span.value[0] === 0 && span.value[1] === days.value.length - 1)
function pressed(size) {
  if (full.value) return size === Infinity
  const [lo, hi] = presetRange(days.value.length, size)
  return span.value[0] === lo && span.value[1] === hi
}

const lanes = computed(() => display.value
  ? [['raw', t('term.raw')], ['display', t('term.display')], ['g2', t('term.g2')]]
  : [['raw', t('today.old')]])
const lanetext = (row, key) => laneText(row, key, { t, flag, raw, red })

const chartData = computed(() => {
  const byDate = new Map(filtered.value.map(row => [row.date, row]))
  for (const boundary of [split.value, effective.value]) {
    if (boundary && inside(boundary) && !byDate.has(boundary)) byDate.set(boundary, null)
  }
  const chartDays = [...byDate.keys()].sort()
  return { byDate, chartDays, rows: chartDays.map(day => byDate.get(day)) }
})
function select(first, last) {
  const range = selectRange(days.value, chartData.value.chartDays[first], chartData.value.chartDays[last])
  if (range) setRange(...range)
}
const dense = computed(() => chartData.value.chartDays.length > dayLimit.value)
const chart = computed(() => buildOption({ rows: chartData.value.rows, days: chartData.value.chartDays, lanes: lanes.value, red, t, decimal, laneText: lanetext, narrow: narrow.value, dense: dense.value,
  boundaries: [[split.value, t('history.recordStart')], [effective.value, t('history.effective')]].filter(([day]) => chartData.value.byDate.has(day)) }))
const preset = computed(() => PRESETS.find(([, size]) => pressed(size))?.[0])
// 再点已选中的按钮时分段控件给出空值；“全部”须照常清空两个日期框。
function choose(key) {
  const next = key || (preset.value === 'all' ? 'all' : null)
  if (next) usePreset(PRESETS.find(p => p[0] === next)[1])
}
</script>

<template>
  <header class="page-heading"><h1>{{ t('nav.history') }}</h1><p>{{ t('tradingDay') }}</p></header>
  <section class="card filter-card">
    <ToggleGroupRoot class="segments" type="single" :model-value="preset" :aria-label="t('history.price')" @update:model-value="choose">
      <ToggleGroupItem v-for="[key] in PRESETS" :key="key" :value="key" :data-range="key">{{ t(`history.range.${key}`) }}</ToggleGroupItem>
    </ToggleGroupRoot>
    <div class="field range" :class="{ bad: draft.error }">
      <input ref="startInput" v-model="fromText" type="text" inputmode="numeric" autocomplete="off" placeholder="YYYY-MM-DD" :aria-label="t('history.start')" :aria-invalid="draft.startError" :aria-describedby="draft.startError ? 'date-error' : undefined" @blur="fromDraft = normalized(fromDraft)" />
      <span class="dash" aria-hidden="true">–</span>
      <input ref="endInput" v-model="toText" type="text" inputmode="numeric" autocomplete="off" placeholder="YYYY-MM-DD" :aria-label="t('history.end')" :aria-invalid="draft.endError" :aria-describedby="draft.endError ? 'date-error' : undefined" @blur="toDraft = normalized(toDraft)" />
      <CalendarButton v-if="days.length" :from="applied.from" :to="applied.to" :min="days[0]" :max="days.at(-1)" :locale="locale" :label="`${t('history.start')} – ${t('history.end')}`" :previous="t('history.prevMonth')" :next="t('history.nextMonth')" @change="pickDays" />
    </div>
    <button type="button" class="btn ghost" :disabled="full && !draft.error && !onlyLit && !fromDraft && !toDraft" @click="clearFilters">{{ t('history.clear') }}</button>
    <p v-if="draft.error" id="date-error" class="field-error" role="alert"><Icon name="alert" /><span>{{ t('history.' + draft.error) }} {{ t('history.unapplied') }}</span></p>
  </section>
  <section class="card">
    <div class="section-heading"><h2>{{ t('history.price') }}</h2>
      <p class="range-read" aria-live="polite"><strong>{{ number(count) }}</strong> {{ t('history.days') }}<span v-if="count">{{ days[span[0]] }} – {{ days[span[1]] }}</span></p></div>
    <TrendChart v-if="filtered.length" :option="chart.option" :label="t('history.price')" :height="chart.height" :fit="fitBoundaries" selectable @range="select" @reset="showAll" />
    <p v-else class="blank">{{ t('empty') }}</p>
    <RangeNav v-if="days.length" :days="days" :values="dataRows.map(r => r.spx_close)" :red="dataRows.map(r => red(r) === 1)" :lo="span[0]" :hi="span[1]"
      :start-label="t('history.start')" :end-label="t('history.end')" :label="t('history.price')" @change="setRange" @begin="holdDraft" @abort="restoreDraft" />
    <p class="hint">{{ t('history.drag') }}</p>
    <p v-if="dense" class="hint" data-role="dense-note">{{ t('history.dense') }}</p>
    <div class="legend"><span><i class="sw strong"></i><i class="sw weak"></i>{{ t('history.redShade') }}</span><span><i class="sw miss"></i>{{ t('history.missingShade') }}</span></div>
  </section>
  <section class="card">
    <div class="section-heading"><h2>{{ t('history.details') }}</h2><label class="toggle"><SwitchRoot v-model="onlyLit" class="switch" :disabled="!!draft.error"><SwitchThumb class="thumb" /></SwitchRoot>{{ t('history.onlyLit') }}</label></div>
    <div v-if="visibleRows.length" class="table-scroll">
      <table class="history-table">
        <thead><tr><th class="identifier">{{ t('date') }}</th><th v-if="display">{{ t('term.display') }}</th><th>{{ t(display ? 'term.raw' : 'today.old') }}</th><th v-if="display">{{ t('term.g2') }}</th><th v-if="showTrendR" data-role="trend-r-col">{{ t('trendR.colHeader') }}</th><th class="n">{{ t('spx') }}</th><th>{{ t('history.source') }}</th></tr></thead>
        <tbody><tr v-for="r in visibleRows" :key="r.date" :class="{ 'red-row': red(r) === 1 }"><th scope="row">{{ r.date }}</th><td v-if="display"><Lamp :value="red(r)" :held="r.w_prime === 0" /></td><td><Lamp :value="r.w_prime" :text="raw(r)" /><small v-if="r.reason && r.reason !== 'not_computed'">{{ enumText('status', r.reason) }}</small><small v-else-if="r.gap && r.status !== 'not_computed'">{{ t('history.gap') }}</small></td><td v-if="display"><Lamp :value="r.g2" yellow /></td><td v-if="showTrendR" class="trend-r-cell" data-role="trend-r-cell">{{ t(trendRCellKey(r.date)) }}<small v-if="trendRByDate[r.date]?.source === 'backfill'" class="trend-r-source">{{ t('trendR.source.backfill') }}</small></td><td class="n">{{ decimal(r.spx_close) }}</td><td>{{ t(`term.${r.source}`) }}</td></tr></tbody>
      </table>
    </div>
    <p v-else>{{ t('empty') }}</p>
    <div v-if="pages > 1" class="pagination"><span>{{ t('history.page', { page: number(page), total: number(pages) }) }}</span><button class="btn" :disabled="page === 1" @click="page--">{{ t('history.previous') }}</button><button class="btn" :disabled="page === pages" @click="page++">{{ t('history.next') }}</button></div>
  </section>
  <section v-if="effective" class="card notes"><p>{{ t('history.provenance', { effective, start: split }) }}</p><p>{{ t('history.recordNote') }}</p></section>
</template>
