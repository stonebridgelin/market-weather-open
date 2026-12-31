<script setup>
import { computed, ref } from 'vue'
import { useDisplay, i18n } from '../i18n.js'
import { systemText } from '../aiSystem.js'
import messages from '../locales/ai.json'
import StateCard from '../components/StateCard.vue'
const props = defineProps({ s: Object, err: String, d: Object })
// AI 页文案随本页分块按需加载，不占入口脚本体积。
for (const [lang, block] of Object.entries(messages)) i18n.global.mergeLocaleMessage(lang, block)
const { t, locale, colon, parens } = useDisplay()

// 数据里的枚举值是中文；界面按语言换成对应词条，认不得的原样显示。
const WORDS = {
  改善: 'better', 转差: 'worse', 没有明显变化: 'same', 无法判断: 'unsure', 偏高: 'high', 中性: 'neutral', 偏低: 'low',
  持平: 'flat', 无法比较: 'incomparable', 成立: 'held', 不成立: 'failed', 未到期: 'open', 等数据: 'waiting', 待人工: 'manual',
  已发生: 'happened', 未发生: 'notHappened', 尚无法判断: 'notYet',
}
const TAGS = {
  '[系统]': 'system', '[网上]': 'web', '[上次总结]': 'prev', '[常识]': 'common', '[推测]': 'spec',
}
const TAG_RX = /\[(?:系统|网上|上次总结|常识|推测)\]/g
const SYS_TERMS = {
  日期: 'date', 'SPX 收盘': 'spxClose', '距 90 日高点': 'dd90', 红灯: 'red', 等待熄灭天数: 'clearStreak',
  黄灯: 'yellow', '长期趋势 R': 'trendR', 灯: 'light', 指标: 'indicator', 触发线: 'threshold',
  今天状态: 'todayState', 与前一日相比: 'vsPrior', 代码: 'code', 名称: 'name', '1 日': 'd1', '22 日': 'd22',
  '相对 50 日均线': 'vsMa50', '相对 200 日均线': 'vsMa200', 温度: 'temp', '温度 5 日变化': 'tempChg5',
  '收盘相对 200 日均线': 'closeVsMa200', 'VIX（括号内为当日 80% 分位）': 'vixPct',
  '20 日波动 ÷ 252 日波动': 'volRatio', '利差较 60 日低点反弹': 'oasReb60', '利差 20 日涨幅': 'oasMom20',
  '利差距 10 日高点回落（百分点）': 'oasPull10', 三项须同时满足: 'g2All',
  '低于 0%': 'below0', 高于分位值: 'abovePct', '高于 1.50': 'above150', 三项都满足: 'all3Met',
  缺失: 'missing', 亮: 'on', 灭: 'off', 满足: 'met', 不满足: 'notMet',
  今日触发: 'triggeredToday', 今日解除: 'clearedToday', 基本不变: 'littleChanged',
  接近解除: 'closerClear', 更深入触发区: 'deeperTrigger', 接近触发: 'closerTrigger', 远离触发: 'fartherTrigger',
}
const SECTOR_CODES = new Set(['SPY', 'QQQ', 'IWM', 'SMH', 'XLK', 'XLF', 'XLE', 'XLV', 'XLI', 'XLY', 'XLP', 'XLU', 'XLB', 'XLC', 'XLRE'])

const word = value => Object.hasOwn(WORDS, value) ? t(`ai.word.${WORDS[value]}`) : value
const western = () => ['en', 'fr'].includes(locale.value)
const system = value => systemText(value, locale.value, t('ai.sys.missing'))
const replaceTags = text => {
  if (locale.value === 'zh') return text
  return text.replace(TAG_RX, (tag, offset) => {
    const label = t('ai.tag.' + TAGS[tag])
    if (!western()) return label
    const before = offset && !/\s/.test(text[offset - 1]) ? ' ' : ''
    const after = /[^\s.,;:!?)]/.test(text[offset + tag.length] || '') && text[offset + tag.length] !== '[' ? ' ' : ''
    return before + label + after
  })
}
const sysCell = value => {
  if (locale.value === 'zh' || typeof value !== 'string') return value
  if (Object.hasOwn(SYS_TERMS, value)) return t(`ai.sys.${SYS_TERMS[value]}`)
  const cell = value.replaceAll('缺失', t('ai.sys.missing'))
  return western() ? cell.replace(/（(.*?)）/g, ' ($1)') : cell
}
const unitCell = (row, j, value) => {
  if (locale.value !== 'zh' && j === 1 && value !== '缺失' && SECTOR_CODES.has(row[0])) return t(`sector.${row[0]}`)
  return sysCell(value)
}

