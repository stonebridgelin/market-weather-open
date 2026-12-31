<script setup>
defineProps({ name: String })
const paths = {
  calendar: 'M4 7.5h12M7 3v3M13 3v3M5.5 4.5h9A1.5 1.5 0 0 1 16 6v9a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 4 15V6a1.5 1.5 0 0 1 1.5-1.5Z',
  down: 'm6 8 4 4 4-4', left: 'm12 5-5 5 5 5', right: 'm8 5 5 5-5 5', check: 'm5 10.5 3.5 3.5L15 7',
  moon: 'M16 11.8A6.5 6.5 0 0 1 8.2 4a6.5 6.5 0 1 0 7.8 7.8Z', retry: 'M15.5 8A6 6 0 1 0 16 11.5M16 4v4h-4',
  sun: 'M10 6.8a3.2 3.2 0 1 0 0 6.4 3.2 3.2 0 0 0 0-6.4ZM10 2.5v1.6M10 15.9v1.6M2.5 10h1.6M15.9 10h1.6M4.7 4.7l1.1 1.1M14.2 14.2l1.1 1.1M15.3 4.7l-1.1 1.1M5.8 14.2l-1.1 1.1',
  search: 'M9 3.5a5.5 5.5 0 1 0 0 11 5.5 5.5 0 0 0 0-11ZM13 13l3.5 3.5', close: 'm5.5 5.5 9 9M14.5 5.5l-9 9',
  alert: 'M10 6.5v4.2M10 13.6v.1M10 2.8a7.2 7.2 0 1 0 0 14.4 7.2 7.2 0 0 0 0-14.4Z',
}
</script>
<template><svg class="icon" viewBox="0 0 20 20" aria-hidden="true"><path :d="paths[name]" /></svg></template>
