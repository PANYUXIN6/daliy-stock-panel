import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'node:path'

const backendHost = process.env.BACKEND_HOST || '127.0.0.1'
const proxyHost = ['0.0.0.0', '::'].includes(backendHost) ? '127.0.0.1' : backendHost
const backendPort = process.env.BACKEND_PORT || '3018'
const backendTarget = `http://${proxyHost}:${backendPort}`

// v5.2.1 calculates pointer coordinates in viewport pixels. Its chart API expects
// layout pixels, so adjust the shared mouse/touch event before any chart handles it.
function scaleLightweightChartsPointer(): Plugin {
  return {
    name: 'scale-lightweight-charts-pointer',
    enforce: 'pre',
    transform(code, id) {
      if (!/\/lightweight-charts\/dist\/lightweight-charts\.(development|production)\.mjs$/.test(id.split('?')[0])) return
      const coordinates = /localX:\s*\(?([\w$]+)\.clientX\s*-\s*([\w$]+)\.left\)?,\s*localY:\s*\(?\1\.clientY\s*-\s*\2\.top\)?/g
      if ([...code.matchAll(coordinates)].length !== 1) {
        this.error('lightweight-charts 的指针换算入口已变化，请重新核对页面缩放。')
      }
      return {
        code: "import { chartPointerPosition } from '@/lib/pageScale';\n" +
          code.replace(coordinates, '...chartPointerPosition($1.clientX - $2.left, $1.clientY - $2.top)'),
        map: null,
      }
    },
  }
}

export default defineConfig({
  plugins: [scaleLightweightChartsPointer(), react()],
  optimizeDeps: { exclude: ['lightweight-charts'] },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    host: '0.0.0.0',   // dev.sh 会用 CLI --host 覆盖
    port: 3011,
    proxy: {
      // dev 时 /api 转发到与启动脚本相同的 FastAPI 地址
      '/api': {
        target: backendTarget,
        // SSE 端点需要禁用缓冲
        configure: (proxy) => {
          proxy.on('proxyReq', (_proxyReq, req) => {
            if (req.url?.includes('/stream')) {
              _proxyReq.setHeader('Accept', 'text/event-stream')
              _proxyReq.setHeader('Cache-Control', 'no-cache')
              _proxyReq.setHeader('Connection', 'keep-alive')
            }
          })
        },
      },
      '/health': backendTarget,
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    rollupOptions: {
      output: {
        // 把重型图表库拆到独立 chunk, 避免打进主包 + 让页面按需加载。
        // 用函数形式按 node_modules 路径匹配, 比对象形式更可靠。
        manualChunks(id) {
          if (id.includes('node_modules')) {
            if (id.includes('echarts')) return 'echarts'
            if (id.includes('lightweight-charts')) return 'lightweight-charts'
          }
        },
      },
    },
  },
})
