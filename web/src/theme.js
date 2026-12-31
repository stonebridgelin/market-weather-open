// S6：默认浅色，可切换深色；选择只存本地，不跟随系统。颜色本身全部在 style.css 的两套变量里。
import { ref } from 'vue'

export const THEME_KEY = 'mw-theme'

export function initialTheme() {
  try {
    return globalThis.localStorage?.getItem(THEME_KEY) === 'dark' ? 'dark' : 'light'
  } catch {
    // 隐私设置可能禁止读取本地存储。
    return 'light'
  }
}

export const theme = ref(initialTheme())

// 先改根节点属性再改响应式值，图表重绘时读到的已经是新主题的变量。
export function applyTheme(value) {
  const root = globalThis.document?.documentElement
  root?.setAttribute?.('data-theme', value)
  const background = root && globalThis.getComputedStyle?.(root).getPropertyValue('--background').trim()
  if (background) globalThis.document.querySelector('meta[name="theme-color"]')?.setAttribute('content', background)
  theme.value = value
}

export function toggleTheme() {
  const next = theme.value === 'light' ? 'dark' : 'light'
  applyTheme(next)
  try { globalThis.localStorage?.setItem(THEME_KEY, next) } catch {
    // 无法持久化时只在本次有效。
  }
}

// 图表配置里以 '@变量名' 引用主题颜色，绘制时换成当前主题的实际值。
export function resolveColors(value, color) {
  if (typeof value === 'string') return value.startsWith('@') ? color(value.slice(1)) : value
  if (Array.isArray(value)) return value.map(item => resolveColors(item, color))
  if (value === null || typeof value !== 'object') return value
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, resolveColors(item, color)]))
}
