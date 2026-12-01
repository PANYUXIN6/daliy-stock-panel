// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { activateSession } from '@/lib/sessionRuntime'
import { EveningAction, PreviewAction } from './extension'
import { closeAssistant, newSession, setPageContext } from './store'
import { AssistantDrawer } from './ui/AssistantDrawer'

const stream = vi.hoisted(() => vi.fn())
vi.mock('./client', async original => ({
  ...await original<typeof import('./client')>(),
  assistantChatStream: stream,
  fetchAssistantStatus: async () => ({ supports_tools: true }),
  fetchAssistantSuggests: async () => [],
}))
vi.mock('@/lib/useAiCredits', () => ({ useAiFeature: () => ({ available: true, priceLabel: '3 点' }) }))

afterEach(() => { closeAssistant(); vi.clearAllMocks() })

it.each(['晚报', '预览'])('%s快捷提问聚焦草稿，确认发送才启动聊天', async entry => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  activateSession('test-assistant-draft')
  newSession()
  setPageContext({ page: '每日晚报' })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const symbol = '000001.SZ', name = '样例股份'
  stream.mockImplementation(async function* () { yield { type: 'done' } })
  try {
    await act(async () => root.render(<MemoryRouter>
      {entry === '晚报'
        ? <EveningAction symbol={symbol} name={name} tradeDate="2026-11-27" selected={false} />
        : <PreviewAction symbol={symbol} name={name} view="daily" />}
      <AssistantDrawer />
    </MemoryRouter>))
    await act(async () => host.querySelector('button')!.click())
    const field = document.querySelector('textarea')!
    expect(field.value).toContain(name)
    expect(field.value).toContain(entry === '晚报' ? '落选' : '多空线')
    expect(document.activeElement).toBe(field)
    expect(stream).not.toHaveBeenCalled()
    await act(async () => field.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })))
    expect(stream).toHaveBeenCalledTimes(1)
    expect(stream.mock.calls[0][0].context).toEqual({
      page: '每日晚报', symbol, name, ...(entry === '晚报' ? { report_date: '2026-11-27' } : {}),
    })
  } finally {
    await act(async () => root.unmount())
    host.remove()
  }
})
