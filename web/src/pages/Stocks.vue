<script setup>
import { computed, ref } from 'vue'
import { useMarket } from '../market.js'
import TrendChart from '../components/TrendChart.vue'
import { PRESETS } from '../range.js'
import Breadth from '../components/Breadth.vue'
import Icon from '../components/Icon.vue'
import Pick from '../components/Pick.vue'
import MarketTable from '../components/MarketTable.vue'
import { validStockWindows, SECTOR_ORDER } from '../stocks.js'
const props = defineProps({ s: Object, err: String, inactiveEntry: Boolean })
const { t, enumText, number, percent, value, date, score, beta, field, cell, shared } = useMarket()
const sectorCodes = ['XLK','XLF','XLV','XLY','XLI','XLP','XLE','XLU','XLB','XLC','XLRE']
const group = name => enumText('sector', sectorCodes[SECTOR_ORDER.indexOf(name)])
const stocks = computed(() => props.s?.stocks || [])
const valid = computed(() => validStockWindows(stocks.value))
const chosenGroup = ref('')
const query = ref('')
const active = computed(() => stocks.value.filter(row => row.status === 'ok' &&
  (!chosenGroup.value || row.gics_sector === chosenGroup.value) && row.ticker.includes(query.value.trim().toUpperCase())))
const inactive = computed(() => stocks.value.filter(row => row.status !== 'ok'))
const totals = computed(() => props.s?.summary || {})
const columns = [
  field('ticker', 'ticker', value), { ...field('name', 'name', value), sub: true }, field('gics_sector', 'group', group),
  field('temp_score', 'tempStock', score, true),
  cell('sector_temp', 'tempSector', row => row.sector_temp == null ? t('missing') :
    `${score(row.sector_temp)} · ${date(row.sector_temp_date)}${row.sector_temp_date !== row.date ? ' · ' + t('market.mixed') : ''}`, true),
  field('temp_window_n', 'window', number), ...shared, field('beta_spy', 'betaSpy', beta), field('beta_sector', 'betaSector', beta),
]
const ranges = PRESETS.filter(([key]) => ['m3', 'y1', 'all'].includes(key))
const range = ref('y1')
const lines = [[50, 'accent'], [200, 'temp']]
const chart = computed(() => {
  const count = ranges.find(([key]) => key === range.value)[1]
  const rows = props.s.breadth_history.slice(-count)
  const ratio = (r, n) => r['n_valid_ma' + n] ? r['n_above_ma' + n] / r['n_valid_ma' + n] : null
  return {
    animation: false,
    grid: { left: 46, right: 12, top: 18, bottom: 30 },
    xAxis: { type: 'category', data: rows.map(r => r.date), boundaryGap: false, axisLabel: { hideOverlap: true } },
    yAxis: { type: 'value', min: 0, max: 100, interval: 25, axisLabel: { formatter: '{value}%' } },
    tooltip: {
      trigger: 'axis', renderMode: 'richText', confine: true,
      formatter(params) {
        const row = rows[params[0]?.dataIndex]
        if (!row) return ''
        return [row.date, ...lines.map(([n]) => 'MA' + n + '   ' + percent(ratio(row, n)) +
          '   ' + row['n_above_ma' + n] + '/' + row['n_valid_ma' + n])].join('\n')
      },
    },
    series: lines.map(([n, color]) => ({
      name: t('market.ma' + n), type: 'line', showSymbol: rows.length === 1, color: '@' + color,
      data: rows.map(row => ratio(row, n) == null ? null : ratio(row, n) * 100),
      markLine: n === 50 ? { silent: true, symbol: 'none', label: { show: false },
        lineStyle: { type: 'dashed', color: '@muted' }, data: [{ yAxis: 50 }] } : undefined,
    })),
  }
})
</script>

