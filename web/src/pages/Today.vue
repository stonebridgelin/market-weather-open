<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { shouldShowTrendRPanel } from '../data.js'
import { useDisplay } from '../i18n.js'
import { dayLimit, narrow } from '../viewport.js'
import Dial from '../components/Dial.vue'
import Icon from '../components/Icon.vue'
import TrendChart from '../components/LazyChart.js'
import { displayRows, laneText } from '../rows.js'
import { buildOption } from '../chart.js'
import Lamp from '../components/Lamp.vue'

const props = defineProps({ d: Object })
const { t, locale, colon, enumText, number, decimal, flag, raw } = useDisplay()
const record = computed(() => props.d.latest)
const warning = computed(() => props.d.wp?.latest)
const b0 = computed(() => props.d.wp?.display.schema === 'mw-wprime-display/4')
const tier = computed(() => b0.value ? warning.value.tier_display : warning.value?.tier)
const red = computed(() => b0.value ? warning.value.red_display : warning.value?.w_prime)
const held = computed(() => b0.value && red.value === 1 && warning.value.w_prime === 0)
const restarted = computed(() => {
  if (!b0.value || red.value !== 1 || warning.value.w_prime !== 1) return false
  // 按记录器交易日找上一日，缺主行时不跨过缺口回看。
  const previousDate = props.d.rows.at(-2)?.date
  if (!previousDate) return false
  const { forward_start: start, rows, backtest_rows: backtest } = props.d.wp.display
  const previous = (previousDate < start ? backtest : rows).find(row => row.date === previousDate)
  return previous?.red_display === 1 && previous.w_prime === 0 && previous.red_off_streak > 0
})
const lamps = computed(() => ['L1', 'L2', 'L3', warning.value ? 'G2' : 'L4'].map(key =>
  ({ key, value: key === 'G2' ? warning.value.g2 : record.value[key] })))
const lampState = value => value === 1 ? 'is-on' : value === 0 ? 'is-off' : 'is-un'
const showTrendR = computed(() => props.d?.build?.trend_display === true)
const trendRRow = computed(() => {
  if (!showTrendR.value || !props.d?.trendR || props.d.trendR.degraded || !record.value) return null
  return (props.d.trendR.rows || []).find((r) => r && typeof r === 'object' && r.date === record.value.date) || null
})
const trendRStatusKey = computed(() => {
  const rv = trendRRow.value?.r
  return rv === 1 ? 'trendR.on' : rv === 0 ? 'trendR.off' : 'trendR.missing'
})
const trendRReviewMonth = computed(() => {
  const rd = props.d?.trendR?.review_date
  return typeof rd === 'string' && rd.length >= 7 ? rd.slice(0, 7) : ''
})
// N05：与说明页共用同一套显示条件（需开启开关且具备有效复盘年月）
const showTrendRPanel = computed(() => shouldShowTrendRPanel(props.d))
const redOf = row => b0.value ? row.red_display : row.w_prime
// 旧格式没有 W′ 与 G2：小图只画旧 W 一条。
const recent = computed(() => (warning.value ? displayRows(props.d)
  : props.d.rows.map(r => ({ date: r.date, spx_close: r.spx_close, w_prime: r.W, source: 'record' }))).slice(-60))
const lanes = computed(() => warning.value ? [['display', t('term.display')], ['g2', t('term.g2')]] : [['display', t('today.old')]])
const chart = computed(() => buildOption({ rows: recent.value, days: recent.value.map(r => r.date), lanes: lanes.value,
  red: redOf, t, decimal, laneText: (row, key) => laneText(row, key, { t, flag, raw, red: redOf }), compact: true, narrow: narrow.value, dense: recent.value.length > dayLimit.value }))
