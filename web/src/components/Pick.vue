<script setup>
// 下拉选择：Reka UI 提供键盘、读屏和触控，外观全部在 style.css。
import { computed } from 'vue'
import { SelectContent, SelectItem, SelectItemIndicator, SelectItemText, SelectPortal, SelectRoot, SelectTrigger, SelectViewport } from 'reka-ui'
import Icon from './Icon.vue'
const props = defineProps({ label: String, value: String, items: Array, quiet: Boolean, langs: Boolean })
defineEmits(['pick'])
const current = computed(() => props.items.find(([key]) => key === props.value)?.[1])
</script>
<template>
  <SelectRoot :model-value="value" @update:model-value="$emit('pick', $event)">
    <SelectTrigger class="btn pick" :class="{ quiet }" :aria-label="`${label}: ${current}`"><span v-if="!quiet" class="field-name">{{ label }}</span><span class="pick-value">{{ current }}</span><Icon name="down" /></SelectTrigger>
    <SelectPortal><SelectContent class="popover" position="popper" :side-offset="8" :align="quiet ? 'end' : 'start'" :collision-padding="12"><SelectViewport>
      <SelectItem v-for="[key, name] in items" :key="key" class="option" :value="key" :lang="langs ? key : undefined"><SelectItemText>{{ name }}</SelectItemText><SelectItemIndicator><Icon name="check" /></SelectItemIndicator></SelectItem>
    </SelectViewport></SelectContent></SelectPortal>
  </SelectRoot>
</template>
