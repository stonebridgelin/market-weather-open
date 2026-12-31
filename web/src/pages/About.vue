<script setup>
import { computed } from 'vue'
import { shouldShowTrendRPanel } from '../data.js'
import { useDisplay } from '../i18n.js'
import Icon from '../components/Icon.vue'
const props = defineProps({ d: Object })
const { t } = useDisplay()
const showTrendRPanel = computed(() => shouldShowTrendRPanel(props.d))
const trendRReviewMonth = computed(() => {
  const rd = props.d?.trendR?.review_date
  return typeof rd === 'string' && rd.length >= 7 ? rd.slice(0, 7) : ''
})
</script>

<template>
  <header class="page-heading"><h1>{{ t('nav.about') }}</h1></header>
  <section class="panel reading">
    <h2>{{ t('about.raw') }}</h2>
    <p>{{ t('today.trigger') }}</p><p>{{ t('rule') }}</p><p>{{ t('about.exit') }}</p><p>{{ t('about.g2') }}</p><p class="notice">{{ t('study') }}</p>
  </section>
  <section v-if="showTrendRPanel" class="panel reading trend-r-panel" data-role="trend-r-about">
    <h2>{{ t('trendR.aboutTitle') }}</h2>
    <p><span class="trend-r-badge" data-role="trend-r-badge">{{ t('trendR.badge') }}</span></p>
    <p>{{ t('trendR.aboutDef') }}</p>
    <p class="trend-r-note">{{ t('trendR.disclaimer') }}<template v-if="trendRReviewMonth"> {{ t('trendR.reviewNote', { reviewMonth: trendRReviewMonth }) }}</template></p>
  </section>
  <section class="panel reading"><h2>{{ t('about.records') }}</h2><p>{{ t('about.separation') }}</p><p class="actions"><a class="btn" href="#/history">{{ t('nav.history') }} <Icon name="right" /></a><a class="btn" href="#/verify">{{ t('nav.verify') }} <Icon name="right" /></a></p></section>
  <section class="panel reading"><h2>{{ t('about.panels') }}</h2><p>{{ t('market.tempNote') }}</p><p>{{ t('market.betaNote') }}</p><p>{{ t('market.universe') }}</p><p>{{ t('about.bases') }}</p><p>{{ t('forecast.note') }}</p></section>
</template>
