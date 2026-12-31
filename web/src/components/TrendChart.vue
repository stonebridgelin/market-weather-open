<script setup>
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { init, use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { LineChart, BarChart, CustomChart } from 'echarts/charts'
import { AxisPointerComponent, GridComponent, MarkLineComponent, TooltipComponent } from 'echarts/components'
import { resolveColors, theme } from '../theme.js'

use([CanvasRenderer, LineChart, BarChart, CustomChart, AxisPointerComponent, GridComponent, MarkLineComponent, TooltipComponent])
const props = defineProps({ option: Object, label: String, height: Number, selectable: Boolean, fit: Function })
const emit = defineEmits(['range', 'reset'])
const host = ref(null)
const brush = ref(null)
const extra = ref(0)
let chart, observer, drag = null, shown = null
function colors() {
  const style = getComputedStyle(host.value)
  return name => style.getPropertyValue(`--${name}`).trim()
}
function chartTheme() {
  const color = colors()
  const fontFamily = color('sans')
  const axis = {
    axisLabel: { color: color('muted'), fontFamily },
    axisLine: { lineStyle: { color: color('tick') } }, axisPointer: { lineStyle: { color: color('tick'), type: 'solid' } },
    axisTick: { lineStyle: { color: color('tick') } },
    splitLine: { lineStyle: { color: color('rule') } },
    nameTextStyle: { color: color('muted'), fontFamily },
  }
  return {
    backgroundColor: 'transparent',
    textStyle: { color: color('muted'), fontFamily },
    categoryAxis: axis,
    valueAxis: axis,
    tooltip: {
      backgroundColor: color('raised'), borderWidth: 0, padding: [12, 16], borderRadius: 10, shadowColor: color('shadow'), shadowBlur: 24, shadowOffsetY: 8,
      textStyle: { color: color('ink'), fontFamily, fontSize: 13, lineHeight: 22, rich: { d: { color: color('muted'), fontSize: 12, lineHeight: 20 } } },
    },
  }
}
function draw() {
  if (!chart) return
  const color = colors()
  // 分界文字按实际图宽限位，可能比原来多占几行。
  const width = host.value.clientWidth
  const fitted = props.fit && width > 0 ? props.fit(props.option, width, color('sans')) : { option: props.option, extra: 0 }
  shown = fitted.option
  if (extra.value !== fitted.extra) {
    extra.value = fitted.extra
    nextTick(() => chart?.resize())
  }
  chart.setOption({ ...resolveColors(shown, color), animation: false }, { notMerge: true })
}
function create() {
  chart = init(host.value, chartTheme())
  draw()
}
watch(() => props.option, draw)
// 坐标轴、提示框的样式在初始化时应用，换主题须重建实例。
watch(theme, () => {
  chart?.dispose()
  create()
})

// 指针位置 → 图上类目下标；拖到绘图区外按首末处理。
function place(clientX) {
  const x = clientX - host.value.getBoundingClientRect().left
  const axis = Array.isArray(props.option.xAxis) ? props.option.xAxis[0] : props.option.xAxis
  const index = chart.convertFromPixel({ xAxisIndex: 0 }, x)
  return { x, index: Math.max(0, Math.min(axis.data.length - 1, Math.round(index))) }
}
function down(event) {
  if (!props.selectable || drag || event.button > 0) return
  event.currentTarget.setPointerCapture?.(event.pointerId)
  drag = { id: event.pointerId, ...place(event.clientX) }
}
// 拖选框只画在绘图区内，不越过图的左右边界。
function edge(x) {
  const { left = 0, right = 0 } = [props.option.grid].flat()[0]
  return Math.max(left, Math.min(host.value.getBoundingClientRect().width - right, x))
}
function move(event) {
  if (!drag || event.pointerId !== drag.id) return
  const { x } = place(event.clientX)
  const [from, to] = [edge(Math.min(x, drag.x)), edge(Math.max(x, drag.x))]
  const grid = [(shown ?? props.option).grid].flat()[0] ?? {}
  brush.value = Math.abs(x - drag.x) > 5 ? { left: `${from}px`, width: `${to - from}px`, top: `${grid.top}px`, height: `${grid.height}px` } : null
}
function up(event) {
  if (!drag || event.pointerId !== drag.id) return
  const end = place(event.clientX)
  const start = drag
  cancel()
  if (Math.abs(end.x - start.x) > 5) emit('range', Math.min(start.index, end.index), Math.max(start.index, end.index))
}
function cancel() {
  drag = null
  brush.value = null
}
function reset() {
  if (props.selectable) emit('reset')
}

onMounted(() => {
  create()
  observer = new ResizeObserver(() => {
    if (!(host.value?.clientWidth > 0)) return
    chart.resize()
    if (props.fit) draw()
  })
  observer.observe(host.value)
})
onBeforeUnmount(() => {
  observer?.disconnect()
  chart?.dispose()
})
</script>

<template>
  <div class="chart-wrap" :class="{ selectable }" @pointerdown="down" @pointermove="move" @pointerup="up" @pointercancel="cancel" @dblclick="reset">
    <div ref="host" class="chart" :style="height ? { height: height + extra + 'px' } : undefined" role="img" :aria-label="label"></div>
    <div v-if="brush" class="brush" :style="brush"></div>
  </div>
</template>
