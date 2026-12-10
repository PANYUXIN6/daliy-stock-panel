import { StreamingReportBubble } from '@/components/ai/StreamingReportBubble'
import { useBubbleTasks, restoreDialog } from '@/lib/stockAnalysisStore'

export function StockAnalysisBubble() {
  const activeTasks = useBubbleTasks()
  return (
    <StreamingReportBubble
      tasks={activeTasks}
      onRestore={restoreDialog}
      storageKey="sa_bubble_pos"
      defaultBottomOffset={320}
      rootClassName="sa-bubble-root"
      theme="sky"
      workingTitle="个股分析中,点击恢复"
      doneTitle="点击查看个股分析报告"
      workingBadge="个股分析"
    />
  )
}
