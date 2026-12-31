import { createI18n } from 'vue-i18n'
import { useI18n } from 'vue-i18n'
import zh from './locales/zh.json'
import en from './locales/en.json'
import fr from './locales/fr.json'
import ja from './locales/ja.json'

export const messages = { zh, en, fr, ja }
export const languages = { en: 'English', zh: '中文', fr: 'Français', ja: '日本語' }

export function initialLocale() {
  try {
    const requested = new URLSearchParams(globalThis.location?.search).get('lang')
    if (Object.hasOwn(messages, requested)) return requested
    const saved = globalThis.localStorage?.getItem('mw-language')
    if (Object.hasOwn(messages, saved)) return saved
  } catch {
    // 隐私设置可能禁止读取本地存储。
  }
  return 'en'
}

export const i18n = createI18n({ legacy: false, locale: initialLocale(), fallbackLocale: 'en', messages })

export function useDisplay() {
  const { t, te, locale } = useI18n()
  const enumText = (prefix, code, fallback = 'missing') => {
    const key = typeof code === 'string' ? `${prefix}.${code}` : ''
    return t(key && te(key) ? key : fallback)
  }
  const number = (value, options) => Number.isFinite(value)
    ? new Intl.NumberFormat(locale.value, options).format(value)
    : t('missing')
  const decimal = (value) => number(value, { maximumFractionDigits: 2 })
  const percent = (value) => number(value, { style: 'percent', maximumFractionDigits: 1 })
  const flag = (value) => t(value === 1 ? 'on' : value === 0 ? 'off' : 'unknown')
  const raw = (row) => row.status === 'not_computed' ? t('pending') : flag(row.w_prime)
  const colon = () => ({ en: ': ', fr: ' : ' })[locale.value] ?? '：'
  const parens = text => ['en', 'fr'].includes(locale.value) ? ' (' + text + ')' : '（' + text + '）'
  return { colon, parens, t, locale, enumText, number, decimal, percent, flag, raw }
}
