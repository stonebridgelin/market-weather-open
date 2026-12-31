<script setup>
import { computed } from 'vue'
import { useDisplay } from '../i18n.js'
// 四盏组成灯的环形仪表。对读屏隐藏，同样的信息由旁边文字和灯列表给出。
const props = defineProps({ lamps: Array, lit: null, available: null, unknown: Boolean, name: String })
const { t, number } = useDisplay()
const point = (radius, degrees) => {
  const angle = (degrees - 90) * Math.PI / 180
  return `${(230 + radius * Math.cos(angle)).toFixed(2)} ${(230 + radius * Math.sin(angle)).toFixed(2)}`
}
const arc = (radius, from, to) => `M${point(radius, from)}A${radius} ${radius} 0 0 1 ${point(radius, to)}`
const ticks = Array.from({ length: 180 }, (_, i) => `M${point(192, i * 2)}L${point(192 - (i % 6 === 0 ? 10 : 5), i * 2)}`).join('')
const segments = computed(() => props.lamps.map(({ key, value }, i) => {
  const span = 360 / props.lamps.length, from = i * span + 4, to = (i + 1) * span - 4
  const [x, y] = point(213, (i + .5) * span).split(' ')
  return {
    key, x, y,
    state: value === 1 ? 'is-on' : value === 0 ? 'is-off' : 'is-un',
    path: value === 0 ? `${arc(161, from, to)}L${point(139, to)}A139 139 0 0 0 ${point(139, from)}Z` : arc(150, from, to),
  }
}))
// 缺失时不得显示 0：计数缺失、无可用灯，或结论不可判且没有亮灯。
const missing = computed(() => !Number.isFinite(props.lit) || !Number.isFinite(props.available) ||
  props.available === 0 || (props.unknown && props.lit === 0))
</script>

<template>
  <svg class="dial" viewBox="0 0 460 460" aria-hidden="true">
    <path class="dial-ticks" :d="ticks" />
    <g v-for="segment in segments" :key="segment.key" :class="segment.state" :data-lamp="segment.key">
      <path v-if="segment.state === 'is-on'" class="dial-glow" :d="segment.path" />
      <path class="dial-arc" :d="segment.path" />
      <text class="dial-key" :x="segment.x" :y="segment.y" text-anchor="middle" dominant-baseline="middle">{{ segment.key }}</text>
    </g>
    <circle class="dial-ring" cx="230" cy="230" r="122" />
    <text class="dial-name" x="230" y="172" text-anchor="middle">{{ name }}</text>
    <text v-if="missing" class="dial-missing" x="230" y="246" text-anchor="middle">{{ t('missing') }}</text>
    <text v-else class="dial-count" x="230" y="256" text-anchor="middle">{{ number(lit) }}<tspan class="dial-of" dx="8">/{{ number(available) }}</tspan></text>
  </svg>
</template>
