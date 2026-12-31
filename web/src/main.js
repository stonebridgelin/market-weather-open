import { createApp } from 'vue'
import { i18n } from './i18n.js'
import './fonts.css'
import './style.css'
import App from './App.vue'

createApp(App).use(i18n).mount('#app')
document.getElementById('static-summary')?.setAttribute('hidden', '')
