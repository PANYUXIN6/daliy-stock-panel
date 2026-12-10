// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import postcss from 'postcss'
import tailwind from 'tailwindcss'
import { expect, it, vi } from 'vitest'
import { QK } from '@/lib/queryKeys'
import { DimensionMembersDialogContent } from './DimensionMembersDialogContent'

const echartsMock = vi.hoisted(() => {
  const setOption = vi.fn()
  const resize = vi.fn()
  const dispose = vi.fn()
  const init = vi.fn(() => ({ setOption, resize, dispose }))
  return { init, setOption, resize, dispose }
})

vi.mock('echarts/core', () => ({
  use: vi.fn(),
  init: echartsMock.init,
}))
vi.mock('echarts/charts', () => ({ LineChart: {} }))
vi.mock('echarts/components', () => ({ GridComponent: {}, TooltipComponent: {}, MarkLineComponent: {} }))
vi.mock('echarts/renderers', () => ({ CanvasRenderer: {} }))

// 服务端渲染没有滚动视口，让列表呈现唯一一条成分股记录。
vi.mock('@tanstack/react-virtual', () => ({
  useVirtualizer: () => ({
    getTotalSize: () => 54,
    getVirtualItems: () => [{ index: 0, key: 0, start: 0 }],
  }),
}))

it('成分股名称和板块标签同行，代码独立显示在下一行', async () => {
  const client = new QueryClient()
  const target = { kind: 'industry', value: '半导体', sourceField: 'sw.行业' } as const
  client.setQueryData(QK.dimensionMembers('sw', '行业', '半导体'), {
    total: 1, rows: [{ name: '中芯国际', symbol: '688981.SH' }],
  })
  const markup = renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <DimensionMembersDialogContent target={target} onClose={() => {}} />
    </QueryClientProvider>,
  )
  const host = document.createElement('div')
  host.innerHTML = markup
  const style = document.createElement('style')
  const { css } = await postcss([tailwind({ content: [{ raw: markup, extension: 'html' }] })])
    .process('@tailwind utilities;', { from: undefined })
  style.textContent = css
  document.head.append(style)
  document.body.append(host)
  try {
    const row = Array.from(host.querySelectorAll('button')).find(button => button.textContent?.includes('688981.SH'))!
    const elements = Array.from(row.querySelectorAll('*'))
    const nameLine = elements.find(el => el.textContent === '中芯国际科')!
    const codeLine = elements.find(el => el.textContent === '688981.SH')!
    expect(nameLine.compareDocumentPosition(codeLine) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    // 名称和代码之间有块级换行即可，两行都可以更换布局方式。
    const nameStyle = getComputedStyle(nameLine)
    expect([nameStyle.display, getComputedStyle(codeLine).display].some(
      display => ['block', 'flex', 'grid', 'flow-root'].includes(display),
    )).toBe(true)
    if (nameStyle.display.includes('flex')) {
      expect(['', 'row']).toContain(nameStyle.flexDirection)
    }
  } finally {
    host.remove()
    style.remove()
    client.clear()
  }
})

it('板块分时图使用 ECharts 渲染双曲线并在尺寸变化与卸载时正确 resize/dispose', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  echartsMock.init.mockClear()
  echartsMock.setOption.mockClear()
  echartsMock.resize.mockClear()
  echartsMock.dispose.mockClear()

  const resizeCallbacks: Array<() => void> = []
  const observe = vi.fn()
  const disconnect = vi.fn()
  const OrigRO = globalThis.ResizeObserver
  const origScrollTo = HTMLElement.prototype.scrollTo
  HTMLElement.prototype.scrollTo = vi.fn()
  globalThis.ResizeObserver = class {
    constructor(cb: ResizeObserverCallback) { resizeCallbacks.push(() => cb([], this as unknown as ResizeObserver)) }
    observe = observe
    unobserve = vi.fn()
    disconnect = disconnect
  } as unknown as typeof ResizeObserver

  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const target = { kind: 'concept', value: '算力', sourceField: 'ths.所属概念' } as const
  client.setQueryData(QK.dimensionMembers('ths', '所属概念', '算力'), {
    total: 1, rows: [{ name: '中科曙光', symbol: '603019.SH' }],
  })
  client.setQueryData(QK.marketSnapshot, { rows: [] })
  client.setQueryData(QK.quoteStatus, { is_trading_hours: false, running: false })
  client.setQueryData(QK.dimensionIntraday('ths', '所属概念', '算力'), {
    status: 'ok',
    date: '2026-10-22',
    basis: 'prev_close',
    member_count: 20,
    members_with_minute: 18,
    points: [
      { time: '09:30', sector: 0.005, market: 0.001 },
      { time: '09:31', sector: 0.012, market: 0.003 },
    ],
  })

  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  try {
    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <DimensionMembersDialogContent target={target} onClose={() => {}} />
        </QueryClientProvider>,
      )
    })
    expect(echartsMock.init).toHaveBeenCalledTimes(1)
    expect(echartsMock.setOption).toHaveBeenCalledTimes(1)
    const [option] = echartsMock.setOption.mock.calls[0]
    expect(option.xAxis.data).toEqual(['09:30', '09:31'])
    expect(option.yAxis.position).toBe('right')
    expect(option.series).toHaveLength(2)
    expect(option.series[0].name).toBe('板块')
    expect(option.series[0].data).toEqual([0.005, 0.012])
    expect(option.series[0].markLine.data).toEqual([{ yAxis: 0 }])
    expect(option.series[1].name).toBe('全市场')
    expect(option.series[1].data).toEqual([0.001, 0.003])
    expect(observe).toHaveBeenCalledTimes(1)

    resizeCallbacks.forEach(fn => fn())
    expect(echartsMock.resize).toHaveBeenCalledTimes(1)

    await act(async () => { root.unmount() })
    expect(disconnect).toHaveBeenCalledTimes(1)
    expect(echartsMock.dispose).toHaveBeenCalledTimes(1)
  } finally {
    HTMLElement.prototype.scrollTo = origScrollTo
    globalThis.ResizeObserver = OrigRO
    host.remove()
    client.clear()
  }
})
