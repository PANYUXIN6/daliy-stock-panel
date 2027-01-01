import { useState } from 'react'
import type { BacktestMetric, EveningBacktest } from '@/lib/api'
import { fmtPct, fmtPrice } from '@/lib/format'
import { eveningControl } from './EveningFilters'

const metrics = { win: '收盘胜率', hit: '盘中给肉率', loss: '大面率', broken: '结构破位率', median: '净收益中位数', odds: '盈亏中位数比' } as const
type Metric = keyof typeof metrics

const ENTRY_BASIS_LABELS: Record<string, string> = {
  next_open: '次日开盘',
  intraday_5m_confirm: '5m弱转强',
  intraday_dip_5m: '5m右侧确认',
  tail_1430: '14:30尾盘先手',
  support_touch: '支撑触达',
  report_close: '收盘观察',
}

function cell(m: BacktestMetric, key: Metric) {
  const n = key === 'hit' ? m.hit_count : key === 'broken' ? m.defense_count : m.evaluated
  const value = m[key]
  const locked = m.locked_limit_down_count ?? 0
  return <td key={m.n} className="px-3 py-2 text-right tabular-nums" title={locked > 0 ? `含 ${locked} 笔跌停锁死未开板（暂计浮亏已纳入分母）` : undefined}>
    {key === 'odds' ? fmtPrice(value) : fmtPct(value, 1)} <span className="text-xs text-muted">({n})</span>
    {locked > 0 && <span className="ml-1 rounded bg-danger/15 px-1 py-0.5 text-[10px] font-medium text-danger">锁{locked}</span>}
  </td>
}

