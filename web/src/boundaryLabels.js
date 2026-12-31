// 分界线文字按实际文字宽度限位：完整落在画布内，写在绘图区上方，放不下时在词间多换一行。
const LINE = 15, EDGE = 2

function measurer(font) {
  const context = globalThis.document?.createElement?.('canvas')?.getContext?.('2d')
  if (context) context.font = `12px ${font || 'sans-serif'}`
  // 没有画布时按字宽估算：中日文一字 12 像素，其余 7 像素。
  return text => context ? context.measureText(text).width
    : [...text].reduce((sum, c) => sum + (c.codePointAt(0) > 0x2e7f ? 12 : 7), 0)
}

function wrap(text, width, measure) {
  if (measure(text) <= width) return [text]
  const lines = []
  for (const word of text.split(' ')) {
    const next = lines.length ? `${lines.at(-1)} ${word}` : word
    if (lines.length && measure(next) <= width) lines[lines.length - 1] = next
    else lines.push(word)
  }
  return lines
}

// 返回 { option, extra }：extra 是因为多换行而需要增加的图高。
export function fitBoundaries(option, width, font, measure = measurer(font)) {
  const source = option.series.find(series => series.markLine)
  if (!source) return { option, extra: 0 }
  const days = option.xAxis[0].data, { left, right, top } = option.grid[0]
  const usable = width - 2 * EDGE
  let distance = 6, before = 0
  const data = source.markLine.data.map(entry => {
    const text = entry.label.formatter.split('\n').flatMap(part => wrap(part, usable, measure))
    const size = Math.max(...text.map(measure))
    const x = left + (days.indexOf(entry.xAxis) + .5) / days.length * (width - left - right)
    const align = x + size <= width - EDGE ? 'left' : x - size >= EDGE ? 'right' : 'left'
    const dx = align === 'left' && x + size > width - EDGE ? width - EDGE - size - x : 0
    const label = { ...entry.label, formatter: text.join('\n'), align, offset: [dx, 0], distance }
    distance += text.length * LINE + (text.length > 1 ? 4 : 3)
    before += entry.label.formatter.includes("\n") ? 34 : 18
    return { ...entry, label }
  })
  const extra = Math.max(0, distance - 6 - before)
  return {
    extra,
    option: { ...option,
      grid: option.grid.map(grid => ({ ...grid, top: grid.top + extra })),
      series: option.series.map(series => series === source ? { ...series, markLine: { ...series.markLine, data } } : series),
    },
  }
}
