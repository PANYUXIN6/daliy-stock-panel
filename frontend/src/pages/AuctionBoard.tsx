import { useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { PageHeader } from '@/components/PageHeader'
import { AuctionBenchmarkCard } from '@/components/AuctionBenchmarkCard'
import { AuctionTable } from '@/components/auction/AuctionTable'
import { AuctionRadar } from '@/components/auction/AuctionRadar'
import { api, type AuctionOverview, type AuctionStatus } from '@/lib/api'
import { useCurrentUser } from '@/lib/auth'
import { cnDateFromUtc, cnDateTimeFromUtc } from '@/lib/format'
import { QK } from '@/lib/queryKeys'

const WINDOW_LABEL: Record<AuctionStatus['window'], string> = {
  waiting: '等待 09:25 定盘', open: '定盘采集窗口内', closed: '今日采集窗口已结束',
  non_trading: '今日休市', calendar_unknown: '今日交易日历待确认',
}

function ObservationPool({ data }: { data: AuctionOverview }) {
  const [pool, setPool] = useState<'report' | 'watchlist'>('report')
  const [group, setGroup] = useState('')
  const rows = useMemo(() => data.items.filter(row => pool === 'report'
    ? row.evening_selected : row.watchlisted && (!group || row.group_ids.includes(group))),
  [data.items, pool, group])
  return <section className="min-w-0 overflow-hidden rounded-card border border-border bg-surface">
    <header className="flex flex-wrap items-center gap-3 p-3">
      <h2 className="mr-auto text-sm font-semibold">观察池竞价表现</h2>
      <div className="inline-flex rounded border border-border bg-base p-0.5 text-xs">
        {(['report', 'watchlist'] as const).map(id => <button type="button" aria-pressed={pool === id} key={id}
          className={`rounded px-2 py-1 ${pool === id ? 'bg-accent/15 text-accent' : 'text-secondary'}`}
          onClick={() => setPool(id)}>{id === 'report' ? '昨日晚报' : '我的自选'}</button>)}
      </div>
      {pool === 'report' ? <span className="text-xs text-muted">{data.previous_trade_date ?? '上一交易日未知'}</span>
        : <select aria-label="自选分组" className="rounded border border-border bg-base text-xs" value={group} onChange={e => setGroup(e.target.value)}>
          <option value="">全部分组</option>{data.groups.map(g => <option key={g.id} value={g.id}>{g.name}</option>)}
        </select>}
      <span className="text-xs text-muted">{rows.length} 只</span>
    </header>
    <AuctionTable key={pool + group} rows={rows} showReport={pool === 'report'}
      empty={pool === 'report' && !data.report_available ? '上一交易日暂无已发布晚报' : '当日竞价快照中没有该观察池的股票'} />
  </section>
}

export function AuctionBoard() {
  const [includeC, setIncludeC] = useState(false)
  const [params, setParams] = useSearchParams()
  const user = useCurrentUser()
  const qc = useQueryClient()
  const dates = useQuery({ queryKey: QK.auctionDates, queryFn: api.auctionDates })
  const status = useQuery({ queryKey: QK.auctionStatus, queryFn: api.auctionStatus,
    refetchInterval: query => query.state.data?.window === 'open' ? 5_000 : 30_000 })
  const current = status.data
  const today = current?.date ?? cnDateFromUtc(new Date().toISOString())
  const selected = params.get('date')
  const defaultDate = current?.window === 'waiting' || current?.window === 'open' ? today : dates.data?.dates[0] ?? today
  const date = selected && /^\d{4}-\d{2}-\d{2}$/.test(selected) ? selected : defaultDate
  const choices = [...new Set([today, date, ...(dates.data?.dates ?? [])])].sort().reverse()
  const overview = useQuery({ queryKey: QK.auctionOverview(date, user?.id ?? '', includeC),
    queryFn: ({ signal }) => api.auctionOverview(date, signal, includeC), refetchOnMount: 'always', enabled: !!user && (!!selected || !dates.isPending) })
  const collect = useMutation({ mutationFn: api.auctionCollect,
    onSuccess: fresh => { qc.setQueryData(QK.auctionStatus, fresh); setParams({ date: fresh.date }); },
    onSettled: () => qc.invalidateQueries({ queryKey: QK.auctionRoot }) })
  const schedule = useMutation({ mutationFn: api.auctionSchedule,
    onSuccess: fresh => qc.setQueryData(QK.auctionStatus, fresh) })
  const busy = collect.isPending || schedule.isPending

  return <div className="min-w-0 space-y-3 pb-4">
    <PageHeader title="竞价看板" subtitle="09:25 集合竞价定盘与开盘后承接" />
    <div className="mx-3 flex flex-wrap items-center gap-x-4 gap-y-2 rounded-card border border-border bg-surface p-3 text-xs sm:mx-5">
      <label className="flex items-center gap-2 text-secondary">复盘日期
        <select className="rounded border border-border bg-base px-2 py-1 font-mono" value={date} onChange={e => setParams({ date: e.target.value })}>
          {choices.map(d => <option key={d} value={d}>{d}</option>)}
        </select>
      </label>
      <span className="text-secondary">{overview.data ? (overview.data.items.length ? `已归档 ${overview.data.items.length} 只` : '当日尚无竞价快照') : overview.isError ? '竞价快照读取失败' : '读取竞价快照…'}</span>
      {status.isError ? <button onClick={() => status.refetch()} className="text-warning">采集状态不可用 · 重试</button> : current && <>
        <span className={current.window === 'open' ? 'text-accent' : 'text-muted'}>{WINDOW_LABEL[current.window]}</span>
        {!current.usable && <Link className="text-warning underline" to="/settings?tab=data-sources">实时数据源未就绪</Link>}
        {current.last_collected_at && <span className="text-muted">最近采集 {cnDateTimeFromUtc(current.last_collected_at)} · {current.last_count} 只</span>}
        {current.last_error && <span role="status" className="text-warning">{current.last_error}</span>}
      </>}
      {dates.isError && <button onClick={() => dates.refetch()} className="text-warning">日期列表不可用 · 重试</button>}
      {user?.role === 'admin' && <div className="ml-auto flex items-center gap-3">
        <label className="flex items-center gap-1"><input type="checkbox" checked={current?.enabled ?? false}
          disabled={!current || busy} onChange={e => schedule.mutate(e.target.checked)} />定时采集</label>
        <button type="button" className="rounded bg-accent px-2.5 py-1 text-white disabled:opacity-45"
          disabled={!current?.usable || current.window !== 'open' || busy}
          title="仅交易日北京时间 09:25:05–09:29:55 可采集今日快照" onClick={() => collect.mutate()}>
          {collect.isPending ? '采集中…' : '立即采集'}</button>
      </div>}
    </div>
    <div className="mx-3 grid min-w-0 gap-3 sm:mx-5 xl:grid-cols-[minmax(0,1fr)_minmax(300px,360px)]">
      <div className="min-w-0 space-y-3">
        {overview.data ? <><label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={includeC} onChange={e => setIncludeC(e.target.checked)} />含 C 观察池</label><ObservationPool data={overview.data} /><AuctionRadar key={date} items={overview.data.items} /></>
          : overview.isError ? <button role="alert" className="p-4 text-sm text-warning" onClick={() => overview.refetch()}>竞价快照读取失败 · 重试</button>
            : <p className="p-4 text-sm text-muted">正在读取竞价快照…</p>}
      </div>
      <aside className="min-w-0">{date && <AuctionBenchmarkCard date={date} />}</aside>
    </div>
  </div>
}
