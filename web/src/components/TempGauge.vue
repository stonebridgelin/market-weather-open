<script setup>
// −4 到 +4 小刻度条加数字；颜色由表格按共用色阶传入。
const props = defineProps({ score: Number, text: String, color: String })
const steps = [-4, -3, -2, -1, 0, 1, 2, 3, 4]
const lit = step => props.score > 0 ? step > 0 && step <= props.score : props.score < 0 && step < 0 && step >= props.score
</script>

<template>
  <span class="gauge"><svg viewBox="-0.5 0 82 16" aria-hidden="true">
    <template v-for="step in steps" :key="step">
      <rect v-if="step === 0" class="gauge-zero" x="39" y="0" width="2" height="16" :style="score === 0 ? { fill: color } : undefined" />
      <rect v-else class="gauge-cell" :class="{ lit: lit(step) }" :x="(step + 4) * 9" y="3" width="8" height="10" :style="lit(step) ? { fill: color } : undefined" />
    </template>
  </svg><b>{{ text }}</b></span>
</template>
