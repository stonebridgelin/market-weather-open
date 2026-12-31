// 图表库体积大，今日页先出结论再加载图。
import { defineAsyncComponent, h } from 'vue'
export default defineAsyncComponent({ loader: () => import('./TrendChart.vue'), loadingComponent: { props: ['height'], render() { return h('div', { class: 'bone', style: { height: this.height + 'px' } }) } }, delay: 0 })
