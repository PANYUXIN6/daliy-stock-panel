import { useEffect } from 'react'
import { openAssistantWithDraft, registerPreview } from './store'
import type { FrontendExtension, FrontendSlotContextMap } from '@/extensions/types'
import { AssistantLauncher } from './AssistantLauncher'

type SlotProps = FrontendSlotContextMap[keyof FrontendSlotContextMap]
const buttonClass = 'rounded border border-border bg-elevated px-3 py-2 text-xs text-foreground hover:border-accent'

export function PreviewAction(props: SlotProps) {
  const { symbol, name } = props as FrontendSlotContextMap['stock-preview.footer']
  useEffect(() => registerPreview({ symbol, name: name ?? undefined }), [symbol, name])
  return <button type="button" className={buttonClass} onClick={() => openAssistantWithDraft(
    `请检查${name || symbol}的多空线、箱体和近期回踩情况。`, { symbol, name: name ?? undefined },
  )}>问 AI 助手</button>
}

export function EveningAction(props: SlotProps) {
  const { symbol, name, tradeDate, selected } = props as FrontendSlotContextMap['evening-report.stock-actions']
  return <button type="button" className={buttonClass} onClick={() => openAssistantWithDraft(
    `${tradeDate} 晚报中，${name}为什么${selected ? '入选' : '落选'}？低吸条件有哪些已满足或待核验？`,
    { symbol, name, report_date: tradeDate },
  )}>问 AI 助手</button>
}

const extension: FrontendExtension = {
  id: 'assistant.chat',
  apiVersion: 1,
  slots: [
    { name: 'stock-preview.footer', id: 'preview-question', component: PreviewAction },
    { name: 'evening-report.stock-actions', id: 'evening-question', component: EveningAction },
    {
      name: 'layout.navigation.extra',
      id: 'assistant-entry',
      order: 10,
      component: AssistantLauncher,
    },
  ],
}

export default extension
