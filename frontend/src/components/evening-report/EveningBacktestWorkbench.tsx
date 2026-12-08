import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, type IndexCode, type WaveMode } from '@/lib/api'
import { useCurrentUser } from '@/lib/auth'
import { cnDateFromUtc } from '@/lib/format'
import { useCollectorJob } from '@/lib/useCollectorJob'
import { QK } from '@/lib/queryKeys'
import { eveningControl } from './EveningFilters'
import { IndexWaveChart, indexNames, type WaveInterval } from './IndexWaveChart'
import { EveningBacktestResults } from './EveningBacktestResults'

function Select({ label, value, options, change }: { label: string; value: string; options: Record<string, string>; change: (v: string) => void }) {
  return <label className="grid gap-1 text-xs text-secondary">{label}<select className={eveningControl} value={value} onChange={e => change(e.target.value)}>
    {Object.entries(options).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></label>
}

export function AdjustWave(props: { initial: WaveInterval; onSaved: () => void }) {
  const { symbol, start, end, manualStart, manualEnd, pattern, wave } = props.initial
  const intervalKey = JSON.stringify([symbol, start, end, manualStart, manualEnd, pattern, wave])
  return <AdjustWaveForm key={intervalKey} {...props} />
}

function AdjustWaveForm({ initial, onSaved }: { initial: WaveInterval; onSaved: () => void }) {
  const client = useQueryClient()
  const [start, setStart] = useState(initial.manualStart ?? initial.start)
  const [end, setEnd] = useState(initial.manualEnd ?? initial.end)
  const [pattern, setPattern] = useState(initial.pattern ?? '推动')
  const [wave, setWave] = useState(initial.wave ?? '1')
  const labels = pattern === '推动' ? '12345' : ['箱体', '三角'].includes(pattern) ? 'ABCDE' : 'ABC'
  const save = useMutation({ mutationFn: (remove: boolean) => api.adjustIndexWave({ symbol: initial.symbol,
    start: remove ? initial.manualStart ?? start : start, end: remove ? initial.manualEnd ?? end : end,
    ...(!remove && initial.manualStart && initial.manualEnd && (start !== initial.manualStart || end !== initial.manualEnd)
      ? { previous_range: [initial.manualStart, initial.manualEnd] as [string, string] } : {}),
    pattern: remove ? null : pattern, wave: remove ? null : wave }),
    onSuccess: async () => { await Promise.all([QK.indexWaveRoot, QK.eveningBacktestRoot].map(queryKey => client.invalidateQueries({ queryKey }))); onSaved() } })
  return <details><summary className="cursor-pointer text-sm">人工微调 · {indexNames[initial.symbol]}</summary>
    <div className="my-2 flex flex-wrap items-end gap-2">
      <input aria-label="微调起日" className={eveningControl} type="date" value={start} onChange={e => setStart(e.target.value)} />
      <input aria-label="微调止日" className={eveningControl} type="date" value={end} onChange={e => setEnd(e.target.value)} />
      <Select label="形态" options={Object.fromEntries(['推动', '平台', '三角', '箱体', '锯齿', '破位'].map(v => [v, v]))} value={pattern} change={v => { setPattern(v); setWave(v === '推动' ? '1' : 'A') }} />
      <Select label="浪号" options={Object.fromEntries([...labels].map(v => [v, v]))} value={wave} change={setWave} />
      <button className={eveningControl} disabled={save.isPending || !start || !end || start > end} onClick={() => save.mutate(false)}>保存归因</button>
      <button className={eveningControl} disabled={save.isPending} onClick={() => save.mutate(true)}>撤销该区间微调</button>
    </div>{save.isError && <p role="alert">{save.error.message}</p>}{save.isSuccess && <p role="status">归因已更新</p>}</details>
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
  const [stopExit, setStopExit] = useState(false)
  const [track, setTrack] = useState<'all' | 'mainline' | 'gem_washout' | 'slow_climb'>('all')
  const [dimension, setDimension] = useState('wave')
  const [benchmark, setBenchmark] = useState('auto')
  const [support, setSupport] = useState('either')
  const [min, setMin] = useState('-4')
  const [max, setMax] = useState('2')
  const [segment, setSegment] = useState<WaveInterval | null>(null)
  const [jobId, setJobId] = useState('')
  const validDates = !!start && !!end && end >= start
  const validGap = basis !== 'next_open' || (min.trim() && max.trim() && Number(min) >= -100 && Number(max) >= Number(min))
  const params = { start, end, pool, basis, support, benchmark, dimension, mode,
    a_entry: aEntry, stop_exit: String(stopExit), track,
    gap_min: basis === 'next_open' ? String(Number(min) / 100) : '-0.04',
    gap_max: basis === 'next_open' ? String(Number(max) / 100) : '0.02',
    ...(segment ? { segment_start: segment.start, segment_end: segment.end } : {}) }
  const waves = useQuery({ queryKey: QK.indexWaves(start, end), queryFn: ({ signal }) => api.indexWaves(start, end, signal), enabled: !!user && validDates })
  const result = useQuery({ queryKey: QK.eveningBacktest(user?.id ?? '', params), queryFn: ({ signal }) => api.eveningBacktest(params, signal),
    enabled: !!user && validDates && !!validGap })
  const replay = useMutation({ mutationFn: () => api.replayEvening(start, end), onSuccess: r => setJobId(r.job_id) })
  const job = useCollectorJob(user?.role === 'admin' ? jobId : null, () => {
    void client.invalidateQueries({ queryKey: QK.eveningBacktestRoot })
  })
  const busy = job.running
  const replayResult = job.data?.result
  const warmupIssues = Object.entries(replayResult?.warmup_unavailable ?? {})
  const dimensions: Record<string, string> = { wave: '指数周期与浪号', track: '战术轨道', dip: '低吸档位', pool: '观察池', niche: '生态位', emotion: '波浪 × 情绪', appearance: '上榜连续性 × 个股波次' }
  if (pool === 'live') dimensions.star = '事前星标'
  return <section aria-label="晚报回测工作台" className="space-y-4 rounded-lg border border-border bg-surface p-4 sm:p-5">
    <div className="flex flex-wrap items-end gap-3">
      <Select label="样本池" options={{ live: '实盘定稿池', sandbox: '历史回放沙盒' }} value={pool} change={v => { setPool(v); if (v === 'sandbox' && dimension === 'star') setDimension('wave') }} />
      <label className="grid gap-1 text-xs text-secondary">报告起日<input className={eveningControl} type="date" value={start} onChange={e => { setStart(e.target.value); setSegment(null) }} /></label>
      <label className="grid gap-1 text-xs text-secondary">报告止日<input className={eveningControl} type="date" value={end} onChange={e => { setEnd(e.target.value); setSegment(null) }} /></label>
      <Select label="浪态口径" options={{ causal: '当日实时', retrospective: '事后归因' }} value={mode} change={v => { setMode(v as WaveMode); setSegment(null) }} />
      {pool === 'sandbox' && user?.role === 'admin' && <button className={eveningControl} disabled={!validDates || replay.isPending || busy} onClick={() => replay.mutate()}>回放所选区间</button>}
    </div>
    {pool === 'sandbox' && <p className="text-xs text-warning">采用当前概念快照回看，历史证券资格缺失时沿用当前维表。{user?.role !== 'admin' && '管理员可生成回放。'}</p>}
    {replay.isError && <p role="alert">{replay.error.message}</p>}
    {jobId && <p role="status" className="text-xs">{job.isError ? job.error.message : job.data?.error ?? (busy ? `正在回放 · ${job.data?.progress ?? 0}%` : replayResult ? `回放完成 · 已生成 ${replayResult.days ?? 0} 日，无法评价 ${Object.keys(replayResult.unavailable ?? {}).length} 日` : '回放完成')}</p>}
    {warmupIssues.length > 0 && <details className="text-xs"><summary>预热日资料缺口</summary>
      <ul>{warmupIssues.map(([day, reason]) => <li key={day}>{day} · {reason}</li>)}</ul></details>}
    {busy && <button className={eveningControl} disabled={job.cancel.isPending} onClick={job.cancel.mutate}>取消回放</button>}
    {job.cancel.isError && <p role="alert">{job.cancel.error?.message}</p>}
    {!validDates && <p role="alert">起日不能晚于止日。</p>}
    {waves.isLoading && <p role="status">正在读取指数波段…</p>}
    {waves.isError && <p role="alert">指数读取失败 · {waves.error.message}</p>}
    {waves.data && <div className="grid gap-3 lg:grid-cols-2">{(Object.keys(indexNames) as IndexCode[]).map(code =>
      <IndexWaveChart key={code} symbol={code} rows={waves.data[code]} mode={mode} selected={segment} onSelect={setSegment} />)}</div>}
    {segment && <div className="space-y-2 text-sm">{indexNames[segment.symbol]} · {segment.start} ～ {segment.end} · {segment.label} <button className="ml-2 text-accent" onClick={() => setSegment(null)}>清除波段筛选</button>
      {mode === 'retrospective' && user?.role === 'admin' && <AdjustWave initial={segment} onSaved={() => setSegment(null)} />}</div>}
    <div className="flex flex-wrap items-end gap-3 border-t border-border pt-4">
      <Select label="买入基准" value={basis} change={setBasis} options={{ auto: '按池自动选择', next_open: '次日开盘', support_touch: '触及支撑', report_close: '报告日收盘（观察）' }} />
      {basis === 'auto' && <Select label="A 池入场" value={aEntry} change={v => setAEntry(v as 'next_open' | 'intraday_5m_confirm')} options={{ next_open: '次日开盘', intraday_5m_confirm: '5分钟弱转强确认' }} />}
      {basis === 'next_open' && <><label className="grid gap-1 text-xs">开盘下限 %<input className={eveningControl + ' w-20'} type="number" value={min} onChange={e => setMin(e.target.value)} /></label>
        <label className="grid gap-1 text-xs">开盘上限 %<input className={eveningControl + ' w-20'} type="number" value={max} onChange={e => setMax(e.target.value)} /></label></>}
      {basis === 'support_touch' && <Select label="D 日支撑" options={{ either: '任一可用支撑先触达', ma10: 'MA10', bull_bear_line: '多空线' }} value={support} change={setSupport} />}
      <Select label="战术轨道" options={{ all: '全部轨道', mainline: '主线生态位轨', gem_washout: '创业板洗盘轨', slow_climb: '趋势慢爬轨' }} value={track} change={v => setTrack(v as 'all' | 'mainline' | 'gem_washout' | 'slow_climb')} />
      <Select label="指数对齐" options={{ auto: '按个股板块', ...indexNames, resonance: '双指数同向共振' }} value={benchmark} change={setBenchmark} />
      <Select label="切分维度" options={dimensions} value={dimension} change={setDimension} />
      <label className="flex min-h-10 items-center gap-2 text-xs text-secondary"><input type="checkbox" checked={stopExit} onChange={e => setStopExit(e.target.checked)} />T+1 路径止损对照</label>
    </div>
    {!validGap && <p role="alert">请核对开盘上下限。</p>}
    {result.isLoading && <p role="status">正在对齐交易日和行情…</p>}
    {result.isError && <p role="alert">{result.error.message} <button className="text-accent" onClick={() => void result.refetch()}>重试回测</button></p>}
    {result.data && validDates && validGap && <EveningBacktestResults data={result.data} support={basis === 'support_touch' || result.data.groups.some(g => g.touch_count > 0)} />}
  </section>
}
