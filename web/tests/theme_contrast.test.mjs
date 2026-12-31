import test from 'node:test'
import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'

const read = path => readFileSync(new URL(path, import.meta.url), 'utf8')
const css = read('../src/style.css')
// 变量块里没有嵌套花括号：取到本块的第一个 "}"，避免浅色块把深色块一并吞入。
const blocks = { light: /:root \{([^}]*)\}/.exec(css)[1], dark: /:root\[data-theme='dark'\] \{([^}]*)\}/.exec(css)[1] }
const themes = Object.fromEntries(Object.entries(blocks).map(([name, block]) =>
  [name, Object.fromEntries([...block.matchAll(/--([\w-]+):\s*(#[0-9a-f]{6}|rgba\([^;]+\));/gi)].map(([, key, value]) => [key, value]))]))

function rgba(value) {
  if (value.startsWith('#')) return [...value.slice(1).matchAll(/../g)].map(([pair]) => parseInt(pair, 16)).concat(1)
  return value.slice(5, -1).split(',').map(Number)
}
function composite(foreground, background) {
  const [r, g, b, alpha] = rgba(foreground)
  return [r, g, b].map((channel, i) => alpha * channel + (1 - alpha) * background[i])
}
function luminance(rgb) {
  const linear = rgb.map(channel => {
    const s = channel / 255
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]
}
const ratio = (a, b) => (Math.max(luminance(a), luminance(b)) + 0.05) / (Math.min(luminance(a), luminance(b)) + 0.05)

// [说明, 前景, 底色, 底色之下的表面]。底色为半透明时叠在表面上。
const textPairs = [
  ...['ink', 'muted', 'accent'].flatMap(fg => ['background', 'surface', 'inset', 'raised'].map(bg => [`${fg} / ${bg}`, fg, bg])),
  ['主按钮文字', 'on-accent', 'accent'], ['主按钮悬停文字', 'on-accent', 'accent-hover'],
  ['下拉高亮项', 'ink', 'accent-bg', 'raised'], ['下拉高亮且选中项', 'accent', 'accent-bg', 'raised'],
  ['日历端点', 'on-accent', 'accent'], ['日历中间日期', 'ink', 'accent-bg', 'raised'],
  ['红灯文字', 'red', 'surface'], ['绿灯文字', 'green', 'surface'], ['黄灯文字', 'yellow', 'surface'],
  ['红灯文字 / 行悬停', 'red', 'raised'], ['绿灯文字 / 行悬停', 'green', 'raised'], ['黄灯文字 / 行悬停', 'yellow', 'raised'],
  ['绿字 / red-bg', 'green', 'red-bg', 'surface'], ['黄字 / red-bg', 'yellow', 'red-bg', 'surface'], ['红字 / red-bg', 'red', 'red-bg', 'surface'],
  ['原始红灯徽章', 'surface', 'red'], ['延续期红灯徽章', 'red', 'red-bg', 'surface'], ['黄灯徽章', 'yellow', 'yellow-bg', 'surface'],
  ['不可判徽章', 'muted', 'inset'], ['解除确认', 'accent', 'accent-bg', 'surface'], ['趋势 R 徽章', 'trend-ink', 'trend-bg', 'surface'],
]
// 图形：图表画在卡片上。价格线、记录条、不可判纹理、分界线、开关、焦点框、标志。
const graphicPairs = [
  ['价格线', 'line', 'surface'], ['回测价格线', 'line-back', 'surface'], ['亮记录条与延续期描边', 'red', 'surface'],
  ['灭记录点', 'green', 'surface'], ['黄色条', 'yellow-mark', 'surface'], ['不可判纹理', 'hatch', 'surface'], ['分界线', 'muted', 'surface'],
  ['价格线对触发底纹', 'line', 'shade-strong'], ['价格线对延续底纹', 'line', 'shade-weak'],
  ['回测线对触发底纹', 'line-back', 'shade-strong'], ['回测线对延续底纹', 'line-back', 'shade-weak'], ['行业温度线', 'temp', 'surface'],
  ['开关滑块对关闭底', 'raised', 'hatch'], ['开关滑块对开启底', 'raised', 'accent'], ['开关关闭底对卡片', 'hatch', 'surface'], ['开关开启底对卡片', 'accent', 'surface'],
  ['焦点框对页面', 'focus', 'background'], ['焦点框对卡片', 'focus', 'surface'], ['焦点框对内嵌', 'focus', 'inset'], ['焦点框对按钮', 'focus', 'raised'],
  ['标志对页头', 'accent', 'background'],
]

for (const [name, vars] of Object.entries(themes)) {
  for (const [kind, pairs, floor] of [['文字', textPairs, 4.5], ['图形', graphicPairs, 3]]) {
    test(`${name} 主题${kind}对比度不低于 ${floor}:1`, t => {
      for (const [label, foreground, background, surface = 'background'] of pairs) {
        assert.ok(vars[foreground] && vars[background] && vars[surface], label)
        const under = composite(vars[background], composite(vars[surface], rgba(vars.background)).concat(1))
        const value = ratio(composite(vars[foreground], under), under)
        t.diagnostic(`${label} | ${value.toFixed(2)}:1`)
        assert.ok(value >= floor, `${label} ${value.toFixed(2)}`)
      }
    })
  }
}

test('两套主题的变量块各自独立', () => {
  assert.notEqual(themes.light.background, themes.dark.background)
  assert.notEqual(themes.light.ink, themes.dark.ink)
})

test('两套主题变量齐全，颜色只写在主题变量里', () => {
  const colorKeys = vars => Object.keys(vars).sort()
  assert.deepEqual(colorKeys(themes.dark), colorKeys(themes.light))
  const rest = css.replace(blocks.light, '').replace(blocks.dark, '').replace(/\/\*[\s\S]*?\*\//g, '')
  assert.doesNotMatch(rest, /#[0-9a-f]{3,8}\b|rgba?\(|hsla?\(/i)
  assert.doesNotMatch(rest, /(?:^|[;{]\s*)(?:color|background|fill|stroke|border-color):\s*(?:white|black|red|green|yellow|gr[ae]y)\b/im)
  assert.match(blocks.light, /color-scheme:\s*light;/)
  assert.match(blocks.dark, /color-scheme:\s*dark;/)
  assert.doesNotMatch(css, /prefers-color-scheme|animation-name|@keyframes/)
  assert.match(css, /prefers-reduced-motion:\s*reduce[\s\S]*animation:\s*none\s*!important;\s*transition:\s*none\s*!important/)
  for (const vars of Object.values(themes)) assert.notEqual(vars.background, '#ffffff')
})

test('页面与组件没有写死的颜色，趋势 R 徽章不引用红黄变量', () => {
  for (const dir of ['pages', 'components']) {
    for (const file of readdirSync(new URL(`../src/${dir}`, import.meta.url)).filter(f => f.endsWith('.vue'))) {
      assert.doesNotMatch(read(`../src/${dir}/${file}`), /['"(:\s]#[0-9a-f]{6}\b|rgba?\(/i, file)
    }
  }
  const badge = /\.trend-r-badge \{[^}]*\}/.exec(css)[0]
  assert.doesNotMatch(badge, /--(red|yellow|shade|row-on)/)
})

test('灯态、仪表、记录条、小条没有过渡和动画；按钮类过渡不超过 0.2 秒', () => {
  const rules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(([, selector, body]) => [selector.trim(), body])
  for (const [selector, body] of rules) {
    if (/\.(lamp|lamps|g|is-on|is-off|is-un|is-warn|dial[\w-]*|trail[\w-]*|signal[\w-]*|sw|legend|strong|weak|miss|chart[\w-]*)\b/.test(selector)) {
      assert.doesNotMatch(body, /(?:transition|animation)(?:-[a-z]+)?:(?!\s*none)/, selector)
    }
    for (const [, value] of body.matchAll(/(?<![\w-])transition:\s*([^;}]+)/g)) {
      for (const [, amount, unit] of value.matchAll(/(\d*\.?\d+)(ms|s)\b/g)) assert.ok(Number(amount) / (unit === 'ms' ? 1000 : 1) <= .2, `${selector} ${value}`)
    }
  }
})

test('系统要求减弱动效时关闭动画与过渡', () => {
  assert.match(css, /prefers-reduced-motion:\s*reduce[\s\S]*animation:\s*none/)
})

test('灯态类名与颜色变量一一对应', () => {
  for (const [name, variable] of [['is-on', 'red'], ['is-off', 'green'], ['is-un', 'muted'], ['is-warn', 'yellow']]) {
    assert.match(css, new RegExp(`\\.${name} \\{ color: var\\(--${variable}\\); \\}`))
  }
})

test('M21 触控高度、固定列、表头与红行层次', () => {
  const touch = /@media \(max-width: 760px\) \{([\s\S]*?)\n\}/.exec(css)[1]
  assert.match(css, /@media \(max-width: 1020px\)[\s\S]*?\.nav \{ grid-column: 1 \/ -1; grid-row: 2; flex-wrap: wrap;/)
  assert.match(touch, /\.btn, \.nav a, \.segments button, \.toggle, \.field, \.sort, \.text-button \{ min-height: 44px; \}/)
  assert.match(touch, /\.pick\.quiet \{ min-height: 44px; \}/)
  // 表内排序与详情按钮：桌面不低于 36px，760px 以下不低于 44px。
  assert.match(css, /\.sort \{[^}]*min-height: 36px/)
  assert.match(css, /\.text-button \{[^}]*min-height: 36px/)
  assert.match(touch, /\.field input, \.field\.search input \{ font-size: 16px; height: 44px; \}/)
  assert.match(touch, /\.option, [^{]+\{ min-height: 44px; \}/)
  assert.match(css, /th\[scope=row\], thead \.identifier \{ position: sticky; left: 0; z-index: 1; background: var\(--surface\); \}/)
  assert.match(css, /thead th \{[^}]*position: sticky; top: 0; z-index: 2/)
  assert.match(css, /thead th \{ overflow-wrap: normal; word-break: normal;/)
  assert.match(css, /thead \.identifier \{ z-index: 3/)
  assert.match(css, /\.red-row th\[scope=row\]::before \{[^}]*background: var\(--red\)/)
  assert.match(css, /:is\(a, button, input, select, summary, \[role=option\]\):focus-visible \{ outline: 2px solid var\(--focus\)/)
})