const days = computed(() => (props.s?.available ? props.s.days : []))
const chosen = ref('')
const index = computed(() => Math.max(0, days.value.findIndex(day => day.date === chosen.value)))
const day = computed(() => days.value[index.value])
const pick = i => { chosen.value = days.value[i]?.date || '' }
const behind = computed(() => props.d?.latest?.date && days.value[0] && days.value[0].date < props.d.latest.date)
const emptyReason = computed(() => (['not_configured', 'empty'].includes(props.s?.reason) ? 'ai.off' : 'ai.unavailable'))
const links = computed(() => Object.fromEntries((day.value?.sources || []).filter(x => x.url.startsWith('https://')).map(x => [x.id, x])))
const refs = ids => (ids || []).map(id => links.value[id]).filter(Boolean)
const tables = computed(() => {
  const { history, thresholds } = day.value.system
  const rows = thresholds.rows.map(row => {
    if (row[0] !== 'G2' || row[1] === '三项须同时满足') return row
    const before = ['满足', '不满足', '缺失'].includes(row[2]) ? row[2] : '—'
    return [row[0], row[1], before, row[5], '—', row[5], row[6]]
  })
  return [history, { ...thresholds, rows }]
})
const langMap = computed(() => {
  const m = locale.value !== 'zh' ? day.value?.i18n?.[locale.value] : null
  return m && typeof m === 'object' ? m : null
})
const hasTranslation = computed(() => Boolean(langMap.value && Object.keys(langMap.value).length))
const tr = (path, fallback) => {
  const m = langMap.value
  if (m && Object.hasOwn(m, path) && typeof m[path] === 'string' && m[path]) return replaceTags(m[path])
  return fallback
}
</script>

