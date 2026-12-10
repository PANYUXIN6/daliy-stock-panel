import { Database, Sparkles } from 'lucide-react'
import { StreamingAnalysisDialog } from '@/components/ai/StreamingAnalysisDialog'
import {
  type ActiveTask, type HistoryReport,
  minimizeDialog, closeDialog, startAnalysis,
} from '@/lib/aiReportStore'

interface Props {
  /** 当前展示的任务;活跃任务或历史报告 */
  task: ActiveTask | HistoryReport | null
  mode: 'active' | 'history' | null
  minimized: boolean
}

export function AiAnalysisDialog({ task, mode, minimized }: Props) {
  return (
    <StreamingAnalysisDialog
      task={task}
      mode={mode}
      minimized={minimized}
      feature="financial_analysis"
      theme="purple"
      activeIcon={Sparkles}
      metaIcon={Database}
      activeTitle="AI 财务分析"
      preparingText="正在准备数据…"
      loadingTitle="AI 正在分析财务数据…"
      loadingSubtitle="读取利润表 / 资负表 / 现金流 / 核心指标,生成专业报告"
      doneFocusPlaceholder="如:重点看债务风险…回车重新分析"
      activeDisclaimer="报告由项目已配置的 AI 模型基于本地财务数据生成;可在输入框追加关注点后重新生成。报告仅供参考,不构成投资建议。"
      onMinimize={minimizeDialog}
      onClose={closeDialog}
      onStartAnalysis={startAnalysis}
    />
  )
}
