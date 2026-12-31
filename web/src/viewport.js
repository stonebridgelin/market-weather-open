// 窗口宽度，供图表决定手机版式和逐日灯格的疏密；转屏或改变窗口时更新。
import { computed, ref } from 'vue'
const width = ref(globalThis.innerWidth || 1240)
globalThis.addEventListener?.('resize', () => { width.value = globalThis.innerWidth })
export const narrow = computed(() => width.value < 700)
// 一屏最多能逐日分开画多少天：绘图区约为内容宽减 150 像素，每日至少 2.5 像素。
export const dayLimit = computed(() => Math.floor((Math.min(width.value, 1240) - (narrow.value ? 150 : 215)) / 2.5))

// 整体平移的拖柄：窄屏，或主要用手指操作的设备（横屏手机、平板）。
const coarse = globalThis.matchMedia?.('(pointer: coarse)')
export const touch = ref(coarse?.matches ?? false)
coarse?.addEventListener?.('change', event => { touch.value = event.matches })
