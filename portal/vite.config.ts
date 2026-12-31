import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 客户门户是与内网完全独立的构建产物——不共享内网的路由表、角色名与接口路径，
// 隔离区资源文件里不能打包进任何内网信息。
export default defineConfig({
  plugins: [react()],
  // 开发时 /api 转给本机的 Python 后端（默认 8290 端口）；要连别处的后端就设 API_TARGET，PORT 改门户自己的端口
  server: {
    port: Number(process.env.PORT ?? 5174),
    proxy: { '/api': { target: process.env.API_TARGET ?? 'http://127.0.0.1:8290', changeOrigin: true } },
  },
})
