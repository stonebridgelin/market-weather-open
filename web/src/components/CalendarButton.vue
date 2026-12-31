<script setup>
// 日历弹层：只负责点选起止日期。手工输入仍由历史页的两个文本框处理，停用本组件不影响筛选。
import { computed, ref } from 'vue'
import { parseDate } from '@internationalized/date'
import { PopoverContent, PopoverPortal, PopoverRoot, PopoverTrigger, RangeCalendarCell, RangeCalendarCellTrigger, RangeCalendarGrid, RangeCalendarGridBody, RangeCalendarGridHead, RangeCalendarGridRow, RangeCalendarHeadCell, RangeCalendarHeader, RangeCalendarHeading, RangeCalendarNext, RangeCalendarPrev, RangeCalendarRoot } from 'reka-ui'
import Icon from './Icon.vue'
const props = defineProps({ from: String, to: String, min: String, max: String, locale: String, label: String, previous: String, next: String })
const emit = defineEmits(['change'])
const LOCALES = { en: 'en-US', fr: 'fr-FR', zh: 'zh-CN', ja: 'ja-JP' }
const open = ref(false), months = ref(2), start = ref()
const day = text => text ? parseDate(text) : undefined
const inside = text => text && text >= props.min && text <= props.max ? day(text) : undefined
const value = computed(() => ({ start: inside(props.from), end: inside(props.to) }))
function toggle(next) {
  if (next) {
    months.value = innerWidth < 760 ? 1 : 2
    start.value = (inside(props.to) || day(props.max)).set({ day: 1 }).subtract({ months: months.value - 1 })
  }
  open.value = next
}
function update(range) {
  if (!range?.start || !range?.end) return
  emit('change', range.start.toString(), range.end.toString())
  open.value = false
}
</script>
<template>
  <PopoverRoot :open="open" @update:open="toggle">
    <PopoverTrigger class="field-icon" :aria-label="label"><Icon name="calendar" /></PopoverTrigger>
    <PopoverPortal><PopoverContent class="popover calendar" :side-offset="12" align="end" :collision-padding="12" :aria-label="label">
      <RangeCalendarRoot v-slot="{ weekDays, grid }" :model-value="value" :default-placeholder="start" :min-value="day(min)" :max-value="day(max)" :locale="LOCALES[locale]" :number-of-months="months" :calendar-label="label" initial-focus @update:model-value="update">
        <RangeCalendarHeader class="cal-head"><RangeCalendarPrev class="btn icon quiet" :aria-label="previous"><Icon name="left" /></RangeCalendarPrev><RangeCalendarHeading class="cal-title" /><RangeCalendarNext class="btn icon quiet" :aria-label="next"><Icon name="right" /></RangeCalendarNext></RangeCalendarHeader>
        <div class="months"><RangeCalendarGrid v-for="month in grid" :key="month.value.toString()" class="cal-grid">
          <RangeCalendarGridHead><RangeCalendarGridRow><RangeCalendarHeadCell v-for="(d, i) in weekDays" :key="i">{{ d }}</RangeCalendarHeadCell></RangeCalendarGridRow></RangeCalendarGridHead>
          <RangeCalendarGridBody><RangeCalendarGridRow v-for="(week, i) in month.rows" :key="i"><RangeCalendarCell v-for="d in week" :key="d.toString()" :date="d"><RangeCalendarCellTrigger class="cal-day" :day="d" :month="month.value" /></RangeCalendarCell></RangeCalendarGridRow></RangeCalendarGridBody>
        </RangeCalendarGrid></div>
      </RangeCalendarRoot>
    </PopoverContent></PopoverPortal>
  </PopoverRoot>
</template>
