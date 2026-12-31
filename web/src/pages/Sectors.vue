<script setup>
import { computed, ref } from 'vue'
import TrendChart from '../components/TrendChart.vue'
import Breadth from '../components/Breadth.vue'
import Pick from '../components/Pick.vue'
import MarketTable from '../components/MarketTable.vue'
import { useMarket, forecastKey } from '../market.js'
import { dateOk, priceChange, unitRowsOk } from '../components/sectorsHistory.js'
import { SECTOR_UNITS, SECTORS9 } from '../sectors.js'
import { historyMatches } from '../optional.js'

const props = defineProps({ s: Object, err: String, history: Object })
const { t, enumText, decimal, percent, value, score, field, shared } = useMarket()
const s = computed(() => props.s)
const units = computed(() => s.value?.units || [])
const valid = computed(() => Array.isArray(units.value) && units.value.length === SECTOR_UNITS.length &&
  SECTOR_UNITS.every(code => units.value.filter(unit => unit?.unit === code).length === 1))
const mixed = computed(() => new Set(units.value.filter(row => SECTORS9.includes(row.unit)).map(row => row.date)).size > 1)
const f = computed(() => s.value?.forecast || {})
const m = computed(() => s.value?.market || {})
const columns = [
  field('unit', 'ticker', value),
  { ...field('unit', 'name', code => enumText('sector', code, 'market.snapshot')), id: 'unitName', sub: true },
  field('temp_score', 'temperature', score, true), field('close', 'price', decimal), ...shared,
]
const unit = ref('SPY')
const trend = computed(() => {
  const h = props.history
  if (!h?.available || !dateOk(h.as_of) || !s.value || !historyMatches(s.value, h) ||
      !SECTOR_UNITS.every(code => unitRowsOk(h.units?.[code], h.as_of))) return []
  return Array.isArray(h.units?.[unit.value]) ? h.units[unit.value] : []
})
const change = computed(() => priceChange(trend.value).map(value => value === null ? null : value / 100))
const dates = computed(() => trend.value.map(row => row.date))
function panel(name, data, color, yAxis, format) {
  return {
    tooltip: { trigger: 'axis', renderMode: 'richText', confine: true, valueFormatter: format },
    grid: { left: 52, right: 12, bottom: 28, top: 12 },
    xAxis: { type: 'category', data: dates.value, axisLabel: { hideOverlap: true } },
    yAxis: { type: 'value', ...yAxis },
    series: [{ type: 'line', name: t(`market.${name}`), connectNulls: false, showSymbol: false, data,
      itemStyle: { color }, lineStyle: { color, width: 2 } }],
  }
}
// 价格与温度上下两图，不共用双刻度。
const priceOption = computed(() => panel('trendPrice', change.value, '@line', { scale: true, axisLabel: { formatter: value => percent(value) } }, percent))
const tempOption = computed(() => panel('temperature', trend.value.map(row => row.temp), '@temp', { min: -4, max: 4, interval: 2 }, decimal))
</script>

<template>
  <header class="page-heading"><h1>{{ t('nav.sectors') }}</h1><p v-if="s?.as_of"><time>{{ s.as_of }}</time></p><p>{{ t('tradingDay') }}</p></header>
  <p v-if="!s || !s.available || !valid" class="panel notice">{{ t(!s && !err ? 'loading' : 'market.unavailable') }}<template v-if="s"> · {{ enumText('reason', s.available && !valid ? 'units_invalid' : s.reason) }}</template></p>
  <template v-else>
    <div class="duo"><div><section class="panel">
      <h2>{{ t('forecast.title') }}</h2>
      <template v-if="f.status === 'candidate'">
        <dl class="measure-grid leading">
          <div><dt>{{ t('forecast.level') }}</dt><dd>{{ t(forecastKey(f.level)) }}</dd></div>
          <div><dt>{{ t('forecast.vol') }}</dt><dd>{{ percent(f.vol20_forecast) }}</dd></div>
          <div><dt>{{ t('forecast.ratio') }}</dt><dd>{{ decimal(f.ratio_vs_normal) }}</dd></div>
          <div><dt>{{ t('forecast.model') }}</dt><dd>{{ f.model === 'B1+VIX' ? f.model : t('missing') }}</dd></div>
        </dl>
      </template>
      <p v-else class="notice">{{ t('market.unavailable') }} · {{ enumText('reason', f.reason) }}</p>
      <dl class="measure-grid"><div><dt>{{ t('forecast.now') }}</dt><dd>{{ percent(f.vol_now_22d) }}</dd></div><div><dt>{{ t('forecast.normal') }}</dt><dd>{{ percent(f.vol_normal_1y) }}</dd></div><div><dt>{{ t('date') }}</dt><dd>{{ f.date || t('missing') }}</dd></div></dl>
      <p v-if="f.status === 'candidate'" class="footnote">{{ t('forecast.note') }}</p>
    </section>
    <section class="panel">
      <Breadth :items="[[t('market.ma50'), m.sectors_above_ma50], [t('market.ma200'), m.sectors_above_ma200]]" :total="m.sectors_total" />
    </section></div>
    <section class="panel">
      <h2>{{ t('market.external') }}</h2>
      <dl class="ledger">
        <div v-for="([key, label, day]) in [['vix','vix','vix_date'],['vix3m','vix3m','vix_date'],['vix_term','vixTerm','vix_date']]" :key="key">
          <dt>{{ t(`market.${label}`) }}</dt><dd>{{ decimal(m[key]) }} <small>{{ m[day] || t('missing') }}</small></dd>
        </div>
      </dl>
      <p class="footnote">{{ t('market.externalNote') }}</p>
    </section></div>
    <section class="panel">
      <div class="section-heading"><h2>{{ t('market.trend') }}</h2><Pick :label="t('market.ticker')" :value="unit" :items="SECTOR_UNITS.map(code => [code, `${code} · ${enumText('sector', code, 'market.snapshot')}`])" @pick="unit = $event" /></div>
      <div v-if="trend.length">
        <p class="chart-title">{{ t('market.trendPrice') }}</p><TrendChart :option="priceOption" :label="t('market.trend')" :height="240" />
        <p class="chart-title">{{ t('market.temperature') }}</p><TrendChart :option="tempOption" :label="t('market.temperature')" :height="170" />
      </div>
      <p v-else>{{ t('market.unavailable') }}</p>
    </section>
    <section class="panel">
      <h2>{{ t('market.snapshot') }}</h2>
      <p v-if="mixed" class="notice">{{ t('market.mixed') }}</p><p class="muted small">{{ t('market.tempNote') }} {{ t('market.legend') }}</p>
      <MarketTable :rows="units" id-field="unit" :columns="columns" />
    </section>
  </template>
</template>
