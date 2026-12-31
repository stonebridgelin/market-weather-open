<script setup>
import { computed, onBeforeUnmount, watch } from 'vue'
import { runs } from '../rows.js'
import { MIN_SPAN, moveEnd, moveStart, shiftRange } from '../range.js'
import { narrow, touch } from '../viewport.js'
import { SliderRoot, SliderThumb } from 'reka-ui'
// 全程滑块：两端用 Reka UI，整体平移自写；三者都可聚焦，支持指针与键盘。
const props = defineProps({ days: Array, values: Array, red: Array, lo: Number, hi: Number,
  startLabel: String, endLabel: String, label: String })
const emit = defineEmits(['change', 'begin', 'abort'])
const length = computed(() => props.days.length)
const at = index => `${100 * index / length.value}%`
const line = computed(() => {
  const known = props.values.filter(Number.isFinite)
  const min = Math.min(...known), max = Math.max(...known)
  let path = '', drawing = false
  props.values.forEach((value, i) => {
    if (!Number.isFinite(value)) { drawing = false; return }
    path += `${drawing ? 'L' : 'M'}${i + 0.5} ${(90 - 80 * (value - min) / (max - min || 1)).toFixed(2)}`
    drawing = true
  })
  return path
})
const area = computed(() => line.value ? `${line.value}L${length.value} 100L0 100Z` : '')
const shades = computed(() => runs(props.red.map(on => on ? 1 : null)))
// 空区间时没有选区；一两日的短区间按至少 3 日处理，否则两端无法再拉开。
const usable = computed(() => length.value >= MIN_SPAN && props.hi >= props.lo)
const view = computed(() => {
  if (!usable.value) return [0, 0]
  const hi = Math.min(length.value - 1, Math.max(props.hi, props.lo + MIN_SPAN - 1))
  return [Math.min(props.lo, hi - MIN_SPAN + 1), hi]
})
// 一次拖动从按下到松开。按滑轨时组件库会立刻改值，所以两端在捕获阶段先记下原文；被系统中断时由页面恢复拖动前的两个日期框原文。
let drag = null
// 已经中断、手指可能还没抬起的指针：组件库仍握着它时会照常改值，它再次按下之前一律拦下。
const dead = new Set()
const ENDS = ['pointerup', 'pointercancel']
function release() {
  drag = null
  for (const type of ENDS) globalThis.removeEventListener?.(type, abort)
}
function interrupt() {
  dead.add(drag.id)
  release()
  emit('abort')
}
// 取消、失去捕获、在组件外结束都走这里。正常松开时 finish 已先释放，随后的通知不起作用。
function abort(event) {
  if (drag?.id === event.pointerId) interrupt()
}
onBeforeUnmount(release)
// 已有拖动时，其他手指不得开始新拖动、改区间或覆盖快照；组件库自己的处理也一并拦下。
function other(event) {
  if (!dead.has(event.pointerId) && (!drag || event.pointerId === drag.id)) return false
  event.stopImmediatePropagation?.()
  event.preventDefault?.()
  return true
}
function begin(event) {
  if (!usable.value || event.button > 0) return
  drag = { id: event.pointerId }
  for (const type of ENDS) globalThis.addEventListener?.(type, abort)
  emit('begin')
}
// 指针拖动两端时位置自己换算：组件库的默认行为是越过另一端后两端互换，这里要求保持至少 3 日、不换端。
function press(event) {
  dead.delete(event.pointerId)
  if (other(event)) return
  begin(event)
  if (!drag || !Number.isFinite(event.clientX)) return
  const root = event.currentTarget
  const thumbs = [...root.querySelectorAll('[role=slider]')]
  const rect = root.getBoundingClientRect()
  const grabbed = thumbs.indexOf(event.target.closest('[role=slider]'))
  const value = position(event, rect), [lo, hi] = view.value
  // 两个手柄叠在一起时，按首次移动方向决定拖哪一端。
  const boxes = thumbs.map(x => x.getBoundingClientRect())
  const stacked = grabbed >= 0 && Math.abs(boxes[1].x - boxes[0].x) < boxes[0].width
  const side = stacked ? null : grabbed >= 0 ? grabbed : Math.abs(value - hi) < Math.abs(value - lo) ? 1 : 0
  Object.assign(drag, { side, rect, thumbs, thumb: thumbs[side ?? grabbed], x: event.clientX })
  if (grabbed < 0) stretch(event)
}
const position = (event, rect) => Math.round((event.clientX - rect.left) / rect.width * (length.value - 1))
function stretch(event) {
  if (other(event) || drag?.id !== event.pointerId || drag.side === undefined) return
  if (drag.side === null) {
    if (event.clientX === drag.x) return
    drag.side = event.clientX < drag.x ? 0 : 1
    drag.thumb = drag.thumbs[drag.side]
  }
  const move = drag.side ? moveEnd : moveStart
  emit('change', ...move(...view.value, position(event, drag.rect), length.value))
}
// 指针拖动期间组件库发出的值一律不用。
function slide(values) { if (drag?.side === undefined && !drag?.range) emit('change', ...values) }
function finish(event) {
  if (drag?.id !== event.pointerId) return
  drag.thumb?.focus()
  release()
}
const grip = computed(() => narrow.value || touch.value)
// 拖动中转屏会换掉平移按钮，收不到松开事件；数据条数改变后记下的下标和每日宽度都已过期。两种都按中断处理。
watch([grip, length], () => { if (drag) interrupt() })
// 整体平移：组件库的滑块只有两端，中间这一块自己处理。
function grab(event) {
  dead.delete(event.pointerId)
  if (other(event) || !usable.value || event.button > 0) return
  const element = event.currentTarget
  element.focus?.()
  element.setPointerCapture?.(event.pointerId)
  begin(event)
  Object.assign(drag, { x: event.clientX, range: view.value, step: element.parentNode.getBoundingClientRect().width / length.value })
}
function drift(event) {
  if (drag?.id !== event.pointerId || !drag.range) return
  emit('change', ...shiftRange(...drag.range, Math.round((event.clientX - drag.x) / drag.step), length.value))
}
const KEYS = { ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1, PageDown: -21, PageUp: 21, Home: -Infinity, End: Infinity }
function key(event) {
  const delta = KEYS[event.key]
  if (!delta || !usable.value) return
  event.preventDefault()
  emit('change', ...shiftRange(...view.value, delta, length.value))
}
// 两端的键盘移动自己算：组件库的 Home、End 会改到另一端，也不守最少 3 日。
function thumbKey(event, move) {
  const delta = KEYS[event.key]
  if (!delta) return
  event.preventDefault()
  event.stopPropagation()
  const [lo, hi] = view.value
  emit('change', ...move(lo, hi, (move === moveStart ? lo : hi) + delta, length.value))
}
</script>

