<script setup>
import { computed } from 'vue'
import { useDisplay } from '../i18n.js'
// 灯态：符号和文字始终同时出现；缺失不显示为绿色或 0。
const props = defineProps({ value: null, yellow: Boolean, held: Boolean, text: String })
const { flag } = useDisplay()
const state = computed(() => props.value === 1 ? (props.yellow ? 'is-warn' : 'is-on') : props.value === 0 ? 'is-off' : 'is-un')
const glyph = computed(() => props.value === 1 ? (props.yellow ? '◆' : props.held ? '◉' : '●') : props.value === 0 ? '○' : '◇')
</script>

<template><span class="lamp" :class="state"><span class="g" aria-hidden="true">{{ glyph }}</span> {{ text ?? flag(value) }}</span></template>
