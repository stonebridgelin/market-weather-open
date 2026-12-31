<script setup>
import { useDisplay } from '../i18n.js'
// 站上均线的家数：数字加比例条；缺失时只写"缺失"，不画条。
defineProps({ items: Array, total: null })
const { number } = useDisplay()
</script>
<template>
  <dl class="breadth"><div v-for="[label, value] in items" :key="label"><dt>{{ label }}</dt><dd>{{ number(value) }}<span v-if="Number.isFinite(value) && Number.isFinite(total)"> / {{ number(total) }}</span></dd>
    <i v-if="Number.isFinite(value) && total > 0" class="meter" aria-hidden="true"><i :style="{ width: `${100 * value / total}%` }"></i></i></div></dl>
</template>
