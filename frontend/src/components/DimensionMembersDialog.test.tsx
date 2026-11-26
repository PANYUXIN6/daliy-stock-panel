// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import postcss from 'postcss'
import tailwind from 'tailwindcss'
import { expect, it, vi } from 'vitest'
import { QK } from '@/lib/queryKeys'
import { DimensionMembersDialogContent } from './DimensionMembersDialogContent'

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
