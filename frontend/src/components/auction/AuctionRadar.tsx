import { useMemo, useState } from 'react'
import { boardTag } from '@/components/stock-table/primitives'
import type { AuctionRow } from '@/lib/api'
import { AuctionTable } from './AuctionTable'

interface Range { minGap: string; maxGap: string; minRatio: number; minAmount: string }
const presets: { label: string; range: Range }[] = [
  { label: '温和高开抢筹', range: { minGap: '2', maxGap: '6', minRatio: 10, minAmount: '' } },
  { label: '强势异动', range: { minGap: '5', maxGap: '', minRatio: 10, minAmount: '' } },
  { label: '竞价核按钮', range: { minGap: '', maxGap: '-4', minRatio: 5, minAmount: '' } },
  { label: '全量浏览', range: { minGap: '', maxGap: '', minRatio: 0, minAmount: '' } },
]

export function AuctionRadar({ items }: { items: AuctionRow[] }) {
  const [range, setRange] = useState(presets[0].range)
  const [board, setBoard] = useState('')
  const [excludeST, setExcludeST] = useState(false)
  const rows = useMemo(() => items.filter(row => {
    const gap = row.open_gap_pct * 100
    return (!range.minGap || gap >= Number(range.minGap) - 1e-10) && (!range.maxGap || gap <= Number(range.maxGap) + 1e-10)
      && (!range.minRatio || (row.auction_vol_ratio ?? -1) >= range.minRatio)
      && (!range.minAmount || row.auction_amount >= Number(range.minAmount) * 10_000)
      && (!excludeST || !row.name?.toUpperCase().includes('ST'))
      && (!board || (boardTag(row.symbol)?.label ?? '主') === board)
  }).sort((a, b) => b.auction_amount - a.auction_amount || a.symbol.localeCompare(b.symbol)), [items, range, board, excludeST])

  function choosePreset(preset: typeof presets[number]) {
    setRange(preset.range)
    if (preset.label === '全量浏览') {
      setBoard('')
      setExcludeST(false)
    }
  }

  return <section className="min-w-0 overflow-hidden rounded-card border border-border bg-surface">
    <header className="flex items-center justify-between px-4 pt-3">
      <h2 className="text-sm font-semibold">全市场竞价雷达</h2><span className="text-xs text-muted">{rows.length} / {items.length} 只</span>
    </header>
    <div className="flex flex-wrap gap-2 p-3">{presets.map(preset => <button
      key={preset.label} aria-pressed={range === preset.range} onClick={() => choosePreset(preset)}
      className={`rounded-full border border-border px-2.5 py-1 text-xs ${range === preset.range ? 'bg-accent/10 text-accent' : 'text-secondary'}`}>{preset.label}</button>)}</div>
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 px-3 pb-3 text-xs text-secondary">
      <label>竞价涨幅 <input aria-label="最低竞价涨幅" type="number" step="0.5" placeholder="不限" className="w-14 rounded border border-border bg-base px-1" value={range.minGap} onChange={e => setRange({ ...range, minGap: e.target.value })} />%</label>
      <label>至 <input aria-label="最高竞价涨幅" type="number" step="0.5" placeholder="不限" className="w-14 rounded border border-border bg-base px-1" value={range.maxGap} onChange={e => setRange({ ...range, maxGap: e.target.value })} />%</label>
      <label className="flex items-center gap-1">量比 ≥ {range.minRatio}
        <input aria-label="最低竞价量比" type="range" min={0} max={100} step={1} className="w-20" value={range.minRatio} onChange={e => setRange({ ...range, minRatio: Number(e.target.value) })} /></label>
      <label>成交额 ≥ <input aria-label="最低成交额（万元）" type="number" min="0" placeholder="不限" className="w-16 rounded border border-border bg-base px-1" value={range.minAmount} onChange={e => setRange({ ...range, minAmount: e.target.value })} /> 万</label>
      <select aria-label="股票板块" className="rounded border border-border bg-base" value={board} onChange={e => setBoard(e.target.value)}>
        {Object.entries({ '': '全部板块', '主': '主板', '创': '创业板', '科': '科创板', '北': '北交所' }).map(([value, label]) => <option key={label} value={value}>{label}</option>)}
      </select>
      <label className="flex items-center gap-1"><input type="checkbox" checked={excludeST} onChange={e => setExcludeST(e.target.checked)} />剔除 ST</label>
    </div>
    <AuctionTable key={[range.minGap, range.maxGap, range.minRatio, range.minAmount, board, excludeST].join('/')} rows={rows} empty={items.length ? '没有符合当前条件的股票' : '当日暂无竞价快照'} />
  </section>
}
