// 走势图配置。灯态一日一格。
import { runs } from './rows.js'
// 45° 斜纹，裁剪在矩形内。
function stripes(x, y, width, height, gap, fill) {
  const lines = []
  for (let offset = gap; offset < width + height; offset += gap) {
    const from = Math.max(0, offset - height), to = Math.min(width, offset)
    if (to > from) lines.push({ type: 'line', shape: { x1: x + from, y1: y + offset - from, x2: x + to, y2: y + offset - to }, style: { stroke: fill, lineWidth: 1 } })
  }
  return lines
}
// 底纹：连续同值合并成一段。代码 4 是不可判的斜纹，叠在同一段的灰底上。
const shade = (params, api) => {
  const band = api.size([1, 0])[0], x = api.coord([api.value(0), 0])[0] - band / 2
  const { y, height } = params.coordSys
  const width = Math.max(1.5, api.coord([api.value(1), 0])[0] + band / 2 - x)
  if (api.value(2) === 4) return { type: 'group', children: stripes(x, y, width, height, 9, api.visual('color')) }
  return { type: 'rect', shape: { x, y, width, height }, style: { fill: api.visual('color') } }
}
// 灯：一日一格，格与格之间留空，从不连成一条线。亮为整格，延续为空心格，不可判为半高格，未亮为小圆点。
// 区间太长、放不下空隙时（dense）不画未亮的日子，由页面文字说明。
const cell = dense => (params, api) => {
  const band = api.size([1, 0])[0], { y, height } = params.coordSys
  const width = dense ? Math.max(1, band) : Math.min(14, band * .76), x = api.coord([api.value(0), 0])[0]
  const fill = api.visual('color'), kind = api.value(2), r = Math.min(3, width / 2.5)
  const rect = (h, opacity = 1) => ({ type: 'rect', shape: { x: x - width / 2, y: y + (height - h) / 2, width, height: h, r: dense ? 0 : r }, style: { fill, opacity } })
  if (kind === 0) return { type: 'circle', shape: { cx: x, cy: y + height / 2, r: Math.min(2.5, band * .27) }, style: { fill } }
  // 不可判：半高的灰底加斜纹；格太窄时只用灰底。
  if (kind === 3) {
    if (width < 5) return rect(height / 2)
    return { type: 'group', children: [rect(height / 2, .28), ...stripes(x - width / 2, y + height / 4, width, height / 2, 4, fill)] }
  }
  if (kind !== 2) return rect(height)
  if (width < 5) return { type: 'group', children: [rect(height, .3), ...[y, y + height - 2].map(top => ({ type: 'rect', shape: { x: x - width / 2, y: top, width, height: 2 }, style: { fill } }))] }
  return { type: 'rect', shape: { x: x - width / 2 + .75, y: y + .75, width: width - 1.5, height: height - 1.5, r }, style: { fill: 'transparent', stroke: fill, lineWidth: 1.5 } }
}
// 前后都没有相邻价格的日期连不成线，单独画一个点。
const lone = list => list.map((value, i) => value == null || list[i - 1] != null || list[i + 1] != null ? value : { value, symbol: 'circle' })
export function buildOption({ rows, days, lanes, red, t, decimal, laneText, boundaries = [], compact = false, narrow = false, dense = false }) {
  // 手机上分界文字写成两行（名称、日期），避免长译名被裁掉。
  const tier = narrow ? 34 : 18, top = boundaries.length ? 22 + boundaries.length * tier : 14, priceHeight = compact ? 170 : 300, laneTop = top + priceHeight + 58, step = 46
  const box = { left: narrow ? 46 : 56, right: narrow ? 10 : 18 }
  const long = days.length > 130
  const item = (r, color) => ({ value: [r.from, r.to, r.code ?? 1], itemStyle: { color } })
  const shades = runs(rows.map(row => !row ? null : red(row) === 1 ? (row.w_prime === 1 ? 'strong' : 'weak') : red(row) == null || row.g2 == null ? 'missing' : null))
    .flatMap(r => r.kind === 'missing' ? [item(r, '@hatch-bg'), item({ ...r, code: 4 }, '@hatch')] : [item(r, r.kind === 'strong' ? '@shade-strong' : '@shade-weak')])
  const kindOf = (row, key) => {
    if (!row) return null
    const v = key === 'raw' ? row.w_prime : key === 'display' ? red(row) : row.g2
    return v === 0 ? 0 : v !== 1 ? 3 : key === 'display' && row.w_prime === 0 ? 2 : 1
  }
  const laneSeries = ([key, name], i) => ({ type: 'custom', name, xAxisIndex: i + 1, yAxisIndex: i + 1, renderItem: cell(dense), encode: { x: [0, 1] }, silent: true,
    data: rows.flatMap((row, i) => { const kind = kindOf(row, key); return kind == null || (dense && kind === 0) ? [] : [item({ from: i, to: i, code: kind }, kind === 0 ? '@green' : kind === 3 ? '@hatch' : key === 'g2' ? '@yellow-mark' : '@red')] }) })
  const line = source => ({ type: 'line', name: source, z: 4, connectNulls: false, symbol: 'none', showAllSymbol: true, symbolSize: 7, lineStyle: { width: 2, color: source === 'record' ? '@line' : '@line-back' }, itemStyle: { color: '@line' },
    areaStyle: { color: { type: 'linear', x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: '@area' }, { offset: 1, color: '@area-0' }] } },
    data: lone(rows.map(r => r?.source === source ? r.spx_close ?? null : null)),
    ...(source === 'record' && boundaries.length ? { markLine: { symbol: 'none', silent: true, animation: false, data: boundaries.map(([day, name], i) => ({ xAxis: day,
      lineStyle: { color: '@muted', width: 1, type: [3, 4] }, label: { formatter: narrow ? `${name}\n${day}` : `${name}  ${day}`, position: 'end', align: days.indexOf(day) > days.length / 2 ? 'right' : 'left', distance: 6 + i * tier, color: '@muted', fontSize: 12, lineHeight: 15 } })) } } : {}) })
  return {
    height: laneTop + (lanes.length - 1) * step + 26,
    option: {
      tooltip: { trigger: 'axis', renderMode: 'richText', confine: true, formatter: params => {
        // 按横轴日期查记录；只为画分界线插入的日期只写日期和分界名称。
        const day = params[0]?.axisValue, row = rows[days.indexOf(day)]
        if (!row) return [`{d|${day ?? ''}}`, ...boundaries.filter(([date]) => date === day).map(([, name]) => name)].join('\n')
        return [`{d|${row.date}}`, `${t('spx')}   ${decimal(row.spx_close)}`, ...lanes.map(([key, name]) => `${name}   ${laneText(row, key)}`)].join('\n')
      } },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      grid: [{ ...box, top, height: priceHeight }, ...lanes.map((_, i) => ({ ...box, top: laneTop + i * step, height: 18 }))],
      xAxis: [{ type: 'category', data: days, axisTick: { show: false }, axisLine: { show: false }, axisLabel: { hideOverlap: true, margin: 14, interval: Math.max(0, Math.ceil(days.length / (narrow ? 4 : 8)) - 1), alignMinLabel: 'left', formatter: v => long ? v.slice(0, 7) : v.slice(5) } },
        ...lanes.map((_, i) => ({ type: 'category', gridIndex: i + 1, data: days, show: false }))],
      yAxis: [{ type: 'value', scale: true, min: v => Math.floor((v.min - (v.max - v.min) * .12) / 100) * 100, splitNumber: compact ? 3 : 4, axisLabel: { showMinLabel: false, formatter: v => decimal(v) } },
        ...lanes.map(([, name], i) => ({ type: 'value', gridIndex: i + 1, min: 0, max: 1, name, nameLocation: 'end', nameGap: 5, nameTextStyle: { align: 'left', fontSize: 12 }, axisLabel: { show: false }, splitLine: { show: false }, axisLine: { show: false } })), { type: 'value', gridIndex: 0, min: 0, max: 1, show: false }],
      series: [{ type: 'custom', name: 'shade', yAxisIndex: lanes.length + 1, renderItem: shade, encode: { x: [0, 1] }, silent: true, z: 0, data: shades }, line('backtest'), line('record'), ...lanes.map(laneSeries)],
    },
  }
}
