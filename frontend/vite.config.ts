import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'node:path'

const backendHost = process.env.BACKEND_HOST || '127.0.0.1'
const proxyHost = ['0.0.0.0', '::'].includes(backendHost) ? '127.0.0.1' : backendHost
const backendPort = process.env.BACKEND_PORT || '3018'
const backendTarget = `http://${proxyHost}:${backendPort}`

/**
 * 为 router 与前端扩展 chunk 注入 <link rel="modulepreload">：
 * 浏览器解析 index.html 时即与 /api/auth/status 并行拉取静态脚本，
 * 严格只做网络预取、不执行模块代码，完整遵守认证边界（认证通过前不挂载业务组件、不发业务请求、不读账号偏好）。
 */
function preloadShellChunks(): Plugin {
  let base = '/'
  return {
    name: 'preload-shell-chunks',
    apply: 'build',
    configResolved(config) {
      base = config.base.endsWith('/') ? config.base : `${config.base}/`
    },
    transformIndexHtml: {
      order: 'post',
      handler(_html, ctx) {
        if (!ctx.bundle) return
        const shellFileNames = new Set<string>()
        const queue: string[] = []
        const isShellModule = (id: string) => {
          const normalized = id.replace(/\\/g, '/')
          return normalized.endsWith('/src/router.tsx')
            || /\/src\/custom\/[^/]+\/extension\.tsx$/.test(normalized)
        }
        for (const output of Object.values(ctx.bundle)) {
          if (output.type !== 'chunk' || !output.isDynamicEntry) continue
          if (output.moduleIds.some(isShellModule)) {
            queue.push(output.fileName)
          }
        }
        while (queue.length > 0) {
          const fileName = queue.pop()!
          if (shellFileNames.has(fileName)) continue
          const chunk = ctx.bundle[fileName]
          if (!chunk || chunk.type !== 'chunk') continue
          if (chunk.isEntry || chunk.name === 'echarts') continue
          shellFileNames.add(fileName)
          for (const dep of chunk.imports) {
            if (!shellFileNames.has(dep)) queue.push(dep)
          }
        }
        return [...shellFileNames].sort().map(fileName => ({
          tag: 'link',
          attrs: { rel: 'modulepreload', crossorigin: true, href: `${base}${fileName}` },
          injectTo: 'head' as const,
        }))
      },
    },
  }
}

export default defineConfig({
  plugins: [react(), preloadShellChunks()],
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
          const nmIndex = id.lastIndexOf('node_modules')
          if (nmIndex !== -1) {
            const pkgPath = id.slice(nmIndex)
            if (pkgPath.includes('echarts')) return 'echarts'
          }
        },
      },
    },
  },
})