export function EveningBacktestResults({ data, support }: { data: EveningBacktest; support: boolean }) {
  const [metric, setMetric] = useState<Metric>('win')
  const [access, setAccess] = useState('')
  const [page, setPage] = useState(0)
  const samples = data.samples.filter(r => !access || r.access === access)
  const last = Math.max(0, Math.ceil(samples.length / 40) - 1)
  const current = Math.min(last, page)
  const counts = data.samples.reduce<Record<string, number>>((acc, row) => {
    acc[row.access] = (acc[row.access] ?? 0) + 1
    return acc
  }, {})
  const lockedSamplesCount = data.samples.filter(r => r.windows.some(w => w.status === '跌停锁死未开板')).length
  const maxLockedInGroups = data.groups.reduce(
    (max, g) => Math.max(max, ...g.windows.map(w => w.locked_limit_down_count ?? 0)),
    0,
  )
  const lockedTotal = Math.max(lockedSamplesCount, maxLockedInGroups)
  const cc = data.concept_coverage
  const hasConceptCoverage = Boolean(
    cc && (cc.exact_pit_days > 0 || cc.lagged_pit_days > 0 || cc.fallback_days > 0 || cc.first_pit_date),
  )
  return <div className="space-y-4">
    <div className="flex flex-wrap items-center gap-3"><h3 className="font-semibold">分组表现</h3>
      <select aria-label="统计指标" value={metric} className={eveningControl} onChange={e => setMetric(e.target.value as Metric)}>
        {Object.entries(metrics).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
      <span className="text-xs text-secondary">{data.reports} / {data.sessions} 个交易日有报告 · {data.samples.length} 笔样本 · 行情截至 {data.as_of}</span></div>
    {(hasConceptCoverage || lockedTotal > 0) && (
      <div className="flex flex-wrap items-center gap-2 text-xs">
        {hasConceptCoverage && cc && (
          <div
            data-concept-coverage
            className={`inline-flex flex-wrap items-center gap-x-2 gap-y-1 rounded-btn border px-2.5 py-1 ${
              cc.fallback_days > 0
                ? 'border-warning/40 bg-warning/10 text-warning'
                : 'border-emerald-500/35 bg-emerald-500/10 text-emerald-400'
            }`}
          >
            <span className="font-medium">概念点时覆盖</span>
            <span>当日精确 {cc.exact_pit_days} 日</span>
            <span>· 历史滞后 {cc.lagged_pit_days} 日</span>
            <span>· 当前快照回退 {cc.fallback_days} 日</span>
            <span>· 首个点时日 {cc.first_pit_date ?? '无'}</span>
          </div>
        )}
        {lockedTotal > 0 && (
          <span
            data-locked-limit-down
            className="inline-flex items-center gap-1 rounded-btn border border-danger/40 bg-danger/10 px-2.5 py-1 font-medium text-danger"
          >
            跌停锁死未开板 {lockedTotal} 笔（暂计浮亏已纳入分母）
          </span>
        )}
      </div>
    )}
    {!!data.diagnostics?.length && <details className="text-sm"><summary className="cursor-pointer">回放覆盖与历史角色缺口 · {data.diagnostics.length} 日</summary>
      <ul>{data.diagnostics.map(d => <li key={d.day}>{d.day} · {d.reason}</li>)}</ul></details>}
    <p className="text-xs text-muted">D+1 为常规买入日（14:30 尾盘 W 轨为 D 日 14:30），T+1 起计止损与卖出。收益按佣金万2.5、卖出万五印花税及滑点扣费，跌停锁死未开板暂计浮亏纳入分母。给肉统计可卖窗口内冲高 5%，大面统计期末亏损至少 5%。括号内为该项可评价数。</p>
    {data.groups.length ? <div className="overflow-x-auto"><table className="w-full whitespace-nowrap text-sm"><thead><tr className="text-right text-secondary">
      <th className="text-left">分组</th><th>样本</th>{support && <th>触达率</th>}{[1, 2, 3, 4, 5].map(n => <th key={n} className="px-3">T+{n}</th>)}
    </tr></thead><tbody>{data.groups.map(g => <tr key={g.group} className="border-t border-border">
      <th className="text-left font-medium">{g.group}</th><td className="text-right">{g.count}</td>{support && <td className="text-right">{fmtPct(g.touch, 1)} ({g.touch_count})</td>}{g.windows.map(w => cell(w, metric))}
    </tr>)}</tbody></table></div> : <p className="text-sm text-muted">{data.samples.length ? '当前分组仅有观察样本，可按池子或报告日收盘查看。' : '当前区间和筛选条件下没有入选样本。'}</p>}
    <details className="border-t border-border pt-3"><summary className="cursor-pointer text-sm font-semibold">逐笔明细 · 一字涨停 {counts['一字涨停'] ?? 0} 笔 · 停牌 {counts['停牌'] ?? 0} 笔{lockedTotal > 0 ? ` · 跌停锁死未开板 ${lockedTotal} 笔` : ''}</summary>
      <label className="my-3 flex items-center gap-2 text-xs">D+1 可买状态<select value={access} className={eveningControl} onChange={e => { setAccess(e.target.value); setPage(0) }}>
        <option value="">全部</option>{Object.entries(counts).map(([k, v]) => <option key={k} value={k}>{k}（{v}）</option>)}</select></label>
      <div className="overflow-x-auto"><table className="w-full whitespace-nowrap text-left text-xs"><thead><tr>{['报告日', '股票', '池子', '分组', '评价基准', '可买状态', '买入 / 观察', '日期', '复权价', 'T+1', 'T+2', 'T+3', 'T+4', 'T+5'].map(s => <th key={s} className="p-2">{s}</th>)}</tr></thead>
        <tbody>{samples.slice(current * 40, current * 40 + 40).map(r => <tr key={r.day + r.symbol} className="border-t border-border">
          {[r.day, r.name + ' ' + r.symbol, r.track === 'A' ? (r.attack_grade ?? 'A') : r.track === 'S' && r.slow_climb_grade ? `S·${r.slow_climb_grade}` : r.track, r.group, r.entry_basis && (ENTRY_BASIS_LABELS[r.entry_basis] ?? r.entry_basis), r.access, r.status, r.entry_date, fmtPrice(r.entry)].map((v, i) => <td className="p-2" key={i}>{v ?? '—'}</td>)}
          {r.windows.map(w => <td key={w.n} className="p-2" title={w.date ?? ''}>{w.net === null ? w.status : w.status === '跌停锁死未开板' ? `${fmtPct(w.net)}（跌停锁死未开板）` : fmtPct(w.net)}</td>)}
        </tr>)}</tbody></table></div>
      {last > 0 && <div className="flex items-center gap-2 text-xs"><button className={eveningControl} disabled={!current} onClick={() => setPage(current-1)}>上一页</button>{current+1} / {last+1}<button className={eveningControl} disabled={current === last} onClick={() => setPage(current+1)}>下一页</button></div>}
    </details>
  </div>
}