<template>
  <div class="navi" :class="{ slim: grip }">
    <svg class="navi-line" :viewBox="`0 0 ${length} 100`" preserveAspectRatio="none" aria-hidden="true">
      <rect v-for="r in shades" :key="r.from" class="navi-shade" :x="r.from" y="0" :width="r.to - r.from + 1" height="100" />
      <path class="navi-area" :d="area" />
      <path :d="line" />
    </svg>
    <template v-if="usable">
      <i class="navi-dim" :style="{ left: 0, width: at(view[0]) }"></i><i class="navi-dim" :style="{ left: at(view[1] + 1), right: 0 }"></i>
      <SliderRoot class="slider" :model-value="view" :min="0" :max="length - 1" :min-steps-between-thumbs="MIN_SPAN - 1" thumb-alignment="overflow"
        @pointerdown.capture="press" @pointermove.capture="stretch" @pointerup="finish" @pointercancel="abort" @lostpointercapture="abort" @update:model-value="slide">
        <SliderThumb class="navi-handle" @keydown.capture="thumbKey($event, moveStart)" :aria-label="startLabel" :aria-valuetext="days[view[0]]" /><SliderThumb class="navi-handle" @keydown.capture="thumbKey($event, moveEnd)" :aria-label="endLabel" :aria-valuetext="days[view[1]]" />
      </SliderRoot>
      <i v-if="grip" class="navi-window still" :style="{ left: at(view[0]), width: at(view[1] - view[0] + 1) }"></i>
      <button type="button" role="slider" :class="grip ? 'navi-grip' : 'navi-window grab'" :style="grip ? { left: `clamp(22px, ${at((view[0] + view[1] + 1) / 2)}, calc(100% - 22px))` } : { left: at(view[0]), width: at(view[1] - view[0] + 1) }" :aria-label="label" aria-valuemin="0" :aria-valuemax="length - 1" :aria-valuenow="view[0]" :aria-valuetext="`${days[view[0]]} – ${days[view[1]]}`"
        @pointerdown="grab" @pointermove="drift" @pointerup="finish" @pointercancel="abort" @lostpointercapture="abort" @keydown="key"></button>
    </template>
  </div>
</template>
