// 每个资源只有当前代次能提交结果。离页撤销在途请求的写入权，成功数据保留到全局刷新。
import { ref } from 'vue'
import { loadSectors, loadSectorHistory, loadStocks, loadAi } from './data.js'
import { SECTOR_UNITS } from './sectors.js'
import { validStockWindows } from './stocks.js'
import { dateOk, unitRowsOk } from './components/sectorsHistory.js'

const loaders = { sectors: loadSectors, stocks: loadStocks, history: loadSectorHistory, ai: loadAi }
const keys = page => page === 'sectors' ? ['sectors', 'history'] : page === 'stocks' ? ['stocks'] : page === 'ai' ? ['ai'] : []

function usable(key, result) {
  if (key === 'history') return result?.available === true && dateOk(result.as_of) &&
    SECTOR_UNITS.every(code => unitRowsOk(result.units?.[code], result.as_of))
  const s = result?.s
  // AI 页“未启用／尚无分析”是正常状态，不出重试卡；读取或格式错误才重试。
  if (key === 'ai') return !!s
  if (!s?.available) return false
  if (key === 'stocks') return validStockWindows(s.stocks)
  return Array.isArray(s.units) && s.units.length === SECTOR_UNITS.length &&
    SECTOR_UNITS.every(code => s.units.some(row => row?.unit === code))
}

// 页面与会话共用的匹配判断（S4-N01）：两项各自可用后才调用；日期相同且哈希非空、相等。
export function historyMatches(snapshot, history) {
  return snapshot.as_of === history.as_of && !!snapshot.source_sha256 && snapshot.source_sha256 === history.latest_sha256
}

export function optionalSession() {
  const results = ref({})
  const ids = { sectors: 0, stocks: 0, history: 0, ai: 0 }
  let generation = 0
  function valid(key) {
    const value = results.value[key]
    if (!usable(key, value)) return false
    const snapshot = results.value.sectors
    return key !== 'history' || !usable('sectors', snapshot) || historyMatches(snapshot.s, value)
  }
  async function request(key) {
    const epoch = generation
    const id = ++ids[key]
    delete results.value[key]
    const result = await loaders[key]()
    if (epoch === generation && ids[key] === id) results.value[key] = result
  }
  function enter(page, previous) {
    for (const key of keys(previous)) ++ids[key]
    let needed = keys(page).filter(key => !valid(key))
    // S4：行业快照与走势图各自可用但日期或哈希对不上时，只重取一项永远对不齐，两项一起取。
    if (needed.includes('history') && ['sectors', 'history'].every(key => usable(key, results.value[key]))) needed = keys(page)
    needed.forEach(request)
  }
  function invalidate() {
    ++generation
    results.value = {}
  }
  function reset(page) {
    invalidate()
    enter(page)
  }
  function failed(page) {
    return keys(page).some(key => Object.hasOwn(results.value, key) && !valid(key) &&
      (key !== 'history' || Object.hasOwn(results.value, 'sectors')))
  }
  return { results, enter, invalidate, reset, failed }
}
