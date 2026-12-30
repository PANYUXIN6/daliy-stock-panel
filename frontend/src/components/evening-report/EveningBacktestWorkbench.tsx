import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, type DipEntryMode, type WaveMode } from '@/lib/api'
import { useCurrentUser } from '@/lib/auth'
import { cnDateFromUtc } from '@/lib/format'
import { useCollectorJob } from '@/lib/useCollectorJob'
import { QK } from '@/lib/queryKeys'
import { eveningControl } from './EveningFilters'
import { indexNames } from './IndexWaveChart'
import { EveningBacktestResults } from './EveningBacktestResults'

function Select({ label, value, options, change }: { label: string; value: string; options: Record<string, string>; change: (v: string) => void }) {
  return <label className="grid gap-1 text-xs text-secondary">{label}<select className={eveningControl} value={value} onChange={e => change(e.target.value)}>
    {Object.entries(options).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></label>
}

export function EveningBacktestWorkbench() {
  const user = useCurrentUser()
  const client = useQueryClient()
  const [start, setStart] = useState(() => cnDateFromUtc(new Date(Date.now() - 89 * 86400000).toISOString()))
  const [end, setEnd] = useState(() => cnDateFromUtc(new Date().toISOString()))
  const [pool, setPool] = useState('live')
  const [mode, setMode] = useState<WaveMode>('causal')
  const [basis, setBasis] = useState('auto')
  const [aEntry, setAEntry] = useState<'next_open' | 'intraday_5m_confirm'>('next_open')
  const [dipEntry, setDipEntry] = useState<DipEntryMode>('intraday_dip_5m')
  const [stopExit, setStopExit] = useState(false)
  const [stopSlippageBps, setStopSlippageBps] = useState('25')
  const [pitOnly, setPitOnly] = useState(false)
  const [track, setTrack] = useState<'all' | 'mainline' | 'gem_washout' | 'slow_climb'>('all')
  const [dimension, setDimension] = useState('wave')
  const [benchmark, setBenchmark] = useState('auto')
  const [support, setSupport] = useState('either')
  const [min, setMin] = useState('-4')
  const [max, setMax] = useState('2')
  const [jobId, setJobId] = useState('')
  const validDates = !!start && !!end && end >= start
  const validGap = basis !== 'next_open' || (min.trim() && max.trim() && Number(min) >= -100 && Number(max) >= Number(min))
  const slippageNum = Number(stopSlippageBps)
  const validSlippage = stopSlippageBps.trim() !== '' && Number.isFinite(slippageNum) && slippageNum >= 0 && slippageNum <= 200
  const params = { start, end, pool, basis, support, benchmark, dimension, mode,
    a_entry: aEntry, dip_entry: dipEntry, stop_exit: String(stopExit),
    stop_slippage_bps: String(validSlippage ? slippageNum : 25),
    pit_only: String(pitOnly), track,
    gap_min: basis === 'next_open' ? String(Number(min) / 100) : '-0.04',
    gap_max: basis === 'next_open' ? String(Number(max) / 100) : '0.02' }
  const result = useQuery({ queryKey: QK.eveningBacktest(user?.id ?? '', params), queryFn: ({ signal }) => api.eveningBacktest(params, signal),
    enabled: !!user && validDates && !!validGap && validSlippage })
  const replay = useMutation({ mutationFn: () => api.replayEvening(start, end), onSuccess: r => setJobId(r.job_id) })
  const job = useCollectorJob(user?.role === 'admin' ? jobId : null, () => {
    void client.invalidateQueries({ queryKey: QK.eveningBacktestRoot })
  })
  const busy = job.running
  const replayResult = job.data?.result
  const warmupIssues = Object.entries(replayResult?.warmup_unavailable ?? {})
  const dimensions: Record<string, string> = { wave: '指数周期与浪号', track: '战术轨道', dip: '低吸档位', pool: '观察池', niche: '生态位', emotion: '波浪 × 情绪', appearance: '上榜连续性 × 个股波次' }
  return <section aria-label="晚报回测工作台" className="space-y-4 rounded-lg border border-border bg-surface p-4 sm:p-5">
    <div className="flex flex-wrap items-end gap-3">
      <Select label="样本池" options={{ live: '实盘定稿池', sandbox: '历史回放沙盒' }} value={pool} change={setPool} />
      <label className="grid gap-1 text-xs text-secondary">报告起日<input className={eveningControl} type="date" value={start} onChange={e => setStart(e.target.value)} /></label>
      <label className="grid gap-1 text-xs text-secondary">报告止日<input className={eveningControl} type="date" value={end} onChange={e => setEnd(e.target.value)} /></label>
      <Select label="浪态口径" options={{ causal: '当日实时', retrospective: '事后归因' }} value={mode} change={v => setMode(v as WaveMode)} />
      {pool === 'sandbox' && user?.role === 'admin' && <button className={eveningControl} disabled={!validDates || replay.isPending || busy} onClick={() => replay.mutate()}>回放所选区间</button>}
    </div>
    {pool === 'sandbox' && <p className="text-xs text-warning">优先使用点时概念分区回看，缺少点时分区时采用当前概念快照回看，历史证券资格缺失时沿用当前维表。{user?.role !== 'admin' && '管理员可生成回放。'}</p>}
    {replay.isError && <p role="alert">{replay.error.message}</p>}
    {jobId && <p role="status" className="text-xs">{job.isError ? job.error.message : job.data?.error ?? (busy ? `正在回放 · ${job.data?.progress ?? 0}%` : replayResult ? `回放完成 · 已生成 ${replayResult.days ?? 0} 日，无法评价 ${Object.keys(replayResult.unavailable ?? {}).length} 日` : '回放完成')}</p>}
    {warmupIssues.length > 0 && <details className="text-xs"><summary>预热日资料缺口</summary>
      <ul>{warmupIssues.map(([day, reason]) => <li key={day}>{day} · {reason}</li>)}</ul></details>}
    {busy && <button className={eveningControl} disabled={job.cancel.isPending} onClick={job.cancel.mutate}>取消回放</button>}
    {job.cancel.isError && <p role="alert">{job.cancel.error?.message}</p>}
    {!validDates && <p role="alert">起日不能晚于止日。</p>}
    <div className="flex flex-wrap items-end gap-3 border-t border-border pt-4">
      <Select label="买入基准" value={basis} change={setBasis} options={{ auto: '按池自动选择', next_open: '次日开盘', support_touch: '触及支撑', report_close: '报告日收盘（观察）' }} />
      {basis === 'auto' && <>
        <Select label="A 池入场" value={aEntry} change={v => setAEntry(v as 'next_open' | 'intraday_5m_confirm')} options={{ next_open: '次日开盘', intraday_5m_confirm: '5分钟弱转强确认' }} />
        <Select label="低吸池入场" value={dipEntry} change={v => setDipEntry(v as DipEntryMode)} options={{ intraday_dip_5m: '5m右侧确认', tail_1430: '14:30尾盘先手', support_touch: '支撑触线对照' }} />
      </>}
      {basis === 'next_open' && <><label className="grid gap-1 text-xs">开盘下限 %<input className={eveningControl + ' w-20'} type="number" value={min} onChange={e => setMin(e.target.value)} /></label>
        <label className="grid gap-1 text-xs">开盘上限 %<input className={eveningControl + ' w-20'} type="number" value={max} onChange={e => setMax(e.target.value)} /></label></>}
      {basis === 'support_touch' && <Select label="D 日支撑" options={{ either: '任一可用支撑先触达', ma10: 'MA10', bull_bear_line: '多空线' }} value={support} change={setSupport} />}
      <Select label="战术轨道" options={{ all: '全部轨道', mainline: '主线生态位轨', gem_washout: '创业板洗盘轨', slow_climb: '趋势慢爬轨' }} value={track} change={v => setTrack(v as 'all' | 'mainline' | 'gem_washout' | 'slow_climb')} />
      <Select label="指数对齐" options={{ auto: '按个股板块', ...indexNames, resonance: '双指数同向共振' }} value={benchmark} change={setBenchmark} />
      <Select label="切分维度" options={dimensions} value={dimension} change={setDimension} />
      <label className="flex min-h-10 items-center gap-2 text-xs text-secondary"><input type="checkbox" checked={stopExit} onChange={e => setStopExit(e.target.checked)} />T+1 路径止损对照</label>
      <label className="grid gap-1 text-xs text-secondary">止损滑点 (bps)<input className={eveningControl + ' w-24 font-mono'} type="number" min={0} max={200} step={5} value={stopSlippageBps} onChange={e => setStopSlippageBps(e.target.value)} /></label>
      <label className="flex min-h-10 items-center gap-2 text-xs text-secondary" title="仅纳入有当日或历史点时概念分区的零前视样本"><input type="checkbox" checked={pitOnly} onChange={e => setPitOnly(e.target.checked)} />仅点时样本 (PIT)</label>
    </div>
    {!validGap && <p role="alert">请核对开盘上下限。</p>}
    {!validSlippage && <p role="alert">止损滑点须在 0～200 bps 之间。</p>}
    {result.isLoading && <p role="status">正在对齐交易日和行情…</p>}
    {result.isError && <p role="alert">{result.error.message} <button className="text-accent" onClick={() => void result.refetch()}>重试回测</button></p>}
    {result.data && validDates && validGap && validSlippage && <EveningBacktestResults data={result.data} support={basis === 'support_touch' || result.data.groups.some(g => g.touch_count > 0)} />}
  </section>
}
