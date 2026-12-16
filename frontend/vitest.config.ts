import { defineConfig } from 'vitest/config'
import vue from '@vitejs/plugin-vue'

// 测试配置独立于 vite.config.ts：jsdom 环境（createThrottled 依赖 window.setTimeout，
// api.ts 依赖 document.cookie / location）
export default defineConfig({
  plugins: [vue()],
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.ts'],
  },
})