<template>
  <header class="page-heading"><h1>{{ t('nav.stocks') }}</h1><p v-if="s?.as_of"><time>{{ s.as_of }}</time></p><p>{{ t('tradingDay') }}</p></header>
  <p v-if="!s || !s.available || !valid" class="panel notice">{{ t(!s && !err ? 'loading' : 'market.unavailable') }}<template v-if="s"> · {{ enumText('reason', s.available && !valid ? 'field_invalid' : s.reason) }}</template></p>
  <template v-else>
    <section class="panel">
      <h2>{{ t('market.snapshot') }}</h2>
      <Breadth :items="[[t('market.ma50'), totals.n_above_ma50], [t('market.ma200'), totals.n_above_ma200]]" :total="totals.n_ok" />
      <template v-if="s.breadth_history?.length">
        <div class="section-heading">
          <h3>{{ t('market.breadthChart') }}</h3>
          <div class="segments">
            <button v-for="[key] in ranges" :key="key" :aria-pressed="range === key"
              :data-state="range === key ? 'on' : 'off'" @click="range = key">{{ t('history.range.' + key) }}</button>
          </div>
        </div>
        <div class="filters small">
          <span v-for="[n, color] in lines" :key="n" :style="{ color: 'var(--' + color + ')' }">━ {{ t('market.ma' + n) }}</span>
        </div>
        <TrendChart :option="chart" :height="250" :label="t('market.breadthChart')" />
        <p class="footnote">{{ t('market.breadthNote') }}</p>
      </template>
      <p v-if="totals.dates_mixed" class="notice">{{ t('market.mixed') }}</p>
      <details><summary>{{ t('market.group') }}</summary>
        <div class="table-scroll"><table>
          <thead><tr><th class="identifier">{{ t('market.group') }}</th><th v-for="key in ['total', 'active', 'ma50', 'ma200']" :key="key" class="n">{{ t(`market.${key}`) }}</th></tr></thead>
          <tbody><tr v-for="row in totals.by_sector" :key="row.gics_sector"><th scope="row">{{ group(row.gics_sector) }}</th><td class="n">{{ number(row.n_total) }}</td><td class="n">{{ number(row.n_ok) }}</td><td class="n">{{ number(row.n_above_ma50) }}</td><td class="n">{{ number(row.n_above_ma200) }}</td></tr></tbody>
        </table></div>
      </details>
    </section>
    <section class="panel">
      <div class="section-heading"><h2>{{ t('nav.stocks') }}</h2>
        <div class="filters"><label class="field search"><Icon name="search" /><input v-model="query" type="search" autocomplete="off" autocapitalize="characters" :aria-label="t('market.search')" :placeholder="t('market.search')" /></label>
          <Pick :label="t('market.group')" :value="chosenGroup || 'all'" :items="[['all', t('all')], ...SECTOR_ORDER.map(name => [name, group(name)])]" @pick="chosenGroup = $event === 'all' ? '' : $event" /></div></div>
      <p class="muted small">{{ t('market.tempNote') }} {{ t('market.legend') }} {{ t('market.betaNote') }} {{ t('market.universe') }}</p>
      <MarketTable :rows="active" id-field="ticker" :columns="columns" />
    </section>
    <details class="panel" :open="inactiveEntry || undefined">
      <summary>{{ t('market.inactive') }} · {{ number(inactive.length) }}</summary>
      <div v-if="inactive.length" class="table-scroll"><table>
        <thead><tr><th class="identifier">{{ t('market.ticker') }}</th><th>{{ t('market.name') }}</th><th>{{ t('market.group') }}</th><th>{{ t('market.status') }}</th><th>{{ t('date') }}</th></tr></thead>
        <tbody><tr v-for="row in inactive" :key="row.ticker"><th scope="row">{{ row.ticker }}</th><td>{{ row.name }}</td><td>{{ group(row.gics_sector) }}</td><td>{{ enumText('status', row.status, 'status.stale') }}</td><td>{{ row.status === 'delisted' ? date(row.status_date) : t('missing') }}</td></tr></tbody>
      </table></div>
    </details>
  </template>
</template>
