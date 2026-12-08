import type { AbnormalMoveSummary, AbnormalWindowInfo } from '@/lib/api'
import { fmtPct } from '@/lib/format'

const labels = {
  severe_triggered: '严重异动已触发', ordinary_triggered: '一般异动已触发', intraday_triggered: '盘中预估触线',
  normal: '正常', edge: '异动边缘', watch: '观察', pending_benchmark: '基准待数据', data_gap: '行情待数据',
}
export const windowLabels: Record<string, string> = {
  '3d': '3日偏离', '10d': '10日偏离', '30d': '30日偏离', turnover_3d: '主板换手', same_dir_10d: '10日同向',
  price_deviation: '价格偏离', turnover: '主板换手',
}
const indices: Record<string, string> = { '000002.SH': '上证A指', '399107.SZ': '深证A指', '399102.SZ': '创业板综指' }

export function windowText(key: string, window: AbnormalWindowInfo) {
  if (key === 'turnover_3d') return `${window.ratio?.toFixed(1)}倍 · 累计${window.total?.toFixed(1)}%`
  if (key === 'same_dir_10d') return `涨${window.up} / 跌${window.down}（门槛${window.threshold}次）`
  return `${fmtPct(window.value)}（${window.span}日）`
}

export function MonitoringPeriod({ move }: { move: AbnormalMoveSummary }) {
  const period = move.key_monitoring
  return period?.active ? <span className="block whitespace-nowrap text-xs text-warning" title={`触发于 ${period.triggered_on}`}>重点监控期（第{period.day_count}/10日）</span> : null
}

export function AbnormalBadge({ move }: { move?: AbnormalMoveSummary }) {
  if (!move) return <span className="text-muted">当期异动待核验</span>
  const first = Object.entries(move.windows).sort((a, b) => b[1].closeness - a[1].closeness)[0]
  return <><span className={move.is_intraday_estimate ? 'rounded border border-dashed px-1' : 'font-medium'}>{labels[move.status]}</span>
    {first && ['edge', 'watch', 'severe_triggered', 'ordinary_triggered'].includes(move.status) &&
      <span className="block text-secondary">{windowLabels[first[0]]} {windowText(...first)}</span>}
    <MonitoringPeriod move={move} /></>
}

export function AbnormalMoveDetails({ move }: { move?: AbnormalMoveSummary }) {
  return <section className="rounded-md border border-border p-3">
    <h4 className="font-medium">A 股异动规则监控</h4><AbnormalBadge move={move} />
    {move && <>
      <p className="text-muted">{indices[move.benchmark]} · {move.benchmark} · 截至 {move.as_of}</p>
      <dl>{['3d', 'turnover_3d', 'same_dir_10d', '10d', '30d'].map(key => <div key={key} className="flex justify-between gap-2">
        <dt>{windowLabels[key]}</dt><dd>{move.windows[key] ? windowText(key, move.windows[key]) :
          key === 'turnover_3d' && move.turnover_status === 'not_applicable' ? '不适用' : '待数据'}</dd></div>)}</dl>
      <p className="mt-2 font-medium">近10个交易日触发记录</p>
      {move.recent_events.length ? <ul>{move.recent_events.map(e => <li key={e.date + e.level}>{e.date} · {e.level === 'severe' ? '严重' : '一般'}异动 · {e.reasons.map(r => windowLabels[r]).join('、')}</li>)}</ul> : <p className="text-muted">暂无已确认记录</p>}
    </>}
  </section>
}
