// 只做显示转换，不做任何计算：null 一律显示“缺失”，不当 0。
export const MISSING = '缺失'
export const v = (x) => (x === null || x === undefined ? MISSING : String(x))
// 价格只改显示位数，不改数据：绝对值 ≥ 1 最多 2 位小数，< 1 最多 4 位，去掉末尾的 0
export const price = (x) => {
  if (typeof x !== 'number' || !Number.isFinite(x)) return v(x)
  return String(Number(x.toFixed(Math.abs(x) >= 1 ? 2 : 4)))
}
// 价格纵轴刻度：取整并加千分位（轴上限是计算值，可能带长小数）
export const priceAxis = (x) => Math.round(x).toLocaleString('en-US')
export const lamp = (x) => (x === 1 ? '亮' : x === 0 ? '未亮' : MISSING)
export const lampType = (x) => (x === 1 ? 'danger' : x === 0 ? 'info' : 'warning')
export const smState = (x) => (x === 1 ? '警报中' : x === 0 ? '无警报' : '待更新')
// 历史图提示框：台账记录 SMx_event = close 的当日标"当日解除"（与图中绿色菱形、表格一致）
export const smTip = (st, ev) => (ev === 'close' ? '无警报（当日解除）' : smState(st))
export const smEvent = (e) => (e === null || e === undefined ? '待更新' : e === '' ? '无转换' : e === 'open' ? '当日开启警报' : e === 'close' ? '当日解除' : e)
export const eventTag = (e) => (e === 'open' ? 'danger' : e === 'close' ? 'success' : 'info')
export const onTime = (x) => (x === true ? '按时（本地预判）' : x === false ? '不按时（本地预判）' : '无（台账待更新或为空）')
export const SM = ['SM1', 'SM2', 'SM3', 'SM4']
export const ANGLES = [
  ['A1', '恐慌：VIX 低于 252 日中位数'],
  ['A2', '信用：OAS 20 日变化 ≤ 0'],
  ['A3', '波动：RV20 ≤ RV252'],
  ['A4', '价格：SPX 高于 50 日均线'],
  ['A5', 'market-risk A 等级 = 0'],
]
export const angle = (a) => (a === '1' ? '好转' : a === '0' ? '未好转' : a === '-' ? MISSING : v(a))
// T04 设计 4.5 批准的全站声明（与生成器 build.py 的 NOT_METRICS 逐字一致）
export const NOT_METRICS = '本网站不含任何表现指标（命中率、预警后涨跌或回撤等），不构成投资建议。前瞻记录页只转述记录；行业页含一项限定资格的 SPY 未来 20 日波动候选预报，不是涨跌预测。'
export const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c])
export const PENDING = '台账待更新：台账尚未形成连到该日的连续完整前缀（可能是当日缺行或前序缺口）'

// 颜色约定：红 = 预警（危险）信号亮；琥珀 = 解除状态机仍在警报中；绿 = 解除 / 好转；灰 = 未亮；黄 = 缺失
export const COLOR = { danger: '#c0392b', alarm: '#d97706', release: '#15803d', off: '#9ca3af', missing: '#ca8a04' }
export const SM_RULE = {
  SM1: { name: 'SM-1 全灭', days: 10, rule: '亮灯数 = 0（且可用灯数 ≥ 4）' },
  SM2: { name: 'SM-2 压力回落', days: 5, rule: 'VIX 低于 252 日中位数，且 OAS 20 日变化 ≤ 0' },
  SM3: { name: 'SM-3 价格确认', days: 3, rule: 'SPX 收盘 > 200 日均线 × 1.02' },
  SM4: { name: 'SM-4 多角度好转', days: 5, rule: '五个角度中可用 ≥ 4 且好转 ≥ 4' },
}
export const smTag = (x) => (x === 1 ? 'warning' : x === 0 ? 'success' : 'info')
export const smStateLong = (x) => (x === 1 ? '警报中（尚未解除）' : x === 0 ? '无警报' : '待更新')
export const angleTag = (a) => (a === '1' ? 'success' : a === '0' ? 'info' : 'warning')
// 缺失用浅色描边（effect = plain），与琥珀色"警报中"区分
export const eff = (x) => (x === null || x === undefined || x === '-' ? 'plain' : 'dark')

