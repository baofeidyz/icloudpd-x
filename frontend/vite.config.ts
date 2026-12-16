import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 开发时代理 /api 与 /health 到本地后端；生产由后端服务静态资源
export default defineConfig({
  plugins: [vue()],
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:8090',
      '/health': 'http://127.0.0.1:8090',
    },
  },
  build: {
    outDir: 'dist',
  },
})
