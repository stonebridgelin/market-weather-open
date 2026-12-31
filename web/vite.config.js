import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// GitHub Pages 项目子路径；构建产物交给 web_build/build.py 发布（index.html 中的 <!--STATIC_SUMMARY--> 由生成器填写）
export default defineConfig({
  base: '/market-weather-web/',
  plugins: [{
    name: 'normalize-entry-html',
    // 仓库的源码入口按 CRLF 检出，发布产物统一使用 LF。
    transformIndexHtml: { order: 'pre', handler: html => html.replace(/\r\n/g, '\n') },
  }, vue()],
  build: {
    outDir: 'dist', assetsDir: 'assets', emptyOutDir: true, sourcemap: false,
  },
})
