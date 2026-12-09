import { StreamingReportBubble } from '@/components/ai/StreamingReportBubble'
import { useActiveTasks, restoreDialog } from '@/lib/aiReportStore'

export function AiReportBubble() {
  const activeTasks = useActiveTasks()
  return (
    <StreamingReportBubble
      tasks={activeTasks}
      onRestore={restoreDialog}
      storageKey="ai_bubble_pos"
      defaultBottomOffset={200}
      rootClassName="ai-bubble-root"
      theme="purple"
      workingTitle="生成中,点击恢复对话框"
      doneTitle="点击查看报告"
      workingBadge="分析中"
    />
  )
}
