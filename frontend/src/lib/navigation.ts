import {
  IconDashboard,
  IconWatchlist,
  IconStrategy,
  IconStockFocus,
  IconLadder,
  IconConcept,
  IconIndustry,
  IconFinancials,
  IconMonitor,
  IconRegime,
  IconAlert,
  IconLots,
  IconPaper,
  IconSignals,
  IconReview,
  IconIndices,
  IconData,
} from '@/components/BrandIcons'

import { Gavel, Newspaper } from 'lucide-react'

export const WORKFLOW_GROUPS = ['盘前与复盘', '看盘与结构', '策略与交易', '监控与底座'] as const
export type WorkflowGroup = (typeof WORKFLOW_GROUPS)[number]
export const BUILTIN_NAV = [
  { id: '/evening-report', label: '每日晚报', icon: Newspaper, workflowGroup: '盘前与复盘', archClass: 'ext', reason: '每日晚报 — 消费共享选股结果与历史证据' },
  { id: '/auction', label: '竞价看板', icon: Gavel, workflowGroup: '盘前与复盘', archClass: 'ext', reason: '盘前竞价与自选、昨日晚报观察池的复盘视图' },
  { id: '/sector-review', label: '板块复盘', icon: IconReview, workflowGroup: '盘前与复盘', archClass: 'core', reason: '板块复盘 — 共用历史量价、成员与事件规则' },
  { id: '/review', label: '复盘', icon: IconReview, workflowGroup: '盘前与复盘', archClass: 'ext', reason: '大盘复盘视图 — 消费核心数据, 可由扩展页面替换' },
  { id: '/regime', label: '市场环境', icon: IconRegime, workflowGroup: '盘前与复盘', archClass: 'core', reason: '环境数据生产 — 晚报归因使用的市场状态口径' },
  { id: '/', label: '看板', icon: IconDashboard, workflowGroup: '看盘与结构', archClass: 'core', reason: '总览页 — 聚合核心数据的多维视图' },
  { id: '/watchlist', label: '自选', icon: IconWatchlist, workflowGroup: '看盘与结构', archClass: 'core', reason: '订阅锚点 — 监控/提醒/看板的数据范围基准' },
  { id: '/limit-ladder', label: '连板梯队', icon: IconLadder, workflowGroup: '看盘与结构', archClass: 'ext', reason: '连板梯队视图 — 消费核心数据, 可由扩展页面替换' },
  { id: '/abnormal', label: '异动监控', icon: IconAlert, workflowGroup: '看盘与结构', archClass: 'ext', reason: '异动监控视图 — 消费核心数据, 可由扩展页面替换' },
  { id: '/concept-analysis', label: '概念分析', icon: IconConcept, workflowGroup: '看盘与结构', archClass: 'ext', reason: '概念分析视图 — 消费核心数据, 可由扩展页面替换' },
  { id: '/industry-analysis', label: '行业分析', icon: IconIndustry, workflowGroup: '看盘与结构', archClass: 'ext', reason: '行业分析视图 — 消费核心数据, 可由扩展页面替换' },
  { id: '/indices', label: '指数', icon: IconIndices, workflowGroup: '看盘与结构', archClass: 'core', reason: '行情数据底座 — 指数日K/分时出口' },
  { id: '/etf-flow', label: 'ETF资金', icon: IconIndices, workflowGroup: '看盘与结构', archClass: 'ext', reason: '消费 ETF 资金流与基金份额的监测视图' },
  { id: '/stock-analysis', label: '个股分析', icon: IconStockFocus, workflowGroup: '看盘与结构', archClass: 'ext', reason: '个股分析视图 — 消费核心数据, 可由扩展页面替换' },
  { id: '/financials', label: '财务分析', icon: IconFinancials, workflowGroup: '看盘与结构', archClass: 'ext', reason: '财务分析视图 — 消费核心数据, 可由扩展页面替换' },
  { id: '/screener', label: '策略', icon: IconStrategy, workflowGroup: '策略与交易', archClass: 'core', reason: '策略引擎 — 选股/评分/信号定义' },
  { id: '/signals', label: '信号库', icon: IconSignals, workflowGroup: '策略与交易', archClass: 'ext', reason: '信号库视图 — 消费核心数据, 可由扩展页面替换' },
  { id: '/paper', label: '模拟盘', icon: IconPaper, workflowGroup: '策略与交易', archClass: 'ext', reason: '模拟盘 — 官方插件化拆分候选 (V3)' },
  { id: '/lots', label: '持仓提醒', icon: IconLots, workflowGroup: '策略与交易', archClass: 'ext', reason: '持仓提醒视图 — 消费核心数据, 可由扩展页面替换' },
  { id: '/monitor', label: '监控中心', icon: IconMonitor, workflowGroup: '监控与底座', archClass: 'ext', reason: '监控消费页 (规则引擎与推送管道属核心), 页面可替换' },
  { id: '/data', label: '数据', icon: IconData, workflowGroup: '监控与底座', archClass: 'core', reason: '数据底座 — 同步管道与数据源路由' },
] as const

/** 在保存的组内顺序中插入新增内置项，扩展菜单默认排在看盘组尾部。 */
export function orderedNavigation<T extends { id: string; workflowGroup: WorkflowGroup }>(
  entries: T[], saved: string[],
): T[] {
  return WORKFLOW_GROUPS.flatMap(group => {
    const items = entries.filter(item => item.workflowGroup === group)
    const byId = new Map(items.map(item => [item.id, item]))
    const ordered: T[] = []
    for (const id of saved) {
      const item = byId.get(id)
      if (item) {
        ordered.push(item)
        byId.delete(id)
      }
    }
    for (const [index, item] of items.entries()) {
      if (!byId.has(item.id)) continue
      const previous = items[index - 1]
      const anchor = previous ? ordered.indexOf(previous) + 1 : 0
      ordered.splice(item.id.startsWith('/') ? anchor : ordered.length, 0, item)
    }
    return ordered
  })
}
