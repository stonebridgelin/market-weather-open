<script setup>
import { computed, h, shallowRef, watch, defineAsyncComponent, onMounted, onUnmounted, ref, watchEffect } from 'vue'
import { optionalSession } from './optional.js'
import { loadAll } from './data.js'
import { languages, useDisplay } from './i18n.js'
import { applyTheme, theme, toggleTheme } from './theme.js'
import Logo from './components/Logo.vue'
import Icon from './components/Icon.vue'
import Pick from './components/Pick.vue'
import StateCard from './components/StateCard.vue'
import Today from './pages/Today.vue'

// 重试重新创建异步组件，避免复用拒绝的 Promise。
function lazy(loader) {
  return {
    inheritAttrs: false,
    setup(_, { attrs }) {
      const { t } = useDisplay()
      const component = shallowRef()
      function retry() {
        component.value = defineAsyncComponent({
          loader,
          loadingComponent: () => h(StateCard, { loading: true }),
          errorComponent: () => h(StateCard, { onRetry: retry }),
        })
      }
      retry()
      return () => h(component.value, attrs)
    },
  }
}
const History = lazy(() => import('./pages/History.vue'))
const Sectors = lazy(() => import('./pages/Sectors.vue'))
const Stocks = lazy(() => import('./pages/Stocks.vue'))
const Ai = lazy(() => import('./pages/Ai.vue'))
const About = lazy(() => import('./pages/About.vue'))
const Verify = lazy(() => import('./pages/Verify.vue'))
const { t, locale } = useDisplay()
const pages = { today: Today, history: History, sectors: Sectors, stocks: Stocks, ai: Ai, about: About, verify: Verify }
const tabs = Object.keys(pages)
const route = ref(globalThis.location?.hash || '')
const fromHash = () => {
  const name = route.value.match(/^#\/([a-z]+)/)?.[1]
  return name === 'replay' ? 'history' : Object.hasOwn(pages, name) ? name : 'today'
}
const active = ref(fromHash())
const data = ref(null)
const failed = ref(false)
const { results: optional, enter, invalidate, reset, failed: optionalFailed } = optionalSession()
watch(active, (page, previous) => {
  if (data.value) enter(page, previous)
}, { flush: 'sync' })
const panelProps = computed(() => ({
  d: data.value,
  ...(active.value === "stocks" ? { inactiveEntry: route.value === '#/stocks/inactive' } : {}),
  ...(active.value === 'sectors' ? { history: optional.value.history, ...optional.value.sectors } : {}),
  ...(active.value === 'stocks' ? optional.value.stocks : {}),
  ...(active.value === 'ai' ? optional.value.ai : {}),
}))
let generation = 0
async function reload() {
  const current = ++generation
  failed.value = false
  data.value = null
  // 先撤销旧请求的写入权，主数据核对完成前，切页也不能抢先取数。
  invalidate()
  try {
    const next = await loadAll()
    if (current !== generation) return
    data.value = next
    reset(active.value)
  } catch {
    if (current === generation) failed.value = true
  }
}
function pick(value) {
  locale.value = value
  try { localStorage.setItem('mw-language', locale.value) } catch {
    // 无法持久化时继续使用当前会话的选择。
  }
}
const syncHash = () => { route.value = location.hash; active.value = fromHash() }
watchEffect(() => {
  document.documentElement.lang = locale.value
  document.querySelector('meta[name="description"]')?.setAttribute('content', t('description'))
  document.title = `${t(`nav.${active.value}`)} · ${t('site')}`
})
applyTheme(theme.value)
// 手机上导航可横滑：切页或换语言后把当前页的标签滚进可见范围，只动导航自身。
const nav = ref(null)
function showTab() {
  const bar = nav.value, tab = bar?.querySelector?.('[aria-current]')
  if (tab) bar.scrollLeft = tab.offsetLeft - (bar.clientWidth - tab.offsetWidth) / 2
}
watch([active, locale], showTab, { flush: 'post' })
const themeLabel = computed(() => t(theme.value === 'light' ? 'theme.dark' : 'theme.light'))
onMounted(() => {
  showTab()
  window.addEventListener('hashchange', syncHash)
  reload()
})
onUnmounted(() => { ++generation; invalidate(); window.removeEventListener('hashchange', syncHash) })
</script>

<template>
  <a class="skip" href="#main" @click.prevent="$refs.main.focus()">{{ t('skip') }}</a>
  <header class="site-header"><div class="shell bar">
    <a class="brand" href="#/today"><Logo />{{ t('site') }}</a>
    <nav ref="nav" class="nav" :aria-label="t('site')"><a v-for="tab in tabs" :key="tab" :href="`#/${tab}`" :aria-current="active === tab ? 'page' : undefined">{{ t(`nav.${tab}`) }}</a></nav>
    <div class="tools"><Pick quiet langs :label="t('language')" :value="locale" :items="Object.entries(languages)" @pick="pick" />
      <button type="button" class="btn icon quiet" :aria-label="themeLabel" :title="themeLabel" @click="toggleTheme"><Icon :name="theme === 'light' ? 'moon' : 'sun'" /></button></div>
  </div></header>
  <main id="main" ref="main" tabindex="-1" class="shell main">
    <StateCard v-if="failed" @retry="reload" />
    <StateCard v-else-if="!data && active !== 'about'" loading />
    <StateCard v-if="data && optionalFailed(active)" slim @retry="enter(active)" />
    <component :is="pages[active]" v-if="data || active === 'about'" v-bind="panelProps" />
  </main>
  <footer class="shell foot"><p>{{ t('disclaimer') }}</p><p>{{ t('freshness') }}</p><p v-if="locale === 'fr' || locale === 'ja'">{{ t('translation') }}</p></footer>
</template>