<template>
  <header class="page-heading"><h1>{{ t('nav.ai') }}</h1><p v-if="day"><time>{{ day.date }}</time></p></header>
  <p v-if="err" class="card">{{ err }}</p>
  <StateCard v-else-if="!s" loading />
  <p v-else-if="!day" class="card" data-role="ai-empty">{{ t(emptyReason) }}</p>
  <template v-else>
    <p v-if="behind" class="card" data-role="ai-behind">{{ t('ai.behind') }}</p>
    <section class="card" data-role="ai-summary">
      <div class="ai-dates">
        <button type="button" class="btn" :disabled="index >= days.length - 1" @click="pick(index + 1)">{{ t('ai.earlier') }}</button>
        <time>{{ day.date }}</time>
        <button type="button" class="btn" :disabled="index === 0" @click="pick(index - 1)">{{ t('ai.later') }}</button>
      </div>
      <h2>{{ tr('one_line', day.one_line) }}</h2>
      <p>{{ t('ai.environment') }}{{ colon() }}<strong>{{ word(day.environment) }}</strong> · {{ t('ai.view') }}{{ colon() }}<strong>{{ word(day.risk_view.level) }}</strong></p>
      <p class="footnote">{{ t('ai.notice') }}</p>
      <p v-if="locale !== 'zh'" class="footnote" data-role="ai-lang-note">{{ t(hasTranslation ? 'ai.translatedBy' : 'ai.chineseOnly') }}</p>
      <p v-if="day.revised" class="footnote" data-role="ai-revised">{{ t('ai.revised') }}</p>
    </section>

    <section class="card" data-role="ai-compare">
      <h2>{{ t('ai.compare') }}</h2>
      <div class="ai-compare">
        <div data-role="ai-prev">
          <template v-if="day.prev_ai">
            <h3>{{ day.prev_ai.is_previous_session ? t('ai.previousDay') : t('ai.previousRun', { date: day.prev_ai.date }) }} <time>{{ day.prev_ai.date }}</time></h3>
            <p v-if="!day.prev_ai.is_previous_session" class="footnote">{{ t('ai.gapNote') }}</p>
            <p>{{ tr('prev_ai.one_line', day.prev_ai.one_line) }}</p>
            <p>{{ t('ai.view') }}{{ colon() }}{{ word(day.prev_ai.risk_view.level) }}</p>
          </template>
          <p v-else>{{ t('ai.noPrevious') }}</p>
        </div>
        <div>
          <h3>{{ t('ai.thisDay') }} <time>{{ day.date }}</time></h3>
          <p>{{ tr('one_line', day.one_line) }}</p>
          <p>{{ t('ai.view') }}{{ colon() }}{{ word(day.risk_view.level) }}</p>
        </div>
      </div>
    </section>

    <section v-if="day.drivers.length" class="card" data-role="ai-today">
      <h2>{{ t('ai.drivers') }}</h2>
      <ul><li v-for="(item, i) in day.drivers" :key="i">{{ tr(`drivers[${i}].text`, item.text) }}
        <a v-for="source in refs(item.source_ids)" :key="source.id" :href="source.url" target="_blank" rel="noopener noreferrer">[{{ source.id }}]</a></li></ul>
    </section>

    <section class="card" data-role="ai-reasons">
      <h2>{{ t('ai.reasons') }}</h2>
      <ul><li v-for="(reason, i) in day.risk_view.reasons" :key="i">{{ tr(`risk_view.reasons[${i}]`, reason) }}</li></ul>
      <h3>{{ t('ai.wrongIf') }}</h3>
      <ul><li v-for="(reason, i) in day.risk_view.wrong_if" :key="i">{{ tr(`risk_view.wrong_if[${i}]`, reason) }}</li></ul>
    </section>

    <section v-if="day.changes.length" class="card" data-role="ai-changes">
      <h2>{{ t('ai.changes') }}</h2>
      <ul><li v-for="(item, i) in day.changes" :key="i"><strong>{{ tr(`changes[${i}].topic`, item.topic) }}</strong> · {{ word(item.direction) }}{{ colon() }}{{ tr(`changes[${i}].text`, item.text) }}</li></ul>
    </section>

    <section v-if="day.observations.length" class="card" data-role="ai-observations">
      <h2>{{ t('ai.observations') }}</h2>
      <ul><li v-for="(item, i) in day.observations" :key="item.id">
        <p><time>{{ item.from_date }}</time> {{ tr(`observations[${i}].text`, item.text) }} — <strong>{{ word(item.manual_result || item.result) }}</strong></p>
        <p v-if="item.note" class="muted">{{ tr(`observations[${i}].note`, item.note) }}
          <a v-for="source in refs(item.source_ids)" :key="source.id" :href="source.url" target="_blank" rel="noopener noreferrer">[{{ source.id }}]</a></p>
      </li></ul>
    </section>

    <section v-if="day.watch.length || day.events.length" class="card" data-role="ai-watch">
      <template v-if="day.watch.length">
        <h2>{{ t('ai.watch') }}</h2>
        <ul><li v-for="(item, i) in day.watch" :key="item.id">{{ tr(`watch[${i}].text`, item.text) }} <span class="muted">{{ item.start_date }} – {{ item.due_date }}</span></li></ul>
      </template>
      <template v-if="day.events.length">
        <h2>{{ t('ai.events') }}</h2>
        <ul><li v-for="(event, i) in day.events" :key="i"><time>{{ event.date }}</time> {{ event.time_et }} {{ tr(`events[${i}].name`, event.name) }}
          <a v-for="source in refs(event.source_ids)" :key="source.id" :href="source.url" target="_blank" rel="noopener noreferrer">[{{ source.id }}]</a></li></ul>
      </template>
    </section>

    <section v-if="day.web_quotes.length" class="card" data-role="ai-quotes">
      <h2>{{ t('ai.quotes') }}</h2>
      <p class="footnote">{{ t('ai.quotesNote') }}</p>
      <ul><li v-for="(quote, i) in day.web_quotes" :key="i">{{ tr(`web_quotes[${i}].name`, quote.name) }} {{ tr(`web_quotes[${i}].value`, quote.value) }}<template v-if="quote.change">{{ parens(tr(`web_quotes[${i}].change`, quote.change)) }}</template> <time>{{ quote.date }}</time>
        <a v-for="source in refs(quote.source_ids)" :key="source.id" :href="source.url" target="_blank" rel="noopener noreferrer">[{{ source.id }}]</a></li></ul>
    </section>

    <section class="card ai-system" data-role="ai-system">
      <h2>{{ t('ai.system') }}</h2>
      <div v-for="(table, n) in tables" :key="n" class="table-scroll"><table>
        <thead><tr><th v-for="(column, i) in table.columns" :key="i">{{ sysCell(column) }}</th></tr></thead>
        <tbody><tr v-for="(row, i) in table.rows" :key="i"><td v-for="(cell, j) in row" :key="j">{{ sysCell(cell) }}</td></tr></tbody>
      </table></div>
      <p>{{ system(day.system.note) }}</p>
      <p>{{ system(day.system.other) }}</p>
      <div class="table-scroll"><table>
        <thead><tr><th v-for="(column, i) in day.system.units.columns" :key="i">{{ sysCell(column) }}</th></tr></thead>
        <tbody><tr v-for="(row, i) in day.system.units.rows" :key="i"><td v-for="(cell, j) in row" :key="j">{{ unitCell(row, j, cell) }}</td></tr></tbody>
      </table></div>
      <ul v-if="day.system.gaps.length" class="footnote"><li v-for="(gap, i) in day.system.gaps" :key="i">{{ system(gap) }}</li></ul>
    </section>

    <section class="card" data-role="ai-sources">
      <h2>{{ t('ai.sources') }}</h2>
      <ul class="ai-sources"><li v-for="source in Object.values(links)" :key="source.id">[{{ source.id }}]
        <a :href="source.url" target="_blank" rel="noopener noreferrer">{{ source.title }}</a></li></ul>
      <template v-if="day.gaps.length">
        <h3>{{ t('ai.gaps') }}</h3>
        <ul><li v-for="(gap, i) in day.gaps" :key="i">{{ tr(`gaps[${i}]`, gap) }}</li></ul>
      </template>
      <p class="footnote">{{ day.model }} · {{ day.generated_at }}</p>
    </section>
  </template>
</template>
