import { LineChart, Sparkles } from 'lucide-react'
import { StreamingAnalysisDialog } from '@/components/ai/StreamingAnalysisDialog'
import {
  type ActiveTask, type HistoryReport,
  minimizeDialog, closeDialog, startAnalysis,
} from '@/lib/stockAnalysisStore'

interface Props {
  task: ActiveTask | HistoryReport | null
  mode: 'active' | 'history' | null
  minimized: boolean
}

export function StockAnalysisDialog({ task, mode, minimized }: Props) {
  return (
    <StreamingAnalysisDialog
      task={task}
      mode={mode}
      minimized={minimized}
      feature="stock_analysis"
      theme="sky"
      activeIcon={LineChart}
      metaIcon={Sparkles}
      activeTitle="AI 个股分析"
      preparingText="正在读取行情与价位数据…"
      loadingTitle="AI 正在分析行情与关键价位…"
      loadingSubtitle="读取日 K / 技术指标 / 压力支撑 / 财务,生成四维分析"
      doneFocusPlaceholder="如:重点看能否突破压力位…回车重新分析"
      activeDisclaimer="报告由项目已配置的 AI 模型基于本地行情与财务数据生成;消息面维度暂依据价量异动推断。报告仅供参考,不构成投资建议。"
      onMinimize={minimizeDialog}
      onClose={closeDialog}
      onStartAnalysis={startAnalysis}
    />
  )
}
