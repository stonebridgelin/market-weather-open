<script setup>
import { useDisplay } from '../i18n.js'
import Icon from './Icon.vue'
defineProps({ loading: Boolean, slim: Boolean })
defineEmits(['retry'])
const { t } = useDisplay()
</script>
<template>
  <div v-if="loading" class="skeleton" role="status"><span class="sr">{{ t('loading') }}</span>
    <div class="card"><i class="bone w20"></i><i class="bone w50 tall"></i><i class="bone w35"></i><p class="muted">{{ t('loading') }}</p></div><div class="card"><i class="bone chart-bone"></i></div></div>
  <div v-else class="card state" :class="{ slim }" role="alert">
    <span class="state-mark"><Icon name="alert" /></span><p>{{ t('loadError') }}</p>
    <button type="button" class="btn primary" @click="$emit('retry')"><Icon name="retry" /> {{ t('retry') }}</button>
  </div>
</template>