// 每盏灯最近 30 条正式记录，直接转述已公开的逐日值。
const trail = key => {
  const official = key === 'G2' ? displayRows(props.d).filter(r => r.source === 'record').map(r => ({ date: r.date, value: r.g2 ?? null })) : props.d.rows.map(r => ({ date: r.date, value: r[key] }))
  return official.slice(-30)
}
const trails = computed(() => Object.fromEntries(lamps.value.map(({ key }) => [key, trail(key)])))
// 指到或点到某一日时，下方改写为该日日期与灯态；手机同样可用。
const hover = ref(null)
function probe(key, event) {
  const box = event.currentTarget.getBoundingClientRect(), list = trails.value[key]
  const item = list[Math.max(0, Math.min(list.length - 1, Math.floor((event.clientX - box.left) / box.width * list.length)))]
  hover.value = item ? { key, ...item } : null
}
// 触摸松手会立刻离开元素，所以只有鼠标移出才恢复；手指点到某日后保留，点别处恢复。
const leave = event => { if (event.pointerType === 'mouse') hover.value = null }
const outside = event => { if (!event.target?.closest?.('.trail')) hover.value = null }
onMounted(() => globalThis.document?.addEventListener?.('pointerdown', outside))
onBeforeUnmount(() => globalThis.document?.removeEventListener?.('pointerdown', outside))
const title = key => { const text = t(key === 'G2' ? 'term.g2' : `lamps.${key}`); return text.replace(/^(L\d · |G2\s?)/, '').replace(/^[（(](.*)[）)]$/, '$1') }
</script>