// ── 附注 C（T03 设计 v1.3 附注 C v2）：今日页"预警信号"按角色分组。只转述载荷，不做判定。
export const TODAY_SUBTITLE = '载荷记录值：记录器当日写入载荷的值；红色只用于主预警 W 及其组成灯。'
export const TODAY_GROUPS = {
  main: { title: '主预警 W 与组成它的 4 盏灯', desc: 'L1–L4 全部可用时（前瞻期 L5 按设计缺失），亮灯 ≥ 2 盏则 W 亮；不满足可用条件时 W 记为缺失。W 的值取自载荷，网页不做判定。' },
  desc: { title: '描述', desc: '用来描述状态，不是独立的预警，也不参与 W 的判定。W3 取同一组灯，亮灯 ≥ 3 盏（可用条件同 W）；PU、PU-B 分别结合 market-risk A、B 的等级与 L2–L4。' },
  ref: { title: '对照', desc: '用于与 W 对照，不参与 W 的判定。S1 只看 L1；market-risk A、B 是另一套系统，等级 0/1/2 是其警戒等级（≥ 1 视为提示），不是证据强度。' },
}
// 组①：W 与 L1–L4（L5 不作格子，见 todayL5Note）
export const TODAY_LAMPS = [
  ['L1', 'L1 价格趋势', 'SPX 跌破 200 日均线'],
  ['L2', 'L2 恐慌', 'VIX 高于近 252 日的 80% 分位'],
  ['L3', 'L3 波动放大', '20 日波动 > 1.5 × 252 日波动'],
  ['L4', 'L4 信用压力', '高收益债利差 60 日上升 ≥ 1 个百分点'],
]
// 组②③：[载荷字段, 格子标题, 是否 market-risk 等级]
export const TODAY_DESC = [['W3', 'W3 二级（≥ 3 盏亮）', false], ['PU', 'PU（A ≥ 1 且 L2–L4 有亮）', false], ['PU_B', 'PU-B（同上，用 B）', false]]
export const TODAY_REF = [['S1', 'S1 只看 200 日线', false], ['mr_A', 'market-risk A（对照）', true], ['mr_B', 'market-risk B（对照）', true]]
// 新增两种样式的颜色（附注 C 2.2；签发实施要点 2：深蓝图例圆点同色）
export const TODAY_COLOR = { blue: '#1e40af', outline: '#4b5563' }
const isMissing = (x) => x === null || x === undefined
// 组②③格子：on = 深蓝实心；off = 深灰描边；missing = 现有浅色描边"缺失"
export const descTag = (x, isLevel) => {
  if (isLevel) return typeof x === 'number' ? { kind: x >= 1 ? 'on' : 'off', text: '等级 ' + String(x) } : { kind: 'missing', text: MISSING }
  return x === 1 ? { kind: 'on', text: '亮' } : x === 0 ? { kind: 'off', text: '未亮' } : { kind: 'missing', text: MISSING }
}
// 组①"本日记录"摘要（附注 C 2.5 逐字模板）
export const todaySummary = (r) => {
  const names = (pred) => TODAY_LAMPS.filter(([k]) => pred(r[k])).map(([, n]) => n)
  const lit = names((x) => x === 1), miss = names(isMissing)
  return '本日记录：值为 1 的灯：' + (lit.length ? lit.join('、') : '无') + '；'
    + (miss.length ? '缺失的灯：' + miss.join('、') + '；' : '')
    + '亮灯数 ' + v(r.n_lit) + '；可用灯数 ' + v(r.n_available) + '。'
}
export const TODAY_L5_NOTE = 'L5 宽度背离（MMTH）：前瞻期按设计不使用手动导出的 MMTH，L5 按缺失处理，W 按 4 盏灯降级运行（R-fwd 设计 v5）。'
export const todayL5Note = (x) => TODAY_L5_NOTE + (isMissing(x) ? '' : '（本日记录值：' + String(x) + '，与设计不符，请核对）')
// 卡片底部一段（附注 C 2.4 逐字；spx_close 原值，不舍入）
export const todayFooter = (r) => '观测日：SPX ' + v(r.obs_spx) + '；VIX ' + v(r.obs_vix) + '；OAS ' + v(r.obs_oas) + '（OAS 按设计用前一交易日的值）。'
  + 'SPX 收盘（记录值）：' + v(r.spx_close) + '。'
  + 'market-risk 读取状态：' + v(r.mr_status) + '（A ' + v(r.mr_A_status) + '，B ' + v(r.mr_B_status) + '）。'

