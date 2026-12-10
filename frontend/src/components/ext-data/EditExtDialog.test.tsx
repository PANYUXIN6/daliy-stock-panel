// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, it, vi } from 'vitest'
import { api, type ExtDataConfig } from '@/lib/api'
import { EditExtDialog } from './EditExtDialog'

let root: Root | undefined
let host: HTMLDivElement | undefined
let client: QueryClient | undefined

afterEach(async () => {
  if (root) await act(async () => root!.unmount())
  host?.remove()
  client?.clear()
  vi.restoreAllMocks()
})

it('手动映射标的代码列时应用新文件检测字段而非旧表字段', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.spyOn(api, 'extDataDetectFields').mockResolvedValue({
    fields: [
      { name: 'ticker', dtype: 'string', label: '股票代号' },
      { name: 'score', dtype: 'float', label: '新评分' },
      { name: 'rank', dtype: 'int', label: '新排名' },
    ],
    rows: 1,
    symbol_candidates: [],
    code_candidates: [],
  })
  const updateSpy = vi.spyOn(api, 'extDataUpdate').mockResolvedValue({} as ExtDataConfig)

  const config: ExtDataConfig = {
    id: 'ext_demo',
    label: '旧配置',
    mode: 'snapshot',
    fields: [
      { name: 'symbol', dtype: 'string', label: '标的代码' },
      { name: 'legacy_col', dtype: 'string', label: '旧字段' },
    ],
    created_at: '',
    updated_at: '',
  }

  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)

  await act(async () => {
    root!.render(
      <QueryClientProvider client={client!}>
        <EditExtDialog config={config} onClose={() => {}} />
      </QueryClientProvider>,
    )
  })

  const fileInput = host.querySelector<HTMLInputElement>('input[type="file"]')!
  const file = new File(['ticker,score,rank\n000001.SZ,99.5,1'], 'demo.csv', { type: 'text/csv' })
  Object.defineProperty(fileInput, 'files', { value: [file], configurable: true })
  await act(async () => {
    fileInput.dispatchEvent(new Event('change', { bubbles: true }))
    await new Promise(resolve => setTimeout(resolve, 10))
  })

  const tickerBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === 'ticker')
  expect(tickerBtn).toBeTruthy()
  await act(async () => { tickerBtn!.click() })

  const saveBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.trim() === '保存')!
  await act(async () => {
    saveBtn.click()
    await new Promise(resolve => setTimeout(resolve, 10))
  })

  expect(updateSpy).toHaveBeenCalledWith('ext_demo', expect.objectContaining({
    fields: [
      { name: 'symbol', dtype: 'string', label: '标的代码' },
      { name: 'score', dtype: 'float', label: '新评分' },
      { name: 'rank', dtype: 'int', label: '新排名' },
    ],
  }))
})
