import { useMemo, useState } from 'react'
import type { AuctionRow } from '@/lib/api'
import { fmtBigNum, fmtPct, fmtPrice, priceColorClass } from '@/lib/format'
import { dipLabels } from '@/components/evening-report/EveningFilters'
import { openStockPreview } from '@/extensions/stockPreview'

const PAGE_SIZE = 40

export function AuctionTable({ rows, empty, showReport = false }: {
  rows: AuctionRow[]
  empty: string
  showReport?: boolean
}) {
  const [requestedPage, setPage] = useState(0)
  const pages = Math.ceil(rows.length / PAGE_SIZE)
  const page = Math.min(requestedPage, Math.max(0, pages - 1))
  const navList = useMemo(() => rows.map(({ symbol, name }) => ({ symbol, name })), [rows])

  if (!rows.length) return <p className="px-4 py-6 text-center text-xs text-muted">{empty}</p>
  return <>
    <div className="overflow-x-auto">
      <table className="w-full whitespace-nowrap text-right text-xs tabular-nums">
        <thead className="bg-elevated/50 text-[11px] text-muted">
          <tr>{['股票', ...(showReport ? ['观察标签'] : []), '竞价涨幅', '竞价量比', '成交额', '开→收承接', '当日涨幅'].map((col, i) =>
            <th key={col} scope="col" className={`px-3 py-2 font-medium ${i === 0 ? 'text-left' : ''}`}>{col}</th>)}</tr>
        </thead>
        <tbody>{rows.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE).map(row => {
          const open = () => openStockPreview({ symbol: row.symbol, name: row.name, navList })
          return <tr key={row.symbol} onClick={open} className="cursor-pointer border-t border-border/50 hover:bg-elevated/50">
            <td className="px-3 py-2 text-left"><button type="button" className="text-left text-foreground hover:text-accent" onClick={event => { event.stopPropagation(); open() }}>
              {row.name || row.symbol}<small className="ml-1.5 font-mono text-muted">{row.symbol}</small>
            </button></td>
            {showReport && <td className="px-3 text-secondary">{[row.branch_name, row.evening_pool && row.evening_pool + '池', row.evening_niche, row.reference_price && '参考 ' + fmtPrice(row.reference_price), row.stop_price && '止损 ' + fmtPrice(row.stop_price), row.dip_status && dipLabels[row.dip_status]].filter(Boolean).join(' · ') || '—'}</td>}
            <td className={`px-3 ${priceColorClass(row.open_gap_pct)}`}>
              {row.open_gap_pct >= 0.05 && <small className="mr-1 rounded bg-danger/10 px-1 text-danger">追高风险</small>}
              {row.open_gap_pct <= -0.04 && <small className="mr-1 rounded bg-warning/10 px-1 text-warning">大幅低开</small>}
              {fmtPct(row.open_gap_pct)}
            </td>
            <td className="px-3">{row.auction_vol_ratio?.toFixed(2) ?? '—'}</td>
            <td className="px-3">{fmtBigNum(row.auction_amount)}</td>
            <td className={`px-3 ${priceColorClass(row.day0_oc_pct)}`}>{fmtPct(row.day0_oc_pct)}</td>
            <td className={`px-3 ${priceColorClass(row.day0_pct)}`}>{fmtPct(row.day0_pct)}</td>
          </tr>
        })}</tbody>
      </table>
    </div>
    {pages > 1 && <div className="flex items-center justify-end gap-3 border-t border-border p-2 text-xs text-secondary">
      <button disabled={!page} className="disabled:opacity-40" onClick={() => setPage(page - 1)}>上一页</button>
      <span>{page + 1} / {pages}</span>
      <button disabled={page + 1 >= pages} className="disabled:opacity-40" onClick={() => setPage(page + 1)}>下一页</button>
    </div>}
  </>
}
