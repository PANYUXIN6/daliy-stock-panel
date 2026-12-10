import { useCurrentUser } from '@/lib/auth'
/**
 * AI 助手宿主 — 挂载于 layout.navigation.extra 插槽(全站常驻渲染点),
 * 但不在侧栏菜单里渲染任何入口。聚合三件套:
 * ① 可拖动悬浮球(位置持久化); ② 左上角 AI 配置徽标右侧的打开入口
 * (DOM 锚定); ③ 从页面右缘滑入的非模态面板。
 * 另负责全局快捷键 ⌘K/Ctrl+K 与 Esc、按当前路由上报页面上下文。
 */
import { useEffect } from 'react'
import type { EveningReportStatus } from '@/lib/api'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import type { FrontendSlotContextMap } from '@/extensions/types'
import { QK } from '@/lib/queryKeys'
import { closeAssistant, setPageContext, subscribeToolSuccess, toggleAssistant, useAssistantSelector } from './store'
import { AssistantFloatingButton } from './ui/AssistantFloatingButton'
import { AiConfigEntry } from './ui/AiConfigEntry'
import { AssistantDrawer } from './ui/AssistantDrawer'

// 插槽注册表把组件 props 定为所有插槽上下文的联合类型(保守契约);
// 本组件只在 layout.navigation.extra 渲染, 在此收窄到该插槽的上下文。
type NavigationContext = FrontendSlotContextMap['layout.navigation.extra']
type AnySlotContext = FrontendSlotContextMap[keyof FrontendSlotContextMap]

// 与核心侧栏导航文案保持一致的轻量映射(仅用于上下文提示, 展示不走这里)。
const PAGE_LABELS: Record<string, string> = {
  '/': '看板',
  '/evening-report': '每日晚报',
  '/evening-report/history': '晚报历史',
  '/evening-report/overview': '晚报回测',
  '/sector-review': '板块复盘',
  '/etf-flow': 'ETF资金看板',
  '/paper': '模拟盘',
  '/dev': '开发工具',
  '/watchlist': '自选',
  '/screener': '策略',
  '/stock-analysis': '个股分析',
  '/limit-ladder': '连板梯队',
  '/concept-analysis': '概念分析',
  '/industry-analysis': '行业分析',
  '/financials': '财务分析',
  '/monitor': '监控中心',
  '/regime': '市场环境',
  '/abnormal': '异动监控',
  '/lots': '持仓提醒',
  '/signals': '信号库',
  '/review': '复盘',
  '/indices': '指数',
  '/data': '数据',
  '/settings': '设置',
}

export function AssistantLauncher(props: AnySlotContext) {
  const { pathname, search } = props as NavigationContext
  const open = useAssistantSelector(s => s.open)
  const queryClient = useQueryClient()

  const { data: latest } = useQuery<EveningReportStatus>({ queryKey: QK.eveningReportStatus(), enabled: false })
  const defaultReportDate = latest?.status === 'published'
    ? latest.date
    : latest?.latest_published_date || latest?.date
  const reportDate = pathname === '/evening-report'
    ? new URLSearchParams(search).get('date') || defaultReportDate || undefined
    : undefined

  useEffect(() => subscribeToolSuccess(name => {
    if (name !== 'add_to_watchlist') return
    void queryClient.invalidateQueries({ queryKey: QK.watchlist })
    void queryClient.invalidateQueries({ queryKey: QK.watchlistEnriched().slice(0, 1) })
  }), [queryClient])

  useEffect(() => {
    setPageContext({ page: PAGE_LABELS[pathname] ?? (pathname.startsWith('/analysis/') ? '扩展分析' : pathname), report_date: reportDate })
  }, [pathname, reportDate])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        toggleAssistant()
        return
      }
      if (event.key === 'Escape' && open) closeAssistant()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open])

  return (
    <>
      <AssistantFloatingButton />
      {useCurrentUser()?.role === 'admin' && <AiConfigEntry />}
      <AssistantDrawer />
    </>
  )
}
