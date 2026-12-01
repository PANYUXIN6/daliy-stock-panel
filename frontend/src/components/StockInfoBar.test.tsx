import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'
import { StockInfoBar } from './StockInfoBar'
import { BUILTIN_INFO_FIELDS } from '@/lib/stock-info-fields'

it('信息条以原始收盘匹配成交均价、市值与估值，历史换手率沿用 enriched 百分数', () => {
  const html = renderToStaticMarkup(<StockInfoBar symbol="600000.SH" assetType="stock"
    fields={BUILTIN_INFO_FIELDS.map(field => ({ ...field, visible: true }))} onFieldsChange={() => {}}
    stockInfo={{ float_shares: 10000000 }}
    rows={[{ date: '2026-12-01', open: 5, close: 5, high: 6, low: 4, raw_close: 11,
      volume: 100, amount: 100000, turnover_rate: 2.4, vol_ratio_5d: 3.6, consecutive_limit_ups: 2 }]} />)
  expect(html).toContain('1.10亿')
  expect(html).toContain('+10.00%')
  expect(html).toContain('2.40%')
  expect(html).toContain('3.60')
  expect(html).toContain('连板数')
})