// ── 两级预警展示（展示设计 v6 ＋ v9 变更单，已签）：切换后今日页、历史页、说明页共用。只做显示转换，不做判定。
// 含义文字（v6 §1 逐字，与生成器 ROLES_WPRIME 一致）与常驻声明（v6 §3.5 逐字，与生成器 WPRIME_DECLARATION 一致）
export const WP_ROLE = { red: '至少两盏组成灯同时触发（组成灯涉及价格趋势、波动与信用）。', yellow: '信用利差从低位明显回升，表示信用环境在转差。' }
export const WP_DECLARATION = '两级组合（红灯＋黄灯）未通过预先登记的统计检验；W′ 尚无前瞻验证结论；亮灯描述当前风险状态，不表示即将下跌。'
// 颜色（v6 §1）：红沿用；黄新增；黄·红不可判 = 黄底加斜线纹理
export const WP_COLOR = { red: '#c0392b', yellow: '#e0a100' }
export const WP_TIER_SHORT = { red: '红灯', yellow: '黄灯', yellow_red_unknown: '黄灯·红灯不可判', none: '无', missing: '缺失' }
// 当日层级一句话（与生成器 wp_tier_text 一致，测试核对）
// 入口严格校验（R3 审查）：tier 须为字符串且属于五个合法值，才进入原有文字分支；其余（缺字段、数组、对象、契约外字符串等）
// 一律"不可判"。此检查在按 status 提前返回之前；只用 typeof 与 Set 判断，不把 tier 转成字符串或属性键，对象不会抛错。
const WP_TIERS = new Set(['red', 'yellow', 'yellow_red_unknown', 'none', 'missing'])
const WP_TIER_TEXT = { red: '红灯', yellow: '黄灯', yellow_red_unknown: '黄灯（红灯不可判）', none: '无（红灯、黄灯均未亮）' }
export const wpTierText = (w) => {
  if (typeof w.tier !== 'string' || !WP_TIERS.has(w.tier)) return '不可判'
  if (w.status !== 'computed') return '缺失（' + w.reason_text + '）'
  if (w.tier === 'missing') return w.w_prime === 0 ? '缺失（黄灯不可判）' : w.g2 === 0 ? '缺失（红灯不可判）' : '缺失（红灯、黄灯均不可判）'
  return WP_TIER_TEXT[w.tier]
}
// 黄灯原始值：红灯亮时照常显示（v6 §1）
export const wpG2Text = (w) => lamp(w.g2) + (w.g2 === 1 && w.w_prime === 1 ? '（红灯已亮）' : '')
export const wpLampType = (x) => lampType(x)
// 回测段旁注（v9 §C.2 逐字）与分界线文字（v9 §C.1）
export const wpBacktestNote = (D) => D + ' 之前为按 W′ 规则（四灯口径）以现有数据事后回算的结果，参数来自已观察历史，不代表当时的实际提示。'
export const wpBoundaryLabel = (D) => '回测｜逐日记录（自 ' + D + ' 起）'
// 说明页段落（v9 §C.3 逐字；<S>、<D_launch> 运行期取自 wprime_display.json）
export const wpAboutPara = (S, D) => '自 ' + S + " 的记录起，本站主预警（红灯）改为 W′：以'信用利差反弹'G2 代替原 L4，其余规则不变（L5 目前缺失，按可用灯计算）；另设黄灯'信用先行'（G2 原始值）。红灯表示至少两盏组成灯同时触发，黄灯表示信用环境在转差，二者都描述当前风险状态。历史页 " + D + ' 之前为按 W′ 规则的事后回测，' + D + ' 起为逐日记录；个别日期可能未计算、封存或未取得合格存证。W′ 的前瞻评价期自 2026-11-12 起，按预先登记的协议进行，结果出来前不显示任何成绩。W′ 暂不设解除规则。'
// 补充 B 合并版 §8：/3 的说明页段落（逐字）；分界日按 schema 取值
export const wpAboutPara3 = (S, L) => '自 ' + S + " 的记录起，本站主预警（红灯）改为 W′：以'信用利差反弹'G2 代替原 L4，其余规则不变（L5 目前缺失，按可用灯计算）；另设黄灯'信用先行'（G2 原始值）。红灯表示至少两盏组成灯同时触发，黄灯表示信用环境在转差，二者都描述当前风险状态。W′ 的前瞻评价自 " + L + ' 起算，按预先登记的协议进行，单日是否计入评价以协议规定为准，结果出来前不显示任何成绩。历史页 ' + L + ' 之前展示的是按 W′ 规则事后计算的结果；此前已逐日生成的原记录及其存证继续保留，不作修改。个别日期可能未计算、封存或未取得合格存证。W′ 暂不设解除规则。'
export const wpSplitDate = (disp) => (disp.schema === 'mw-wprime-display/3' ? disp.forward_start : disp.launch_date)
export const wpAboutText = (disp) => (disp.schema === 'mw-wprime-display/3' ? wpAboutPara3(disp.switch_record_date, disp.forward_start) : wpAboutPara(disp.switch_record_date, disp.launch_date))
// 今日页主预警组：L1、L2、L3、G2（信用，替代 L4）、L5（L5 显示缺失）
export const WP_LAMPS = [
  ['L1', 'L1 价格趋势', 'SPX 跌破 200 日均线'],
  ['L2', 'L2 恐慌', 'VIX 高于近 252 日的 80% 分位'],
  ['L3', 'L3 波动放大', '20 日波动 > 1.5 × 252 日波动'],
  ['G2', 'G2 信用（替代 L4）', '信用利差 60 日低点反弹 ≥ 0.15、20 日动量 ≥ 0.075、10 日回落 ≤ 0.15'],
  ['L5', 'L5 宽度', '目前缺失（前瞻期不使用 MMTH）'],
]
