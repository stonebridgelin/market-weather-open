// S6 历史页日期框：数字键盘输入时自动补 "-"。日期是否存在一律用 dateOk() 判断。
import { dateOk } from './components/sectorsHistory.js'

// 只在光标位于末尾、且内容是 5–8 位纯数字或 "YYYY-" 后跟 3–4 位数字时补 "-"；其他内容原样保留。
export function maskDay(text, atEnd) {
  if (!atEnd || !/^(\d{5,8}|\d{4}-\d{3,4})$/.test(text)) return text
  const digits = text.replace('-', '')
  return [digits.slice(0, 4), digits.slice(4, 6), digits.slice(6)].filter(Boolean).join('-')
}

// 接受 YYYY-MM-DD、YYYYMMDD 及只缺一个 "-" 的写法，首尾空格忽略。
export function parseDay(text) {
  const input = text.trim()
  if (!input) return { value: '' }
  const match = /^(\d{4})-?(\d{2})-?(\d{2})$/.exec(input)
  if (!match) return { error: 'format' }
  const day = match.slice(1).join('-')
  return dateOk(day) ? { value: day } : { error: 'calendar' }
}
