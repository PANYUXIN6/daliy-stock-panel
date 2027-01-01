import { useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { RefreshCw, RotateCcw } from 'lucide-react'
import { api, type EveningReport as Report, type EveningRecord, type EveningReportStatus, type IndexCode, type RecapPipelineSummary } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { eveningPerformanceQueryOptions, refreshEveningPerformance } from '@/lib/useSharedQueries'
import { useCurrentUser } from '@/lib/auth'
import { useCollectorJob } from '@/lib/useCollectorJob'
import { ExtensionSlot } from '@/extensions/ExtensionSlot'
import { PageHeader } from '@/components/PageHeader'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import { WatchlistAddMenu } from '@/components/WatchlistAddMenu'
import { EveningReportContent } from '@/components/evening-report/EveningReportContent'
import { EveningPersonalNav } from '@/components/evening-report/EveningPersonalNav'
import { IndexWaveChart, indexNames } from '@/components/evening-report/IndexWaveChart'

function shiftIsoDate(iso: string, days: number) {
  const value = new Date(`${iso}T00:00:00Z`)
  value.setUTCDate(value.getUTCDate() + days)
  return value.toISOString().slice(0, 10)
}

const panel = 'rounded-xl border border-border bg-surface p-4 sm:p-5'
const control = 'rounded border border-border bg-elevated px-3 py-2 text-xs text-foreground disabled:opacity-50'
const statuses: Record<string, string> = { waiting: '等待数据', ready: '可生成', generating: '生成中', published: '已发布', failed: '生成失败', cancelled: '已取消', unpublished: '未发布', missing: '归档暂不可读' }
function Status({ value }: { value: EveningReportStatus }) {
  return <div className="space-y-2 text-sm" role="status"><p className="font-medium">{value.date && `${value.date} · `}{statuses[value.status] ?? value.status}</p>{value.reason && <p>{value.reason}</p>}{value.progress !== undefined && <p>生成进度：{value.progress}%</p>}{!!value.missing_dependencies?.length && <p>{value.missing_dependencies.join('；')}</p>}{value.last_attempt_at && <p className="text-muted">最后尝试：{value.last_attempt_at}</p>}</div>
}

export function EveningReport() {
  const user = useCurrentUser()
  const qc = useQueryClient()
  const [searchParams, setSearchParams] = useSearchParams()
  const chosenDate = searchParams.get('date') ?? ''
  const version = searchParams.get('version') ?? ''
  const [submittedJob, setSubmittedJob] = useState<{ date: string; id: string } | null>(null)
  const [confirmRegen, setConfirmRegen] = useState(false)
  const pollIntervalForStatus = (st?: EveningReportStatus) => {
    if (!st) return false
    if (st.status === 'generating' || st.regenerating) return 2_000
    // 仅当日待发布阶段按 30s 兜底轮询；已定稿/历史/终态由 SSE data_updated(evening_report) 失效，不轮询
    if (st.status === 'waiting' || st.status === 'ready') return 30_000
    return false
  }
  const isDefaultMode = !chosenDate && !version
  const latest = useQuery({
    queryKey: QK.eveningReportStatus(),
    queryFn: ({ signal }) => api.eveningReportStatus('', signal),
    refetchInterval: query => {
      const st = query.state.data
      if (chosenDate && st?.date && chosenDate !== st.date) return false
      return pollIntervalForStatus(st)
    },
  })
  const defaultReport = useQuery({
    queryKey: QK.eveningReport('', ''),
    queryFn: async ({ signal }) => {
      const result = await api.eveningReport('', '', signal)
      if (result && 'records' in result && result.date) {
        qc.setQueryData(QK.eveningReport(result.date, ''), result)
      }
      return result
    },
    enabled: isDefaultMode,
  })
  const statusDay = chosenDate || latest.data?.date || ''
  const fallbackPreviousDate = !chosenDate && latest.data && latest.data.status !== 'published' ? (latest.data.latest_published_date ?? '') : ''
  const expectedReportDay = chosenDate || (latest.data?.status === 'published' ? latest.data.date : fallbackPreviousDate || latest.data?.date) || ''
  const reportDay = chosenDate
    || (latest.data ? expectedReportDay : (isDefaultMode ? (defaultReport.data?.date ?? '') : ''))
    || ''
  const expectedReportPublished = Boolean(
    latest.data && (latest.data.status === 'published' || Boolean(fallbackPreviousDate)),
  )
  const defaultReportMatchesExpected = Boolean(
    defaultReport.data
    && defaultReport.data.date === expectedReportDay
    && (!expectedReportPublished || 'records' in defaultReport.data || defaultReport.data.status === 'missing'),
  )
  const defaultReportValid = (!latest.data || !expectedReportDay)
    ? Boolean(defaultReport.data)
    : defaultReportMatchesExpected
  const defaultReportCoversDay = isDefaultMode && (
    !latest.data
    || !expectedReportDay
    || defaultReport.isLoading
    || defaultReport.isFetching
    || defaultReport.isError
    || defaultReportMatchesExpected
  )
  const datedReport = useQuery({
    queryKey: QK.eveningReport(reportDay, version),
    queryFn: ({ signal }) => api.eveningReport(reportDay, version, signal),
    enabled: Boolean(reportDay) && !defaultReportCoversDay,
  })
  const report = defaultReportCoversDay ? defaultReport : datedReport
  const reportPayload = defaultReportCoversDay
    ? (defaultReportValid ? defaultReport.data : (expectedReportDay ? datedReport.data : undefined))
    : datedReport.data
  const recapSummary = useQuery({
    queryKey: QK.recapPipelineSummary(reportDay),
    queryFn: () => api.recapPipelineSummary(reportDay),
    enabled: !!reportDay,
    staleTime: 15_000,
  })
  const selectedStatus = useQuery({
    queryKey: QK.eveningReportStatus(chosenDate),
    queryFn: ({ signal }) => api.eveningReportStatus(chosenDate, signal),
    enabled: !!chosenDate && chosenDate !== latest.data?.date,
    refetchInterval: query => pollIntervalForStatus(query.state.data),
  })
  const status = !chosenDate || chosenDate === latest.data?.date ? latest : selectedStatus
  const data = reportDay && reportPayload && 'records' in reportPayload ? reportPayload : undefined
  const displayStatus = reportDay && reportPayload?.status === 'missing'
    ? reportPayload as EveningReportStatus
    : status.data ?? (reportDay && reportPayload && !data ? reportPayload as EveningReportStatus : undefined)
  const refresh = () => { void qc.invalidateQueries({ queryKey: QK.eveningReportRoot }); void qc.invalidateQueries({ queryKey: QK.indexWaveRoot }); if (reportDay) void qc.invalidateQueries({ queryKey: QK.recapPipelineSummary(reportDay) }); if (user) void qc.invalidateQueries({ queryKey: QK.eveningPersonalRoot(user.id) }) }
  const job = useCollectorJob((submittedJob?.date === statusDay ? submittedJob.id : null) ?? (user?.role === 'admin' ? status.data?.job_id ?? null : null), refresh)
  const rebuild = useMutation({
    mutationFn: ({ date, force = false }: { date: string; force?: boolean }) => api.eveningReportRebuild(date, force),
    onSuccess: (result, vars) => {
      setConfirmRegen(false)
      setSubmittedJob(result.job_id ? { date: vars.date, id: result.job_id } : null)
      refresh()
    },
  })
  const canRegenerate = user?.role === 'admin' && (Boolean(data) || (Boolean(reportDay) && reportPayload?.status === 'missing')) && !version && !fallbackPreviousDate && status.data?.can_regenerate === true
  const regenBusy = rebuild.isPending || job.running || status.data?.status === 'generating' || status.data?.regenerating === true
  const needsForceOverwrite = status.data?.needs_force_overwrite === true
  function changeDate(value: string) {
    const next = new URLSearchParams(searchParams)
    next.delete('version')
    if (value) next.set('date', value)
    else next.delete('date')
    setSearchParams(next, { replace: true })
    setSubmittedJob(null)
    setConfirmRegen(false)
    rebuild.reset()
  }

  const defaultReportPendingValid = defaultReportCoversDay && !defaultReportValid && defaultReport.isFetching
  const loading = (!chosenDate && latest.isLoading && !data)
    || (Boolean(reportDay) && (report.isLoading || defaultReportPendingValid) && !data)
  const showingPrevious = Boolean(fallbackPreviousDate && data && displayStatus && displayStatus.status !== 'published')
  const showPublishedJobBanner = user?.role === 'admin' && (Boolean(data) || (Boolean(reportDay) && reportPayload?.status === 'missing')) && !fallbackPreviousDate && (
    rebuild.isError || job.running || status.data?.regenerating === true || job.isError || job.cancel.isError ||
    (submittedJob?.date === statusDay && Boolean(job.data) && job.data?.status !== 'succeeded')
  )
  return <div className="mx-auto min-w-0 max-w-[1600px] space-y-5 break-words p-4 pb-8 sm:p-6 sm:pb-10 lg:p-8">
    <PageHeader className="flex-col items-start px-0 pt-0 pb-4 sm:flex-row sm:items-center" title="每日晚报" right={
      <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
        <label className="min-w-0 flex-1 sm:flex-none"><span className="sr-only">报告日期</span><input aria-label="报告日期" type="date" className={`${control} h-9 w-full tabular-nums [color-scheme:light] dark:[color-scheme:dark] sm:w-auto`} value={reportDay} onChange={e => changeDate(e.target.value)} /></label>
        <button className={`${control} inline-flex h-9 shrink-0 items-center gap-1.5`} onClick={refresh} aria-label="刷新晚报" aria-busy={report.isFetching}><RefreshCw className={`h-3.5 w-3.5 ${report.isFetching ? 'motion-safe:animate-spin' : ''}`} aria-hidden="true" />刷新</button>
        {canRegenerate && (confirmRegen ? (
          <span className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded border border-amber-500/40 bg-amber-500/10 px-2.5 text-xs">
            <span className="text-amber-700 dark:text-amber-300">覆盖当日晚报？</span>
            <button type="button" className="rounded bg-amber-600 px-2 py-1 text-[11px] font-medium text-white disabled:opacity-50" disabled={regenBusy} onClick={() => rebuild.mutate({ date: statusDay, force: true })}>{rebuild.isPending ? '提交中…' : '确认'}</button>
            <button type="button" className="rounded border border-border bg-surface px-2 py-1 text-[11px] text-secondary hover:text-foreground" onClick={() => setConfirmRegen(false)}>取消</button>
          </span>
        ) : (
          <button
            type="button"
            className={`${control} inline-flex h-9 shrink-0 items-center gap-1.5`}
            disabled={regenBusy}
            title="按当前最新规则重新生成当日晚报（仅北京时间当日16:00-24:00可用）"
            onClick={() => { rebuild.reset(); setConfirmRegen(true) }}
          >
            <RotateCcw className={`h-3.5 w-3.5 ${regenBusy ? 'motion-safe:animate-spin' : ''}`} aria-hidden="true" />
            {regenBusy ? '重生成中…' : '重新生成'}
          </button>
        ))}
      </div>
    } />
    <EveningPersonalNav />
    {(report.isError || status.isError) && <div role="alert" className={`${panel} text-danger`}>读取失败：{report.error?.message ?? status.error?.message}<button className={`${control} ml-3`} onClick={refresh}>重试读取</button></div>}
    {showPublishedJobBanner && (
      <div role="status" className="flex flex-wrap items-center gap-3 rounded-lg border border-border bg-surface px-4 py-2.5 text-xs">
        {rebuild.isError && <span role="alert" className="text-danger">重生成提交失败：{rebuild.error.message}</span>}
        {(job.data || status.data?.regenerating) && (
          <span>
            重新生成当日晚报：{job.data?.outcome === 'cancelled' ? '已取消' : job.data?.status === 'failed' ? '失败' : '进行中'} · {job.data?.progress ?? status.data?.progress ?? 0}%
            {(job.message || status.data?.reason) ? ` · ${job.message || status.data?.reason}` : ''}
          </span>
        )}
        {job.data?.error && <span className="text-danger">{job.data.error}</span>}
        {job.running && <button type="button" className={`${control} ml-auto`} disabled={job.cancel.isPending} onClick={() => job.cancel.mutate()}>取消生成</button>}
        {(job.isError || job.cancel.isError) && <span role="alert" className="text-danger">任务操作失败：{job.error?.message ?? job.cancel.error?.message}</span>}
      </div>
    )}
    {loading && <div className={`${panel} animate-pulse`} role="status">正在读取 {reportDay || '最近交易日'} 晚报观察名单…</div>}
    {showingPrevious && displayStatus && (
      <div role="status" className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-border bg-surface px-4 py-2.5 text-xs text-secondary">
        <span className="font-medium text-foreground">当前展示上一份晚报（{data!.date}）</span>
        <span>· {displayStatus.date} {statuses[displayStatus.status] ?? displayStatus.status}</span>
        {displayStatus.progress !== undefined && <span>· {displayStatus.progress}%</span>}
        {displayStatus.reason && <span className="text-muted">· {displayStatus.reason}</span>}
      </div>
    )}
    {!showingPrevious && !loading && !(fallbackPreviousDate && report.isLoading) && displayStatus && (displayStatus.status !== 'published' || (!data && !report.isError)) && <section className={panel}><Status value={displayStatus} /></section>}
    {user?.role === 'admin' && (!data || Boolean(fallbackPreviousDate)) && status.data?.can_generate && <details className="rounded-lg border border-border px-4 py-3 text-xs"><summary className="cursor-pointer text-secondary">生成管理{job.running ? ' · 生成中' : ''}</summary>
      <div className="mt-3 space-y-3"><div className="flex flex-wrap items-center gap-3"><button className={control} disabled={rebuild.isPending || job.running || status.data?.status === 'generating'} onClick={() => rebuild.mutate({ date: statusDay, force: needsForceOverwrite })}>{rebuild.isPending ? '提交中…' : needsForceOverwrite ? '覆盖生成晚报' : '生成晚报'}</button><span className="text-muted">{needsForceOverwrite ? '当日已有旧口径或不可读归档，提交后将按现行规则覆盖发布（旧归档保留在磁盘）。' : '北京时间16:00后可准备正式数据并生成。发布后直接读取定稿。'}</span></div>
      {rebuild.isError && <p role="alert" className="text-danger">提交失败：{rebuild.error.message}</p>}
      {job.data && <div role="status">任务：{job.data.outcome === 'cancelled' ? '已取消' : job.data.status === 'succeeded' ? '已完成' : job.data.status === 'failed' ? '失败' : '生成中'} · {job.data.progress}% · {job.message}{job.data.error && <p className="text-danger">{job.data.error}</p>}{job.running && <button className={`${control} ml-3`} disabled={job.cancel.isPending} onClick={() => job.cancel.mutate()}>取消生成</button>}</div>}
      {(job.isError || job.cancel.isError) && <p role="alert" className="text-danger">任务操作失败：{job.error?.message ?? job.cancel.error?.message}</p>}
    </div></details>}
    {data && <ReportContent key={`${user?.id}:${data.date}:${data.version}`} report={data} recapSummary={recapSummary.data ?? null} />}
  </div>
}

type AddState = { pending: boolean; group: string | null; error?: string }
function ReportContent({ report, recapSummary }: { report: Report; recapSummary?: RecapPipelineSummary | null }) {
  const qc = useQueryClient()
  const user = useCurrentUser()
  const personalKey = QK.eveningPersonal(user?.id ?? '', report.date, report.version)
  const personal = useQuery({ ...eveningPerformanceQueryOptions, queryKey: personalKey,
    queryFn: ({ signal }) => api.eveningPersonal(report.date, report.version, signal), enabled: !!user,
    refetchInterval: query => query.state.data?.ready === false ? 5_000 : false })
  const waveStart = shiftIsoDate(report.date, -89)
  const waves = useQuery({ queryKey: QK.indexWaves(waveStart, report.date),
    queryFn: ({ signal }) => api.indexWaves(waveStart, report.date, signal) })
  const records = personal.data && personal.data.user_id === user?.id ? personal.data.records : []
  const [preview, setPreview] = useState<{ symbol: string; name?: string; list: { symbol: string; name: string }[] } | null>(null)
  const [adds, setAdds] = useState<Record<string, AddState>>({})
  // 同步锁避免重复点击改写自选加入信息。
  const inFlight = useRef(new Set<string>())
  const watchlist = useQuery({ queryKey: QK.watchlist, queryFn: api.watchlistList })
  const watched = new Set(watchlist.data?.symbols.map(s => s.symbol) ?? [])
  const add = async (row: EveningRecord, group: string | null) => {
    if (watched.has(row.symbol) || inFlight.current.has(row.symbol) || !watchlist.data) return
    inFlight.current.add(row.symbol)
    setAdds(previous => ({ ...previous, [row.symbol]: { pending: true, group } }))
    try {
      const result = await api.watchlistAdd(row.symbol, `每日晚报 ${report.trade_date}`, group)
      qc.setQueryData(QK.watchlist, result)
      await Promise.all([qc.invalidateQueries({ queryKey: QK.watchlist }), qc.invalidateQueries({ queryKey: ['watchlist-enriched'] })])
      setAdds(previous => ({ ...previous, [row.symbol]: { pending: false, group } }))
    } catch (error) { setAdds(previous => ({ ...previous, [row.symbol]: { pending: false, group, error: error instanceof Error ? error.message : '添加失败，请重试' } })) }
    finally { inFlight.current.delete(row.symbol) }
  }
  const open = (row: EveningRecord, list: EveningRecord[]) => setPreview({ symbol: row.symbol, name: row.name, list: list.map(r => ({ symbol: r.symbol, name: r.name })) })
  const actions = (row: EveningRecord, selected: EveningRecord[], closeDetails: () => void) => <div className="space-y-1 text-xs">
    <div className="flex flex-wrap gap-2"><button className={control} onClick={() => { closeDetails(); open(row, selected) }}>查看当前行情</button><WatchlistAddMenu disabled={watched.has(row.symbol) || adds[row.symbol]?.pending || !watchlist.data || watchlist.isError} preferredGroupId={adds[row.symbol]?.group} triggerClassName={control} onSelect={group => void add(row, group)} ariaLabel={`${row.name}加入自选`}>{watched.has(row.symbol) ? '已在自选' : adds[row.symbol]?.pending ? '添加中…' : '加入自选'}</WatchlistAddMenu>
      <span onClick={closeDetails}><ExtensionSlot name="evening-report.stock-actions" context={{ symbol: row.symbol, name: row.name, tradeDate: report.trade_date, selected: row.selected }} /></span>
    </div>
    {adds[row.symbol]?.error && <div role="alert" className="text-danger">{adds[row.symbol].error}<button className="ml-2 underline" onClick={() => void add(row, adds[row.symbol].group)}>按原分组重试</button></div>}
  </div>
  return <>
    {personal.isError && <p role="alert" className="text-sm text-danger">观察记录读取失败：{personal.error.message}<button className={`${control} ml-2`} onClick={() => void personal.refetch()}>重试读取</button></p>}
    <EveningReportContent waveBadges={<div aria-label="近90日指数波浪">
      {waves.isLoading && <p role="status" className="text-xs text-secondary">正在读取近 90 日指数波浪…</p>}
      {waves.isError && <p role="alert" className="text-xs text-danger">指数波浪读取失败：{waves.error.message}<button className={`${control} ml-2`} onClick={() => void waves.refetch()}>重试波浪图</button></p>}
      {waves.data && <div className="grid gap-3 lg:grid-cols-2">{(Object.keys(indexNames) as IndexCode[]).map(code =>
        <IndexWaveChart key={code} symbol={code} rows={waves.data[code] ?? []} asOf={report.date} />)}</div>}
    </div>} report={report} recapSummary={recapSummary} renderActions={actions} onOpenStock={open} personalRecords={records}
      onOpenDetails={user ? () => void refreshEveningPerformance(qc, personalKey) : undefined} />
    {watchlist.isError && <p role="alert" className="text-xs text-danger">自选状态加载失败，暂不能添加：{watchlist.error.message}<button className="ml-2 underline" onClick={() => void watchlist.refetch()}>重试加载自选</button></p>}
    <StockPreviewDialog symbol={preview?.symbol ?? null} name={preview?.name} navList={preview?.list} onNavigate={(symbol, name) => setPreview(previous => previous ? { ...previous, symbol, name } : null)} onClose={() => setPreview(null)} />
  </>
}