<template>

  <p v-if="!record" class="card">{{ t('today.unstarted') }}</p>
  <template v-else>
    <section class="card hero" :data-tier="tier" data-role="wp-conclusion">
      <div class="signal-summary">
        <template v-if="warning">
          <p class="eyebrow"><time>{{ record.date }}</time> · {{ t('tradingDay') }}</p>
          <h1 data-role="wp-tier">{{ enumText('tier', tier) }}</h1>
          <div v-if="red !== 0 || warning.g2 === 1" class="signal-badges">
            <span v-if="red === 1" class="signal-badge" :class="held ? 'badge-held' : 'badge-triggered'" data-role="red-badge">
              <span aria-hidden="true">{{ held ? '◉' : '●' }}</span> {{ t('term.red') }}
            </span>
            <span v-if="warning.g2 === 1" class="signal-badge badge-yellow" :data-role="held ? 'yellow-still-on' : 'yellow-badge'">
              <span aria-hidden="true">◆</span> {{ t(held ? 'today.yellowStillOn' : 'term.yellow') }}
            </span>
            <span v-if="red == null" class="signal-badge badge-unknown" data-role="red-unknown">
              <span aria-hidden="true">◇</span> {{ t('term.display') }} · {{ t('unknown') }}
            </span>
            <span v-if="held" class="release-check" data-role="release-check">{{ t('today.releaseCheck', { days: number(warning.red_off_streak) }) }}</span>
          </div>
          <p v-if="restarted" class="notice" data-role="release-reset">{{ t('today.releaseReset') }}</p>
          <p v-else-if="held" class="hold" data-role="b0-hold">{{ t('today.hold', { days: number(warning.red_off_streak) }) }}</p>
          <p v-else-if="b0 && warning.red_off_streak === 3" class="notice">{{ t('today.exit') }}</p>
          <p v-if="!b0">{{ t('today.legacy') }}</p>
          <p v-if="warning.reason" class="muted">{{ enumText('status', warning.reason) }}</p>
          <p class="count-note">{{ t('today.counts', { lit: number(warning.n_prime), available: number(warning.a_prime) }) }}</p>
          <dl class="signal-values">
            <div data-reading="display"><dt>{{ t(b0 ? 'term.display' : 'term.red') }}</dt><dd><Lamp :value="red" /></dd></div>
            <div data-reading="yellow"><dt>{{ t('term.yellow') }}</dt><dd><Lamp :value="warning.g2" yellow /></dd></div>
            <div data-reading="raw"><dt>{{ t('term.raw') }}</dt><dd><Lamp :value="warning.w_prime" :text="raw(warning)" /></dd></div>
          </dl>
        </template>
        <h2 v-else>{{ t('today.old') }} · <Lamp :value="record.W" /></h2>
      </div>
      <Dial :lamps="lamps" :lit="warning ? warning.n_prime : record.n_lit" :available="warning ? warning.a_prime : record.n_available" :name="warning ? 'W′' : 'W'" :unknown="warning ? red == null : record.W == null" />
    </section>
    <section v-if="showTrendRPanel" class="panel trend-r-panel" data-role="trend-r-panel">
      <div class="trend-r-row">
        <p class="trend-r-status" data-role="trend-r-status">
          <strong>{{ t('trendR.label') }}{{ colon() }}{{ t(trendRStatusKey) }}</strong>
        </p>
        <span class="trend-r-badge" data-role="trend-r-badge">{{ t('trendR.badge') }}</span>
      </div>
      <p class="trend-r-note" data-role="trend-r-note">
        {{ t('trendR.disclaimer') }}<template v-if="trendRReviewMonth">{{ ' ' }}{{ t('trendR.reviewNote', { reviewMonth: trendRReviewMonth }) }}</template>
      </p>
    </section>
    <section v-if="recent.length" class="card">
      <div class="section-heading"><h2>{{ t('spx') }} <small class="inline">{{ t('market.trend') }}</small></h2><a class="btn" href="#/history">{{ t('nav.history') }} <Icon name="right" /></a></div>
      <TrendChart :option="chart.option" :height="chart.height" :label="t('market.trend')" />
      <p v-if="recent.some(r => r.source === 'backtest')" class="footnote">{{ t('history.recordNote') }}</p>
    </section>
    <section>
      <div class="section-heading loose"><h2>{{ t(warning ? 'today.components' : 'today.old') }}</h2><p v-if="warning" class="muted">{{ t('today.trigger') }}</p></div>
      <ul class="lamps">
        <li v-for="lamp in lamps" :key="lamp.key" class="card" :class="lampState(lamp.value)" :data-lamp="lamp.key">
          <div class="lamp-top"><b>{{ lamp.key }}</b><Lamp :value="lamp.value" /></div>
          <p class="lamp-title" :title="t(lamp.key === 'G2' ? 'term.g2' : `lamps.${lamp.key}`)">{{ title(lamp.key) }}</p>
          <div class="trail" aria-hidden="true" @pointerdown="probe(lamp.key, $event)" @pointermove="probe(lamp.key, $event)" @pointerleave="leave"><i v-for="x in trails[lamp.key]" :key="x.date" :class="[lampState(x.value), { lit: hover?.date === x.date }]"></i></div>
          <p v-if="hover?.key === lamp.key" class="trail-ends"><b>{{ hover.date }} · {{ flag(hover.value) }}</b></p><p v-else class="trail-ends"><span>{{ trails[lamp.key][0]?.date }}</span><span>{{ record.date }}</span></p>
        </li>
      </ul>
    </section>
    <section class="card strip">
      <h2 class="sr">{{ t('today.observations') }}</h2>
      <dl><div><dt>{{ t('spx') }}</dt><dd>{{ decimal(record.spx_close) }}</dd></div>
        <div v-for="([field, label]) in [['obs_spx','obsSpx'], ['obs_vix','obsVix'], ['obs_oas','obsOas']]" :key="field"><dt>{{ t(label) }}</dt><dd>{{ record[field] || t('missing') }}</dd></div></dl>
      <a class="btn" href="#/verify">{{ t('nav.verify') }} <Icon name="right" /></a>
    </section>
    <section v-if="b0" class="card notes"><h2>{{ t('term.b0') }}</h2><p>{{ t('rule') }}</p><p>{{ t('study') }}</p></section>
  </template>
  <section v-if="locale === 'en'" class="panel">
    <h2>Northline — a novel series by Lin Stonebridge.</h2>
    <p>An engineer builds four market warning lights, then timestamps every reading so he can't rewrite it later. This site is the real-world counterpart.</p>
    <a class="btn" href="four-lights/">See the four lights</a>
  </section>
</template>
