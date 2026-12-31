<script setup>
import { computed } from 'vue'
import { useDisplay } from '../i18n.js'
const props = defineProps({ d: Object })
const { t, number } = useDisplay()
const base = import.meta.env.BASE_URL
const record = computed(() => props.d.latest)
const commit = computed(() => props.d.wp?.display.rows.find(row => row.date === record.value?.date)?.commit)
const files = computed(() => [
  'llms.txt', 'summary.md',
  ...(props.d.wp?.display.effective_date ? ['llms-en.txt', 'summary-en.md'] : []),
  'data/latest.json', 'data/history.json', 'data/ledger.json', 'data/schema.json', 'data/build.json',
  ...(props.d.wp ? ['data/wprime_display.json'] : []),
])
const metadata = [
  ['version', 'build'], ['generator_sha256', 'generator'], ['wprime_display_sha256', 'display'],
  ['display_rebase_sha256', 'extension'], ['prefix_end_date', 'prefix'],
]
function safeLink(value) {
  if (typeof value !== 'string' || !value.startsWith('https://')) return false
  try { return Boolean(new URL(value).hostname) } catch { return false }
}
const receiptFields = ['tsa', 'gen_time', 'conservative_time', 'valid', 'evidence', 'tsr_file']
function receiptText(field, value) {
  if (field === 'valid') {
    if (value === 'True') return t('receipt.accepted')
    if (value === 'False') return t('receipt.rejected')
  }
  if (field === 'evidence') {
    if (value === '证据不足') return t('receipt.insufficient')
    if (value === 'ok' || value === 'compromised') return t('receipt.' + value)
  }
  return value === '' || value == null ? t('missing') : value
}
</script>

<template>
  <header class="page-heading"><h1>{{ t('nav.verify') }}</h1></header>
  <section v-if="record" class="panel">
    <h2>{{ t('verify.provenance') }} <time>{{ record.date }}</time></h2>
    <dl class="metadata">
      <dt>{{ t('verify.line') }}</dt><dd>{{ number(record.chain_line) }}</dd>
      <dt>{{ t('verify.payloadHash') }}</dt><dd><code>{{ record.payload_hash }}</code></dd>
      <template v-if="commit"><dt>{{ t('verify.commit') }}</dt><dd><code>{{ commit }}</code></dd></template>
      <dt>{{ t('verify.timely') }}</dt><dd>{{ t(record.on_time_local === true ? 'yes' : record.on_time_local === false ? 'no' : 'unknown') }}</dd>
    </dl>
    <ul class="link-list links">
      <li v-for="key in ['payload', 'day_list', 'tsa', 'clock']" :key="key">
        <a v-if="safeLink(record.links?.[key])" :href="record.links[key]" target="_blank" rel="noopener">{{ t(`verify.${key === 'day_list' ? 'dayList' : key}`) }}</a>
        <span v-else class="muted">{{ t(`verify.${key === 'day_list' ? 'dayList' : key}`) }} · {{ t('verify.unavailable') }}</span>
      </li>
      <li v-if="commit"><a :href="`${base}attest/wprime/attest/${record.date}.json`">{{ t('verify.wp') }}</a></li>
    </ul>
    <h3>{{ t('verify.receipts') }}</h3>
    <p v-if="!record.receipts?.length">{{ t('verify.noReceipts') }}</p>
    <div v-else class="receipts"><dl v-for="(receipt, index) in record.receipts" :key="index" class="metadata inset">
      <template v-for="field in receiptFields" :key="field">
        <dt>{{ t('receipt.' + field) }}</dt><dd><code>{{ receiptText(field, receipt[field]) }}</code></dd>
      </template>
    </dl></div>
    <p class="footnote">{{ t('verify.local') }}</p>
  </section>
  <section class="panel reading"><h2>{{ t('verify.steps') }}</h2><p>{{ t('verify.hashNote') }}</p></section>
  <section class="panel">
    <h2>{{ t('verify.files') }}</h2>
    <ul class="link-list files"><li v-for="file in files" :key="file"><a :href="base + file">{{ file }}</a></li></ul>
    <dl class="metadata"><template v-for="([field, label]) in metadata" :key="field"><template v-if="d.build[field]"><dt>{{ t(`verify.${label}`) }}</dt><dd><code>{{ d.build[field] }}</code></dd></template></template></dl>
  </section>
</template>
