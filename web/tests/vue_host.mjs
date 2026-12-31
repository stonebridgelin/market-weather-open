// Vue 内存宿主，供路由与表单交互测试使用。
import { createRenderer } from 'vue'

class TestRoot {}

function node(tag, text = '') {
  return {
    tag, text, children: [], props: {}, listeners: {},
    focus() { this.getRootNode().activeElement = this },
    getRootNode() { return this.parent?.getRootNode() ?? this },
    addEventListener(event, listener) { this.listeners[event] = listener },
  }
}

function remove(child) {
  const parent = child.parent
  if (parent) parent.children.splice(parent.children.indexOf(child), 1)
  child.parent = null
}

const { createApp } = createRenderer({
  createElement: tag => node(tag),
  createText: value => node('#', value),
  createComment: () => node('!'),
  patchProp(element, key, _, value) { element.props[key] = value },
  setElementText(element, value) {
    for (const child of element.children) child.parent = null
    element.children = []
    element.text = value
  },
  setText(element, value) { element.text = value },
  parentNode: element => element.parent,
  nextSibling: element => element.parent?.children[element.parent.children.indexOf(element) + 1],
  insert(child, parent, anchor) {
    remove(child)
    parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, child)
    child.parent = parent
  },
  remove,
})

function modelRoot(t) {
  // Vue 的文本指令在程序清空输入时读取焦点所属的根。
  const globals = { Document: TestRoot, ShadowRoot: class {} }
  for (const [name, value] of Object.entries(globals)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { value, configurable: true })
    t.after(() => {
      if (previous) Object.defineProperty(globalThis, name, previous)
      else delete globalThis[name]
    })
  }
  return Object.assign(new TestRoot(), node('root'))
}

const walk = element => [element, ...element.children.flatMap(walk)]
const tick = () => new Promise(resolve => setImmediate(resolve))
// 组件库替身：只渲染原生标签、记录传入属性，事件由测试触发或原样转发，不含业务逻辑。
const REKA_STUB = `
import { h, inject, provide } from 'vue'
const el = (tag, stub, extra = {}) => ({ inheritAttrs: false, setup(_, { attrs, slots }) {
  return () => h(tag, { 'data-stub': stub, ...extra, ...attrs }, slots.default?.()) } })
export const SwitchRoot = { inheritAttrs: false, props: ['modelValue', 'disabled'], emits: ['update:modelValue'],
  setup(p, { attrs, slots, emit }) { return () => h('button', { ...attrs, 'data-stub': 'switch', role: 'switch', disabled: p.disabled,
    'aria-checked': String(!!p.modelValue), onClick: () => emit('update:modelValue', !p.modelValue) }, slots.default?.()) } }
export const SwitchThumb = el('span', 'thumb')
export const ToggleGroupRoot = { inheritAttrs: false, props: ['modelValue'], emits: ['update:modelValue'],
  setup(p, { attrs, slots, emit }) {
    provide('toggle', { current: () => p.modelValue, emit: value => emit('update:modelValue', value) })
    return () => h('div', { ...attrs, 'data-stub': 'toggle-group', 'data-value': p.modelValue }, slots.default?.()) } }
export const ToggleGroupItem = { inheritAttrs: false, props: ['value'], setup(p, { attrs, slots }) {
  const group = inject('toggle')
  return () => h('button', { ...attrs, 'aria-pressed': group.current() === p.value,
    onClick: () => group.emit(group.current() === p.value ? undefined : p.value) }, slots.default?.()) } }
export const SliderRoot = el('span', 'slider')
export const SliderThumb = el('span', 'slider-thumb', { role: 'slider' })
export const SelectRoot = el('div', 'select')
export const SelectTrigger = el('button', 'select-trigger', { role: 'combobox' })
export const SelectPortal = el('div', 'select-portal')
export const SelectContent = el('div', 'select-content')
export const SelectViewport = el('div', 'select-viewport')
export const SelectItem = el('div', 'option', { role: 'option' })
export const SelectItemText = el('span', 'option-text')
export const SelectItemIndicator = el('span', 'option-mark')
export const PopoverRoot = { inheritAttrs: false, props: ['open'], emits: ['update:open'], setup(p, { slots, emit }) {
  provide('popover', { open: () => p.open, toggle: () => emit('update:open', !p.open) })
  return () => slots.default?.() } }
export const PopoverTrigger = { inheritAttrs: false, setup(_, { attrs, slots }) {
  const popover = inject('popover')
  return () => h('button', { ...attrs, 'data-stub': 'popover-trigger', onClick: popover.toggle }, slots.default?.()) } }
export const PopoverPortal = { setup(_, { slots }) { return () => slots.default?.() } }
export const PopoverContent = { inheritAttrs: false, setup(_, { attrs, slots }) {
  const popover = inject('popover')
  return () => popover.open() ? h('div', { ...attrs, 'data-stub': 'popover' }, slots.default?.()) : null } }
export const RangeCalendarRoot = { inheritAttrs: false, setup(_, { attrs, slots }) {
  return () => h('div', { ...attrs, 'data-stub': 'calendar' }, slots.default?.({ weekDays: [], grid: [] })) } }
export const RangeCalendarCell = el('td', 'cell')
export const RangeCalendarCellTrigger = el('div', 'cell-trigger')
export const RangeCalendarGrid = el('table', 'grid')
export const RangeCalendarGridBody = el('tbody', 'grid-body')
export const RangeCalendarGridHead = el('thead', 'grid-head')
export const RangeCalendarGridRow = el('tr', 'grid-row')
export const RangeCalendarHeadCell = el('th', 'head-cell')
export const RangeCalendarHeader = el('div', 'cal-header')
export const RangeCalendarHeading = el('div', 'cal-heading')
export const RangeCalendarNext = el('button', 'cal-next')
export const RangeCalendarPrev = el('button', 'cal-prev')
`
function stubReka(plugin) {
  plugin.onResolve({ filter: /^reka-ui$/ }, () => ({ path: 'reka-ui', namespace: 'reka-stub' }))
  plugin.onLoad({ filter: /.*/, namespace: 'reka-stub' }, () => ({ contents: REKA_STUB, loader: 'js' }))
}

export { node, createApp, modelRoot, walk, tick, stubReka }
