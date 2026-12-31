import { Suspense, lazy, useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { motion, AnimatePresence } from 'framer-motion'
import {
  BookMarked, Calendar, RefreshCw, ChevronRight, AlertTriangle,
  Wand2, X, Trophy, ChevronDown, ChevronUp, Play, Send, Layers,
} from 'lucide-react'

import {
  api,
  type OverviewMarket,
  type DragonTigerStockItem,
  type StageId,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { cn } from '@/lib/cn'
import { fmtBigNum, fmtPct, fmtVolume, priceColorClass } from '@/lib/format'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import { boardTag } from '@/components/stock-table/primitives'
import { PageHeader } from '@/components/PageHeader'
import { toast } from '@/components/Toast'
import { usePreferences } from '@/lib/useSharedQueries'
import { useAiFeature } from '@/lib/useAiCredits'
import { AiCreditHint } from '@/components/AiCreditHint'
import { useCurrentUser } from '@/lib/auth'
import { PipelineStageCard } from '@/components/review/PipelineStageCard'
import {
  DEFAULT_PIPELINE_RUN_KEY,
  STAGE_IDS,
  cancelRecapPipelineRun,
  clearRecapPipelineRun,
  getStageFingerprint,
  isStageId,
  markRecapPipelineSyncBaseline,
  stageResultToRuntime,
  startRecapPipelineRerun,
  startRecapPipelineRun,
  type PipelineStageRuntime,
} from '@/lib/recapPipelineStore'
import { useRecapPipelineStore } from '@/lib/useRecapPipelineStore'

const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/

const MemoryPlaybookDrawer = lazy(() =>
  import('@/components/review/MemoryPlaybookDrawer').then(m => ({ default: m.MemoryPlaybookDrawer })),
)
const DistillDraftModal = lazy(() =>
  import('@/components/review/DistillDraftModal').then(m => ({ default: m.DistillDraftModal })),
)

const archiveQueryInstanceIds = new WeakMap<object, number>()
let nextArchiveQueryInstanceId = 1

function getArchiveQueryInstanceId(query: object | undefined): number | null {
  if (!query) return null
  let id = archiveQueryInstanceIds.get(query)
  if (id == null) {
    id = nextArchiveQueryInstanceId++
    archiveQueryInstanceIds.set(query, id)
  }
  return id
}

interface ArchiveQueryLike {
  state: {
    status: string
    fetchStatus: string
    isInvalidated: boolean
    error: unknown
    dataUpdateCount: number
  }
}

function hasPostTerminalArchiveRefresh(
  targetQuery: ArchiveQueryLike | undefined,
  terminalQueryId: number | null,
  terminalUpdateCount: number | null,
): boolean {
  if (!targetQuery || terminalUpdateCount === null) return false
  const state = targetQuery.state
  if (
    state.status !== 'success'
    || state.fetchStatus !== 'idle'
    || state.isInvalidated
    || state.error != null
  ) {
    return false
  }
  const currentQueryId = getArchiveQueryInstanceId(targetQuery)
  if (terminalQueryId === null || currentQueryId !== terminalQueryId) {
    return state.dataUpdateCount > 0
  }
  return state.dataUpdateCount > terminalUpdateCount
}

// ================================================================
// 涨跌幅格式化(注意单位差异)
// overview 的 indices.change_pct / breadth.up_pct / seal_rate / *_pct / emotion.score
//   都是【已是百分比值】(如 1.2 表示 1.2%),直接 toFixed 即可,不要 *100。
// ================================================================
function fmtPctAlready(v: number | null | undefined, digits = 2, withSign = false): string {
  if (v == null || Number.isNaN(v)) return '—'
  const sign = withSign && v > 0 ? '+' : ''
  return `${sign}${v.toFixed(digits)}%`
}
// A 股惯例: 强势=红, 弱式=绿(对齐 Dashboard scoreColor)
function scoreColor(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '#71717A'
  if (v >= 70) return '#F04438'
  if (v >= 55) return '#FB923C'
  if (v >= 45) return '#F59E0B'
  if (v >= 30) return '#84CC16'
  return '#12B76A'
}

// 归档时刻格式化为 MM-DD HH:mm
function fmtArchivedAt(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const mm = String(d.getMonth() + 1).padStart(2, '0')
  const dd = String(d.getDate()).padStart(2, '0')
  const hh = String(d.getHours()).padStart(2, '0')
  const mi = String(d.getMinutes()).padStart(2, '0')
  return `${mm}-${dd} ${hh}:${mi}`
}

export function Review() {
  const isAdmin = useCurrentUser()?.role === 'admin'
  const [searchParams, setSearchParams] = useSearchParams()
  const [showMemoryDrawer, setShowMemoryDrawer] = useState(false)
  const [showDistillModal, setShowDistillModal] = useState(false)
  const [pipelineFocus, setPipelineFocus] = useState('')
  const [expandedAudits, setExpandedAudits] = useState<Partial<Record<StageId, boolean>>>(() => {
    const stageParam = searchParams.get('stage')
    return isStageId(stageParam) ? { [stageParam]: true } : {}
  })
  const [highlightedStage, setHighlightedStage] = useState<StageId | null>(() => {
    const stageParam = searchParams.get('stage')
    return isStageId(stageParam) ? stageParam : null
  })
  const quota = useAiFeature('market_recap', isAdmin)
  const qc = useQueryClient()

  const [manualDate, setManualDate] = useState<string | null>(() => {
    const param = searchParams.get('date')
    return param && ISO_DATE_RE.test(param) ? param : null
  })

  const urlDateParam = searchParams.get('date')
  const urlStageParam = searchParams.get('stage')

  useEffect(() => {
    if (urlDateParam && ISO_DATE_RE.test(urlDateParam)) {
      setManualDate(urlDateParam)
    }
    if (isStageId(urlStageParam)) {
      setExpandedAudits(prev => (prev[urlStageParam] ? prev : { ...prev, [urlStageParam]: true }))
      setHighlightedStage(urlStageParam)
    }
  }, [urlDateParam, urlStageParam])

  const selectPipelineDate = useCallback((nextDate: string) => {
    if (!ISO_DATE_RE.test(nextDate)) return
    setManualDate(nextDate)
    setHighlightedStage(null)
    setSearchParams(prev => {
      const next = new URLSearchParams(prev)
      next.set('date', nextDate)
      next.delete('stage')
      return next
    }, { replace: true })
  }, [setSearchParams])

  // 四步白盒复盘查询：通过只读 /init 一次性拉取日期、市场摘要、归档与龙虎榜，严格区分「用户主动选择的日期 (manualDate)」与「后端确认的默认交易日 (confirmedDefaultDate)」
  const initScopeKey = manualDate ?? '__default__'
  const initQueryKey = useMemo(() => QK.recapInit(manualDate ?? undefined), [manualDate])
  const [mountedInitScope, setMountedInitScope] = useState<string | null>(null)
  const initQuery = useQuery({
    queryKey: initQueryKey,
    queryFn: async () => {
      const res = await api.recapInit(manualDate ?? undefined)
      if (res.resolved_date && ISO_DATE_RE.test(res.resolved_date) && res.dragon_tiger) {
        qc.setQueryData(QK.dragonTiger(res.resolved_date), res.dragon_tiger)
      }
      return res
    },
    staleTime: 10_000,
    refetchOnMount: true,
  })
  useEffect(() => {
    setMountedInitScope(initScopeKey)
  }, [initScopeKey])
  const defaultTradeDate = useMemo(() => {
    const candidate = initQuery.data?.default_date
    return candidate && ISO_DATE_RE.test(candidate) ? candidate : null
  }, [initQuery.data])
  const isConfirmingDefaultDate = !manualDate && (
    initQuery.isPending
    || initQuery.isFetching
    || (mountedInitScope !== initScopeKey && initQuery.isStale)
  )
  const isDefaultDateError = !manualDate
    && !isConfirmingDefaultDate
    && (initQuery.isError || !defaultTradeDate)
  const confirmedDefaultDate = (!isConfirmingDefaultDate && !initQuery.isError)
    ? defaultTradeDate
    : null
  const confirmedTargetDate = manualDate ?? confirmedDefaultDate
  const pipelineStore = useRecapPipelineStore()
  const viewDate = confirmedTargetDate
    ?? (
      !manualDate
      && mountedInitScope === initScopeKey
      && defaultTradeDate
      && Boolean(pipelineStore.runsByDate[defaultTradeDate])
        ? defaultTradeDate
        : null
    )
  const pipelineRunKey = viewDate ?? DEFAULT_PIPELINE_RUN_KEY
  const publicationDate = viewDate ?? undefined
  const matchedInit = viewDate && initQuery.data && initQuery.data.resolved_date === viewDate
    ? initQuery.data
    : null

  const directPipelineRun = pipelineStore.runsByDate[pipelineRunKey] ?? null
  const defaultKeyRun = pipelineRunKey !== DEFAULT_PIPELINE_RUN_KEY
    ? pipelineStore.runsByDate[DEFAULT_PIPELINE_RUN_KEY] ?? null
    : null
  const matchesDefaultKeyRun = Boolean(
    !directPipelineRun
    && defaultKeyRun
    && (
      defaultKeyRun.phase === 'running'
        ? (!manualDate || defaultKeyRun.asOf === viewDate || (confirmedDefaultDate != null && manualDate === confirmedDefaultDate))
        : (!manualDate && (defaultKeyRun.asOf === viewDate || defaultKeyRun.asOf === DEFAULT_PIPELINE_RUN_KEY))
    ),
  )
  const activePipelineRunKey = matchesDefaultKeyRun ? DEFAULT_PIPELINE_RUN_KEY : pipelineRunKey
  const livePipelineRun = directPipelineRun ?? (matchesDefaultKeyRun ? defaultKeyRun : null)
  const runningOtherDates = useMemo(
    () => Object.entries(pipelineStore.runsByDate)
      .filter(([key, r]) => (
        r.phase === 'running'
        && key !== activePipelineRunKey
        && key !== pipelineRunKey
        && r.asOf !== viewDate
      ))
      .map(([, r]) => r.asOf),
    [pipelineStore.runsByDate, activePipelineRunKey, pipelineRunKey, viewDate],
  )
  const pipelineArchiveData = matchedInit?.archive
  const pipelineArchive = pipelineArchiveData?.status === 'ok'
    ? pipelineArchiveData.archive
    : null
  const pipelineScorecard = pipelineArchiveData?.status === 'ok'
    ? (pipelineArchiveData.scorecard ?? null)
    : null
  const isPipelineRunning = livePipelineRun?.phase === 'running'
  const archiveQuery = viewDate
    ? qc.getQueryCache().find({ queryKey: initQueryKey, exact: true })
    : undefined
  const archiveQueryState = archiveQuery?.state
  const isArchiveConfirming = Boolean(confirmedTargetDate) && (
    initQuery.isPending
    || initQuery.isFetching
    || (mountedInitScope !== initScopeKey && initQuery.isStale)
  )
  const isArchiveBaselineError = Boolean(confirmedTargetDate)
    && !isArchiveConfirming
    && initQuery.isError
  const isArchiveBaselineReady = Boolean(confirmedTargetDate)
    && !isArchiveConfirming
    && initQuery.isSuccess
    && !initQuery.isError
    && !archiveQueryState?.isInvalidated
    && pipelineArchiveData != null
  const startBlockedReason = isConfirmingDefaultDate
    ? '正在确认最新可用交易日…'
    : isDefaultDateError
      ? '解析最新可用交易日失败，请重试或手动选择日期'
      : !confirmedTargetDate
        ? '请先确认研判日期'
        : isArchiveConfirming
          ? '正在加载该日归档状态…'
          : isArchiveBaselineError
            ? '加载该日归档状态失败，请先刷新重试'
            : !isArchiveBaselineReady
              ? '正在确认该日归档状态…'
              : null
  const canStartNewPipelineTask = Boolean(confirmedTargetDate) && isArchiveBaselineReady

  const archiveRefreshedAfterRun = Boolean(
    pipelineArchive
    && initQuery.isSuccess
    && !initQuery.isError
    && !initQuery.isFetching
    && livePipelineRun
    && livePipelineRun.phase !== 'running'
    && livePipelineRun.streamClosed
    && livePipelineRun.finalStatus !== null
    && hasPostTerminalArchiveRefresh(
      archiveQuery,
      livePipelineRun.terminalArchiveQueryId,
      livePipelineRun.terminalArchiveUpdateCount,
    ),
  )

  useEffect(() => {
    if (archiveRefreshedAfterRun && livePipelineRun) {
      clearRecapPipelineRun(activePipelineRunKey)
      if (livePipelineRun.asOf && livePipelineRun.asOf !== activePipelineRunKey) {
        clearRecapPipelineRun(livePipelineRun.asOf)
      }
    }
  }, [archiveRefreshedAfterRun, livePipelineRun, activePipelineRunKey])

  const canServerStageSupersedeFreshSlice = useCallback((stage: StageId): boolean => {
    if (!pipelineArchive || !pipelineArchive.stages?.[stage]) return false
    if (!livePipelineRun || !livePipelineRun.baselineKnown) return false
    return getStageFingerprint(pipelineArchive.stages[stage]) !== livePipelineRun.baselineStageFingerprints[stage]
  }, [pipelineArchive, livePipelineRun])

  const displayedStages = useMemo<Record<StageId, PipelineStageRuntime>>(() => {
    const out = {} as Record<StageId, PipelineStageRuntime>
    for (const stage of STAGE_IDS) {
      if (livePipelineRun?.phase === 'running') {
        out[stage] = livePipelineRun.stages[stage]
      } else if (livePipelineRun && !archiveRefreshedAfterRun) {
        if (livePipelineRun.phase === 'error') {
          if (livePipelineRun.finalStatus !== null) {
            out[stage] = livePipelineRun.stages[stage].status !== 'idle'
              ? livePipelineRun.stages[stage]
              : stageResultToRuntime(pipelineArchive?.stages?.[stage])
          } else if (livePipelineRun.stages[stage].hasFreshSlice && !canServerStageSupersedeFreshSlice(stage)) {
            out[stage] = livePipelineRun.stages[stage]
          } else if (pipelineArchive) {
            out[stage] = stageResultToRuntime(pipelineArchive.stages?.[stage])
          } else {
            out[stage] = livePipelineRun.stages[stage]
          }
        } else if (livePipelineRun.phase === 'done') {
          out[stage] = livePipelineRun.stages[stage].status !== 'idle'
            ? livePipelineRun.stages[stage]
            : stageResultToRuntime(pipelineArchive?.stages?.[stage])
        } else {
          out[stage] = stageResultToRuntime(pipelineArchive?.stages?.[stage])
        }
      } else {
        out[stage] = stageResultToRuntime(pipelineArchive?.stages?.[stage])
      }
    }
    return out
  }, [livePipelineRun, pipelineArchive, archiveRefreshedAfterRun, canServerStageSupersedeFreshSlice])

  // 命中 URL ?stage= 参数后，待卡片渲染完成自动滚动定位
  useEffect(() => {
    if (!highlightedStage) return
    if (!pipelineArchive && !livePipelineRun) return
    const el = document.getElementById(`recap-stage-${highlightedStage}`)
    el?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
  }, [highlightedStage, pipelineArchive, livePipelineRun])

  const prefs = usePreferences()
  const feishuConfigured = !!(prefs.data?.feishu_webhook_url)
  const wecomConfigured = !!(prefs.data?.wecom_webhook_url)
  const customConfigured = !!(prefs.data?.custom_webhook_url)
  const emailConfigured = !!(
    prefs.data?.email_smtp_config?.host
    && prefs.data.email_smtp_config.from_address
    && prefs.data.email_smtp_config.to_addresses.length
    && (!prefs.data.email_smtp_config.username || prefs.data.email_smtp_password_set)
  )
  const reviewPushChannels = prefs.data?.review_push_channels ?? []
  const pushMut = useMutation({
    mutationFn: api.updateReviewPush,
    onSuccess: async (_data, vars) => {
      await qc.invalidateQueries({ queryKey: QK.preferences })
      toast(vars.length === 0 ? '已关闭复盘推送' : '已更新复盘推送渠道', 'success')
    },
    onError: () => { /* request() 已 toast */ },
  })
  function togglePushChannel(ch: string) {
    const next = reviewPushChannels.includes(ch)
      ? reviewPushChannels.filter(c => c !== ch)
      : [...reviewPushChannels, ch]
    pushMut.mutate(next)
  }

  // ===== 四步白盒复盘操作 =====
  const recapAutoRunEnabled = Boolean(prefs.data?.recap_pipeline_auto_run?.enabled)
  const autoRunMut = useMutation({
    mutationFn: (enabled: boolean) => api.updateRecapPipelineAutoRun(enabled),
    onSuccess: data => {
      qc.invalidateQueries({ queryKey: QK.preferences })
      toast(data.enabled ? '已开启盘后自动四步研判' : '已关闭盘后自动四步研判', 'success')
    },
    onError: () => { /* request() 已 toast */ },
  })

  const pushPipelineMut = useMutation({
    mutationFn: (date: string) => api.recapPipelinePush(date),
    onSuccess: res => {
      if (res.pushed) {
        const sentCount = res.channels.filter(c => c.status === 'sent').length
        toast(`已推送复盘简报（${sentCount || res.channels.length} 个渠道）`, 'success')
      } else if (res.channels.length === 0) {
        toast('请先在本页选择推送渠道')
      } else {
        toast('复盘简报推送失败，请检查渠道配置', 'error')
      }
    },
    onError: () => { /* request() 已 toast */ },
  })

  const syncPipelineQueries = useCallback(async (
    runKey: string,
    resolvedAsOf: string,
    status: 'completed' | 'partial' | 'failed' | null,
    sourceInitKey: readonly unknown[],
  ) => {
    const targetDate = (resolvedAsOf && ISO_DATE_RE.test(resolvedAsOf))
      ? resolvedAsOf
      : (runKey && ISO_DATE_RE.test(runKey) ? runKey : null)
    const preRefreshQuery = qc.getQueryCache().find({ queryKey: sourceInitKey, exact: true })
    const preRefreshQueryId = getArchiveQueryInstanceId(preRefreshQuery)
    const preRefreshUpdateCount = preRefreshQuery?.state.dataUpdateCount ?? 0
    if (status === 'completed' || status === 'partial' || status === 'failed') {
      markRecapPipelineSyncBaseline(runKey, preRefreshUpdateCount, preRefreshQueryId)
      if (resolvedAsOf && resolvedAsOf !== runKey) {
        markRecapPipelineSyncBaseline(resolvedAsOf, preRefreshUpdateCount, preRefreshQueryId)
      }
    }
    const invalidations: Promise<unknown>[] = [
      qc.invalidateQueries({ queryKey: QK.recapInitRoot }),
      qc.invalidateQueries({ queryKey: QK.recapPipelineDates }),
    ]
    if (targetDate) {
      invalidations.push(qc.invalidateQueries({ queryKey: QK.recapPipelineArchive(targetDate) }))
    }
    if (resolvedAsOf && ISO_DATE_RE.test(resolvedAsOf)) {
      invalidations.push(qc.invalidateQueries({ queryKey: QK.recapPipelineSummary(resolvedAsOf) }))
    }
    if (runKey && ISO_DATE_RE.test(runKey) && runKey !== targetDate) {
      invalidations.push(qc.invalidateQueries({ queryKey: QK.recapPipelineArchive(runKey) }))
    }
    await Promise.all(invalidations)
    if (status === 'completed' || status === 'partial' || status === 'failed') {
      const targetQueryAfter = qc.getQueryCache().find({ queryKey: sourceInitKey, exact: true })
      const archiveRefreshed = hasPostTerminalArchiveRefresh(
        targetQueryAfter,
        preRefreshQueryId,
        preRefreshUpdateCount,
      )
      if (archiveRefreshed) {
        clearRecapPipelineRun(runKey)
        if (resolvedAsOf && resolvedAsOf !== runKey) {
          clearRecapPipelineRun(resolvedAsOf)
        }
      }
    }
  }, [qc])

  const handleRunPipeline = useCallback(() => {
    if (!isAdmin || isPipelineRunning || !canStartNewPipelineTask || !confirmedTargetDate || !quota.available) return
    const targetDate = confirmedTargetDate
    const runKey = targetDate
    const sourceInitKey = initQueryKey
    const onDone = (resolvedAsOf: string, status: 'completed' | 'partial' | 'failed' | null) => {
      syncPipelineQueries(runKey, resolvedAsOf, status, sourceInitKey).catch(() => { /* 静默 */ })
    }
    void startRecapPipelineRun(targetDate, pipelineFocus, onDone, {
      baselineKnown: true,
      baselineArchive: pipelineArchive,
      baselineArchiveData: pipelineArchiveData,
      baselineArchiveUpdatedAt: initQuery.dataUpdatedAt,
    })
  }, [
    isAdmin,
    isPipelineRunning,
    canStartNewPipelineTask,
    confirmedTargetDate,
    quota.available,
    pipelineFocus,
    pipelineArchive,
    pipelineArchiveData,
    initQuery.dataUpdatedAt,
    initQueryKey,
    syncPipelineQueries,
  ])

  const handleRerunStage = useCallback((stage: StageId) => {
    if (!isAdmin || isPipelineRunning || !canStartNewPipelineTask || !confirmedTargetDate || !quota.available) return
    const targetDate = confirmedTargetDate
    const sourceInitKey = initQueryKey
    void startRecapPipelineRerun(targetDate, stage, {
      focus: pipelineFocus,
      seedArchive: pipelineArchive,
      baselineKnown: true,
      baselineArchiveData: pipelineArchiveData,
      baselineArchiveUpdatedAt: initQuery.dataUpdatedAt,
      onDone: (resolvedAsOf, status) => {
        syncPipelineQueries(targetDate, resolvedAsOf, status, sourceInitKey).catch(() => { /* 静默 */ })
      },
    })
  }, [
    isAdmin,
    isPipelineRunning,
    canStartNewPipelineTask,
    confirmedTargetDate,
    quota.available,
    pipelineArchive,
    pipelineArchiveData,
    initQuery.dataUpdatedAt,
    initQueryKey,
    pipelineFocus,
    syncPipelineQueries,
  ])

  const displayDate = viewDate ?? '最新交易日'
  const data = matchedInit?.publication?.published ? matchedInit.publication.overview : null
  const [previewSymbol, setPreviewSymbol] = useState<string | null>(null)

  return (
    <>
      <PageHeader
        title="AI 复盘"
        className="flex-wrap"
        titleExtra={<span className="text-xs text-secondary">四步白盒研判</span>}
        subtitle={`${displayDate}${data?.emotion ? ` · 情绪 ${data.emotion.label}` : ''}`}
        right={
          <div className="flex flex-wrap items-center justify-end gap-1.5">
            <button
              type="button"
              onClick={() => setShowMemoryDrawer(true)}
              className="inline-flex items-center gap-1 rounded-btn border border-border bg-elevated px-2.5 py-1 text-[11px] text-secondary transition-colors hover:text-foreground"
            >
              <BookMarked className="h-3 w-3" />
              长期记忆卡
            </button>
            {isAdmin && (
              <button
                type="button"
                onClick={() => setShowDistillModal(true)}
                disabled={!quota.available}
                title={quota.reason || '从外部复盘文本提炼记忆卡草稿'}
                className="inline-flex items-center gap-1 rounded-btn border border-border bg-elevated px-2.5 py-1 text-[11px] text-secondary transition-colors hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
              >
                <Wand2 className="h-3 w-3" />
                复盘蒸馏
              </button>
            )}
            {isAdmin && (
              <div className="inline-flex items-center gap-1.5 rounded-btn border border-border bg-elevated px-2 py-1 text-[11px] text-secondary">
                <span>盘后自动研判</span>
                <button
                  type="button"
                  role="switch"
                  aria-label="盘后自动研判开关"
                  aria-checked={recapAutoRunEnabled}
                  disabled={autoRunMut.isPending || (!recapAutoRunEnabled && !quota.available)}
                  title={!recapAutoRunEnabled && !quota.available ? (quota.reason || '请先配置 AI API Key') : '晚报发布后自动执行四步白盒研判（仅落盘不推送）'}
                  onClick={() => autoRunMut.mutate(!recapAutoRunEnabled)}
                  className={cn(
                    'relative inline-flex h-4 w-7 shrink-0 items-center rounded-full transition-colors disabled:cursor-not-allowed disabled:opacity-50',
                    recapAutoRunEnabled ? 'bg-accent' : 'bg-border',
                  )}
                >
                  <span className={cn(
                    'inline-block h-3 w-3 transform rounded-full bg-white transition-transform',
                    recapAutoRunEnabled ? 'translate-x-3.5' : 'translate-x-0.5',
                  )} />
                </button>
              </div>
            )}
            <button
              type="button"
              onClick={() => {
                void initQuery.refetch()
              }}
              disabled={initQuery.isFetching}
              className="inline-flex items-center gap-1 rounded-btn border border-border bg-elevated px-2 py-1 text-[11px] text-secondary transition-colors hover:text-foreground disabled:opacity-50"
              title="刷新市场与归档数据"
            >
              <RefreshCw className={cn('h-3 w-3', initQuery.isFetching && 'animate-spin')} />
              刷新
            </button>
            {isAdmin && (
              <button
                type="button"
                onClick={handleRunPipeline}
                disabled={isPipelineRunning || !canStartNewPipelineTask || !quota.available}
                title={startBlockedReason ?? (quota.reason || undefined)}
                className={cn(
                  'inline-flex items-center gap-1.5 rounded-btn px-3.5 py-1.5 text-xs font-medium transition-all disabled:cursor-not-allowed disabled:opacity-50',
                  isPipelineRunning
                    ? 'border border-accent/40 bg-accent/10 text-accent'
                    : 'bg-accent text-white shadow-sm shadow-accent/25 hover:bg-accent/90',
                )}
              >
                {isPipelineRunning ? (
                  <><RefreshCw className="h-3.5 w-3.5 animate-spin" />研判中…</>
                ) : (
                  <><Play className="h-3.5 w-3.5" />运行四步研判</>
                )}
              </button>
            )}
          </div>
        }
      />

      <div className="min-h-full bg-[radial-gradient(circle_at_15%_-5%,rgba(59,130,246,0.10),transparent_30%),radial-gradient(circle_at_85%_5%,rgba(139,92,246,0.08),transparent_30%)] px-4 py-4 sm:px-6">
        <div className="mx-auto max-w-[1280px] space-y-3">
          {isAdmin && <AiCreditHint feature="market_recap" />}

          {viewDate && (initQuery.isLoading ? (
            <div className="flex h-24 items-center justify-center text-sm text-muted">加载市场摘要…</div>
          ) : initQuery.isError ? (
            <div className="rounded-card border border-border bg-surface p-6 text-sm text-danger">市场摘要加载失败，请重试</div>
          ) : !data ? (
            <div className="rounded-card border border-border bg-surface p-6 text-center text-sm text-muted">该日市场摘要尚未发布</div>
          ) : (
            <MarketSummaryBar data={data} />
          ))}
          {data && <DragonTigerCard date={publicationDate} onOpenStock={setPreviewSymbol} />}

          {/* 日期选择与归档快捷切换栏 */}
          <div className="flex flex-wrap items-center gap-2 rounded-card border border-border bg-surface/80 px-3.5 py-2.5">
            <div className="inline-flex items-center gap-1.5 text-xs text-secondary">
              <Calendar className="h-3.5 w-3.5 text-accent" />
              <span>研判日期</span>
            </div>
            <input
              type="date"
              aria-label="选择研判日期"
              value={viewDate ?? ''}
              onChange={e => {
                if (e.target.value) selectPipelineDate(e.target.value)
              }}
              className="rounded-btn border border-border bg-base px-2.5 py-1 font-mono text-xs text-foreground focus:border-accent/50 focus:outline-none"
            />
            <select
              aria-label="已归档日期快捷选择"
              value={viewDate && (initQuery.data?.dates ?? []).includes(viewDate) ? viewDate : ''}
              onChange={e => {
                if (e.target.value) selectPipelineDate(e.target.value)
              }}
              className="rounded-btn border border-border bg-base px-2.5 py-1 text-xs text-foreground focus:border-accent/50 focus:outline-none"
            >
              <option value="">
                {(initQuery.data?.dates?.length ?? 0) > 0
                  ? `已归档日期 (${initQuery.data!.dates.length})`
                  : '暂无历史归档（可直接选日运行）'}
              </option>
              {(initQuery.data?.dates ?? []).map(d => (
                <option key={d} value={d}>{d}</option>
              ))}
            </select>
            {pipelineArchive && (
              <span className="font-mono text-[10px] text-muted">
                更新于 {fmtArchivedAt(pipelineArchive.updated_at)}
              </span>
            )}
            {isPipelineRunning && isAdmin && (
              <button
                type="button"
                onClick={() => {
                  cancelRecapPipelineRun(activePipelineRunKey)
                  void qc.invalidateQueries({ queryKey: QK.recapInitRoot })
                  if (viewDate) {
                    void qc.invalidateQueries({ queryKey: QK.recapPipelineArchive(viewDate) })
                  }
                }}
                className="ml-auto inline-flex items-center gap-1 rounded-btn border border-border bg-elevated px-2.5 py-1 text-[11px] text-secondary hover:text-foreground"
              >
                <X className="h-3 w-3" />
                取消本次运行
              </button>
            )}
          </div>

          {/* 后台其他日期运行提示（按 asOf 隔离） */}
          {runningOtherDates.length > 0 && (
            <div className="flex flex-wrap items-center gap-2 rounded-btn border border-accent/30 bg-accent/10 px-3 py-2 text-xs text-accent">
              <RefreshCw className="h-3.5 w-3.5 animate-spin" />
              <span>
                后台正在运行其他日期的四步研判：
                {runningOtherDates.map(d => (d === DEFAULT_PIPELINE_RUN_KEY ? '最新交易日' : d)).join('、')}
              </span>
              <button
                type="button"
                onClick={() => {
                  const target = runningOtherDates[0]
                  if (ISO_DATE_RE.test(target)) {
                    selectPipelineDate(target)
                  } else {
                    setManualDate(null)
                    setHighlightedStage(null)
                    setSearchParams(prev => {
                      const next = new URLSearchParams(prev)
                      next.delete('date')
                      next.delete('stage')
                      return next
                    }, { replace: true })
                  }
                }}
                className="ml-auto font-medium underline hover:opacity-80"
              >
                切换查看
              </button>
            </div>
          )}

          {/* 管理员单次研判关注点 */}
          {isAdmin && (
            <div className="flex items-center gap-2 rounded-card border border-border bg-surface/80 px-3.5 py-2 transition-colors focus-within:border-accent/40">
              <Wand2 className="h-3.5 w-3.5 shrink-0 text-accent" />
              <input
                value={pipelineFocus}
                onChange={e => setPipelineFocus(e.target.value)}
                placeholder="可选：为本次研判或单步重跑补充关注点"
                className="min-w-0 flex-1 bg-transparent text-xs text-foreground outline-none placeholder:text-muted/60"
              />
              {pipelineFocus && (
                <button
                  type="button"
                  onClick={() => setPipelineFocus('')}
                  className="text-xs text-muted hover:text-foreground"
                >
                  清除
                </button>
              )}
            </div>
          )}

          {/* 无晚报降级提示 */}
          {pipelineArchive && (pipelineArchive.degraded_without_evening_report || !pipelineArchive.evening_report_available) && (
            <div className="flex items-center gap-2 rounded-btn border border-warning/35 bg-warning/10 px-3 py-2 text-xs text-warning">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span>目标日尚未发布现行晚报定稿，环节 3–4 已按盘眼与主线快照降级研判（缺少的个股预期差字段置空）。</span>
            </div>
          )}

          {/* 全局流级错误提示 */}
          {livePipelineRun?.phase === 'error' && !archiveRefreshedAfterRun && livePipelineRun.error && (
            <div className="flex items-start gap-2 rounded-btn border border-danger/35 bg-danger/10 px-3 py-2.5 text-xs text-danger">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
              <span className="flex-1 break-words">{livePipelineRun.error}</span>
            </div>
          )}

          {/* 主内容区：确认默认日 / 默认日失败 / 加载归档 / 错误 / 空归档 / 四步卡片 */}
          {!manualDate && isConfirmingDefaultDate && !livePipelineRun ? (
            <div className="flex h-36 items-center justify-center gap-2 rounded-card border border-border bg-surface/80 text-xs text-muted">
              <RefreshCw className="h-4 w-4 animate-spin text-accent" />
              正在确认最新可用交易日…
            </div>
          ) : !manualDate && isDefaultDateError && !livePipelineRun ? (
            <div className="rounded-card border border-danger/30 bg-surface/80 p-6 text-center text-xs text-danger">
              解析最新可用交易日失败，请重试或手动选择日期
              <button
                type="button"
                onClick={() => void initQuery.refetch()}
                className="ml-2 text-accent underline"
              >
                重试
              </button>
            </div>
          ) : initQuery.isLoading && !livePipelineRun ? (
            <div className="flex h-36 items-center justify-center gap-2 rounded-card border border-border bg-surface/80 text-xs text-muted">
              <RefreshCw className="h-4 w-4 animate-spin text-accent" />
              加载 {confirmedTargetDate ?? '最新交易日'} 四步白盒研判归档…
            </div>
          ) : initQuery.isError && !livePipelineRun ? (
            <div className="rounded-card border border-danger/30 bg-surface/80 p-6 text-center text-xs text-danger">
              加载四步白盒研判归档失败，请重试
              <button
                type="button"
                onClick={() => void initQuery.refetch()}
                className="ml-2 text-accent underline"
              >
                重试
              </button>
            </div>
          ) : !pipelineArchive && !livePipelineRun ? (
            <div className="flex flex-col items-center justify-center gap-3 rounded-card border border-border bg-surface/80 px-6 py-12 text-center">
              <div className="grid h-14 w-14 place-items-center rounded-2xl border border-accent/30 bg-accent/10">
                <Layers className="h-7 w-7 text-accent" />
              </div>
              <div className="text-sm font-semibold text-foreground">
                {confirmedTargetDate ?? '最新交易日'} 暂无四步白盒研判归档
              </div>
              <p className="max-w-md text-xs leading-relaxed text-secondary">
                四步白盒研判按「指数与风格真伪 → 投机异动生态 → 分支主线证伪 → 核心股预期差」四步独立上下文执行，每步可审计客观数据切片与冻结记忆卡快照。
              </p>
              {isAdmin ? (
                <div className="mt-1 flex flex-wrap items-center justify-center gap-2">
                  <button
                    type="button"
                    onClick={handleRunPipeline}
                    disabled={isPipelineRunning || !canStartNewPipelineTask || !quota.available}
                    title={startBlockedReason ?? (quota.reason || undefined)}
                    className="inline-flex items-center gap-1.5 rounded-btn bg-accent px-4 py-2 text-xs font-medium text-white hover:bg-accent/90 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    <Play className="h-3.5 w-3.5" />
                    立即运行 {confirmedTargetDate ?? '最新交易日'} 四步研判
                  </button>
                  {!quota.available && (
                    <Link to="/settings?tab=ai" className="text-xs text-accent underline">
                      前往配置 AI Key
                    </Link>
                  )}
                </div>
              ) : (
                <p className="text-[11px] text-muted">
                  仅管理员可触发四步研判；你可以切换已归档日期查看历史结论，或打开「长期记忆卡」只读浏览规则库。
                </p>
              )}
            </div>
          ) : (
            <>
              <div className="space-y-3">
                {STAGE_IDS.map((stage, idx) => {
                  const upstreamDone = idx === 0 || STAGE_IDS.slice(0, idx).every(prev => displayedStages[prev].status === 'done')
                  const canRerun = canStartNewPipelineTask && upstreamDone
                  const rerunDisabledReason = startBlockedReason ?? (
                    upstreamDone ? null : '上游环节尚未完成归档，暂不可单步重跑'
                  )
                  return (
                    <PipelineStageCard
                      key={stage}
                      stage={stage}
                      data={displayedStages[stage]}
                      scorecard={!isPipelineRunning && (!livePipelineRun || archiveRefreshedAfterRun) ? pipelineScorecard : null}
                      isAdmin={isAdmin}
                      aiAvailable={quota.available}
                      aiDisabledReason={quota.reason}
                      canRerun={canRerun}
                      rerunDisabledReason={rerunDisabledReason}
                      isRunningAny={isPipelineRunning}
                      auditExpanded={Boolean(expandedAudits[stage])}
                      onAuditExpandedChange={next => setExpandedAudits(prev => ({ ...prev, [stage]: next }))}
                      onRerun={handleRerunStage}
                      onOpenStock={setPreviewSymbol}
                      highlighted={highlightedStage === stage}
                    />
                  )
                })}
              </div>

              {/* 底部管理员推送简报栏 */}
              {isAdmin && pipelineArchive && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-card border border-border bg-surface/80 px-4 py-3">
                  <div className="text-xs text-secondary">
                    将 <span className="font-mono font-medium text-foreground">{viewDate ?? pipelineArchive.as_of}</span> 四步白盒研判简报推送至已配置的复盘通知渠道（飞书 / 企微 / 邮件 / Webhook）
                  </div>
                  <button
                    type="button"
                    onClick={() => pushPipelineMut.mutate(viewDate ?? pipelineArchive.as_of)}
                    disabled={pushMut.isPending || pushPipelineMut.isPending || isPipelineRunning}
                    className="inline-flex items-center gap-1.5 rounded-btn border border-accent/40 bg-accent/10 px-3.5 py-1.5 text-xs font-medium text-accent transition-colors hover:bg-accent/20 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    {pushPipelineMut.isPending ? (
                      <><RefreshCw className="h-3.5 w-3.5 animate-spin" />推送中…</>
                    ) : (
                      <><Send className="h-3.5 w-3.5" />推送复盘简报</>
                    )}
                  </button>
                </div>
              )}
            </>
          )}

          {isAdmin && (
            <details className="rounded-card border border-border bg-surface/80 px-4 py-3 text-xs text-secondary">
              <summary className="cursor-pointer">推送渠道（已选 {reviewPushChannels.length} 个）</summary>
              <p className="mt-2">
                四步研判简报需手动推送。除邮件外，所选渠道也用于晚报盘中简报。
                <Link to="/settings?tab=monitoring&highlight=webhooks" className="ml-1 text-accent hover:underline">
                  配置通知渠道
                </Link>
              </p>
              <div className="mt-2 flex flex-wrap gap-3">
                {([
                  ['feishu', '飞书', feishuConfigured],
                  ['wecom', '企业微信', wecomConfigured],
                  ['custom', 'Webhook', customConfigured],
                  ['email', '邮件', emailConfigured],
                ] as const).map(([channel, name, configured]) => (
                  <label key={channel} className="inline-flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={reviewPushChannels.includes(channel)}
                      disabled={!prefs.data || pushMut.isPending || pushPipelineMut.isPending}
                      onChange={() => togglePushChannel(channel)}
                    />
                    {name}
                    {!configured && <span className="text-warning">未配置</span>}
                  </label>
                ))}
              </div>
            </details>
          )}
        </div>
      </div>

      {showMemoryDrawer && (
        <Suspense fallback={<div role="status" className="fixed inset-0 z-50 flex items-center justify-center bg-black/30"><div className="rounded-card border border-border bg-surface px-4 py-2 text-xs text-muted">加载记忆卡库…</div></div>}>
          <MemoryPlaybookDrawer
            open={showMemoryDrawer}
            isAdmin={isAdmin}
            aiAvailable={quota.available}
            aiDisabledReason={quota.reason}
            onOpenDistill={() => setShowDistillModal(true)}
            onClose={() => setShowMemoryDrawer(false)}
          />
        </Suspense>
      )}

      {isAdmin && showDistillModal && (
        <Suspense fallback={<div role="status" className="fixed inset-0 z-50 flex items-center justify-center bg-black/30"><div className="rounded-card border border-border bg-surface px-4 py-2 text-xs text-muted">加载蒸馏弹窗…</div></div>}>
          <DistillDraftModal
            open={showDistillModal}
            isAdmin={isAdmin}
            aiAvailable={quota.available}
            aiDisabledReason={quota.reason}
            onClose={() => setShowDistillModal(false)}
          />
        </Suspense>
      )}

      {/* 个股日 K 详情 (龙虎榜单点击打开) */}
      <StockPreviewDialog
        symbol={previewSymbol}
        triggerInfo={null}
        onClose={() => setPreviewSymbol(null)}
      />
    </>
  )
}

// ================================================================
// 市场摘要条 —— 复盘页的轻量上下文(非重复看板)
// 仅一行:三大指数涨跌 · 情绪分 · 涨停结构 · 成交额
// 详细数据请去 Dashboard 看,这里只给四步研判提供背景参照
// ================================================================
// 指数简称映射:全称太长(上证指数/深证成指/创业板指/科创综指)摘要条放不下,统一缩成单字
const INDEX_SHORT: Record<string, string> = {
  '上证指数': '上', '深证成指': '深', '创业板指': '创', '科创综指': '科', '科创50': '科',
}
function indexShort(name?: string | null, symbol?: string): string {
  if (!name) return symbol ?? '—'
  return INDEX_SHORT[name] ?? (name.replace(/指数|成指|A股|综指|50/g, '').slice(0, 2) || name.slice(0, 1))
}

function MarketSummaryBar({ data }: { data: OverviewMarket }) {
  const score = data.emotion?.score ?? null
  const emoColor = scoreColor(score)
  const indices = (data.indices ?? []).slice(0, 4)

  return (
    <div className="flex flex-nowrap items-center gap-x-5 overflow-x-auto rounded-card border border-border bg-surface/80 px-4 py-2.5 [&>*]:shrink-0">
      {/* 情绪分(带色徽章)—— 复盘的核心定调 */}
      <div className="flex items-center gap-2">
        <span
          className="grid h-8 w-8 shrink-0 place-items-center rounded font-mono text-xs font-bold tabular-nums"
          style={{ color: emoColor, backgroundColor: `${emoColor}1a` }}
        >
          {score ?? '—'}
        </span>
        <div className="leading-tight">
          <div className="text-[11px] font-medium text-foreground">{data.emotion?.label ?? '情绪'}</div>
          <div className="text-[9px] text-secondary">自定义环境参考分</div>
        </div>
      </div>

      <div className="hidden h-7 w-px bg-border sm:block" />

      {/* 四大指数(简称:上深创科)*/}
      <div className="flex flex-nowrap items-center gap-x-2.5 [&>*]:shrink-0">
        {indices.map(idx => (
          <div key={idx.symbol} className="flex items-center gap-1">
            <span className="text-[11px] text-secondary">{indexShort(idx.name, idx.symbol)}</span>
            <span className={cn('font-mono text-[11px] font-semibold tabular-nums', priceColorClass(idx.change_pct))}>
              {fmtPctAlready(idx.change_pct, 2, true)}
            </span>
          </div>
        ))}
      </div>

      <div className="hidden h-7 w-px bg-border sm:block" />

      {/* 涨跌结构 */}
      <div className="flex items-center gap-1.5 text-[11px]">
        <span className="text-secondary">涨跌</span>
        <span className="font-mono font-semibold text-bull">{data.breadth?.up ?? 0}</span>
        <span className="text-muted">/</span>
        <span className="font-mono font-semibold text-bear">{data.breadth?.down ?? 0}</span>
      </div>

      {/* 涨停结构 */}
      <div className="flex items-center gap-1.5 text-[11px]">
        <span className="text-secondary">涨停</span>
        <span className="font-mono font-semibold text-bull">{data.limit?.limit_up ?? 0}</span>
        <span className="text-secondary">封板 {(data.limit?.seal_rate ?? 0).toFixed(0)}%</span>
      </div>

      {/* 成交额 */}
      <div className="flex items-center gap-1.5 text-[11px]">
        <span className="text-secondary">成交</span>
        <span className="font-mono font-semibold text-foreground">{fmtBigNum(data.amount?.total)}</span>
      </div>
    </div>
  )
}

// ================================================================
// 龙虎榜卡片 (fuyao 专有) —— 资金动向上下文, 市场摘要条之下
// 视觉对齐 MarketSummaryBar: 8x8 徽章 + rounded-card + surface 底。
// 收起态: 奖杯徽章头部 + 净买/机构 Top3 排名药丸;
// 展开态: 分段式三榜 tab, 股票表净买额带比例条, 游资席位带奖牌。
// 状态: 当日未发布自动显示上一期 (fallback_prev); fuyao 未配置降级提示。
// ================================================================
type _DtTabKey = 'all' | 'org' | 'hot_money'
const _DT_TABS: { key: _DtTabKey; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'org', label: '机构' },
  { key: 'hot_money', label: '游资' },
]

function _dtSorted(items: DragonTigerStockItem[], key: 'net_value' | 'org_net_value', asc = false): DragonTigerStockItem[] {
  const s = [...items].sort((a, b) => (b[key] ?? -Infinity) - (a[key] ?? -Infinity))
  return asc ? s.reverse() : s
}

/** 排名序号色: 前三用暖色系奖牌感, 其余弱化 */
function _rankCls(idx: number): string {
  if (idx === 0) return 'bg-amber-500/20 text-amber-400'
  if (idx === 1) return 'bg-zinc-400/15 text-zinc-300'
  if (idx === 2) return 'bg-orange-700/20 text-orange-400/90'
  return 'bg-elevated text-muted/70'
}

function _DtPill({ item, idx, value, onOpenStock }: {
  item: DragonTigerStockItem
  idx: number
  value: number | null | undefined
  onOpenStock: (s: string) => void
}) {
  return (
    <button
      type="button"
      onClick={() => onOpenStock(item.thscode)}
      className="group inline-flex items-center gap-1.5 rounded-full border border-border/60 bg-elevated/40 py-0.5 pl-0.5 pr-2.5 transition-all hover:border-accent/40 hover:bg-elevated/70"
      title={`查看 ${item.name ?? item.thscode} · 净买 ${fmtVolume(value ?? null)}`}
    >
      <span className={cn('grid h-[18px] w-[18px] min-w-[18px] place-items-center rounded-full font-mono text-[9px] font-bold leading-none', _rankCls(idx))}>
        {idx + 1}
      </span>
      <span className="text-[11px] text-foreground/90 transition-colors group-hover:text-accent">
        {item.name ?? item.thscode}
      </span>
      {(() => { const b = boardTag(item.thscode); return b && (
        <span className={`inline-flex items-center rounded border px-1 text-[8px] font-bold leading-tight ${b.color}`}>
          {b.label}
        </span>
      ) })()}
      <span className={cn('font-mono text-[10px] tabular-nums', priceColorClass(value ?? null))}>
        {fmtVolume(value ?? null)}
      </span>
    </button>
  )
}

function _DtSummaryRow({ label, items, pick, onOpenStock }: {
  label?: string
  items: DragonTigerStockItem[]
  pick: (i: DragonTigerStockItem) => number | null | undefined
  onOpenStock: (s: string) => void
}) {
  if (!items.length) return null
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
      {/* 固定宽度标签槽: 无标签行(净卖)也占位, 保证四行药丸左缘对齐 */}
      <span className="flex w-16 shrink-0">
        {label && (
          <span className="rounded-full bg-base/70 px-2 py-0.5 text-[9px] font-medium tracking-wide text-muted">
            {label}
          </span>
        )}
      </span>
      {items.map((i, idx) => (
        <_DtPill key={`${i.thscode}-${idx}`} item={i} idx={idx} value={pick(i)} onOpenStock={onOpenStock} />
      ))}
    </div>
  )
}

/** 可排序列 key — 与 DragonTigerStockItem 数值字段对应 */
type _DtSortKey = 'change' | 'net_value' | 'net_rate' | 'org_net_value' | 'buy_value' | 'sell_value'

/** 排序表头: 点击切换列/方向, 箭头指示当前排序 (hover 才显隐未激活箭头) */
function _DtTh({ label, sortKey, sort, onSort, className }: {
  label: string
  sortKey: _DtSortKey
  sort: { key: _DtSortKey; desc: boolean }
  onSort: (k: _DtSortKey) => void
  className?: string
}) {
  const active = sort.key === sortKey
  return (
    <button
      type="button"
      onClick={() => onSort(sortKey)}
      className={cn('inline-flex items-center gap-0.5 transition-colors hover:text-foreground', active && 'text-foreground', className)}
    >
      {label}
      {active ? (
        sort.desc
          ? <ChevronDown className="h-2.5 w-2.5 opacity-80" />
          : <ChevronUp className="h-2.5 w-2.5 opacity-80" />
      ) : (
        <ChevronDown className="h-2.5 w-2.5 opacity-0 transition-opacity group-hover:opacity-40" />
      )}
    </button>
  )
}

function _DtStockTable({ items, tab, onOpenStock }: {
  items: DragonTigerStockItem[]
  tab: _DtTabKey
  onOpenStock: (s: string) => void
}) {
  const isOrg = tab === 'org'
  const [sort, setSort] = useState<{ key: _DtSortKey; desc: boolean }>({ key: isOrg ? 'org_net_value' : 'net_value', desc: true })
  const onSort = (k: _DtSortKey) =>
    setSort(s => (s.key === k ? { key: k, desc: !s.desc } : { key: k, desc: true }))
  const sorted = [...items].sort((a, b) => {
    const av = a[sort.key] ?? null
    const bv = b[sort.key] ?? null
    if (av == null && bv == null) return 0
    if (av == null) return 1 // 空值恒垫底, 不随方向翻转
    if (bv == null) return -1
    return (av - bv) * (sort.desc ? -1 : 1)
  })
  const maxAbs = Math.max(1e-12, ...items.map(i => Math.abs(i.net_value ?? 0)))
  return (
    <div className="overflow-hidden rounded-btn border border-border/60">
      {/* 表头 */}
      <div className={cn(
        'group flex items-center gap-2 bg-elevated/50 px-2.5 py-1.5 text-[9px] font-medium uppercase tracking-wider text-muted/70',
      )}>
        <span className="w-5 shrink-0 text-center">#</span>
        <span className="w-14 shrink-0"><_DtTh label="涨跌幅" sortKey="change" sort={sort} onSort={onSort} /></span>
        <span className="min-w-0 flex-1">股票</span>
        <span className="w-24 shrink-0"><_DtTh label="净买额" sortKey="net_value" sort={sort} onSort={onSort} className="w-full justify-end" /></span>
        <span className="w-14 shrink-0"><_DtTh label="占比" sortKey="net_rate" sort={sort} onSort={onSort} className="w-full justify-end" /></span>
        {isOrg && <span className="w-20 shrink-0"><_DtTh label="机构净买" sortKey="org_net_value" sort={sort} onSort={onSort} className="w-full justify-end" /></span>}
        <span className="w-20 shrink-0"><_DtTh label="买入额" sortKey="buy_value" sort={sort} onSort={onSort} className="w-full justify-end" /></span>
        <span className="w-20 shrink-0"><_DtTh label="卖出额" sortKey="sell_value" sort={sort} onSort={onSort} className="w-full justify-end" /></span>
        <span className="w-11 shrink-0 text-right">榜期</span>
      </div>
      {sorted.map((i, idx) => {
        const barPct = Math.max(2, Math.min(100, (Math.abs(i.net_value ?? 0) / maxAbs) * 100))
        const positive = (i.net_value ?? 0) >= 0
        return (
          <button
            key={`${i.thscode}-${i.range_days ?? 1}`}
            type="button"
            onClick={() => onOpenStock(i.thscode)}
            className="flex w-full items-center gap-2 border-t border-border/30 px-2.5 py-2 text-left text-[11px] transition-colors hover:bg-accent/[0.05]"
            title={`查看 ${i.name ?? i.thscode} 详情`}
          >
            <span className={cn('w-5 shrink-0 text-center font-mono text-[9px] tabular-nums', idx < 3 ? 'text-amber-400/90' : 'text-muted/50')}>
              {idx + 1}
            </span>
            <span className={cn('w-14 shrink-0 font-mono tabular-nums', priceColorClass(i.change ?? null))}>
              {fmtPct(i.change ?? null, 1)}
            </span>
            <span className="min-w-0 flex-1">
              <span className="text-foreground">{i.name ?? '—'}</span>
              <span className="ml-1.5 font-mono text-[9px] text-muted">{i.ticker ?? i.thscode}</span>
              {(() => { const b = boardTag(i.thscode); return b && (
                <span className={`ml-1 inline-flex items-center rounded border px-1 text-[8px] font-bold leading-tight ${b.color}`}>
                  {b.label}
                </span>
              ) })()}
              {i.hot_rank != null && i.hot_rank > 0 && i.hot_rank <= 99 && (
                <span
                  className={cn(
                    'ml-1.5 inline-flex items-center rounded px-1 text-[8px] font-medium leading-tight',
                    i.hot_rank <= 10
                      ? 'border border-amber-500/30 bg-amber-500/10 text-amber-500'
                      : 'border border-border bg-elevated/50 text-muted/80',
                  )}
                  title={`同花顺人气第 ${i.hot_rank} 名`}
                >
                  人气{i.hot_rank}
                </span>
              )}
            </span>
            {/* 净买额: 比例条 + 数值 (红买绿卖, 长度=绝对值占榜首比例) */}
            <span className="relative w-24 shrink-0">
              <span
                aria-hidden
                className={cn(
                  'absolute inset-y-[3px] right-0 rounded-[3px]',
                  positive ? 'bg-bull/10' : 'bg-bear/10',
                )}
                style={{ width: `${barPct}%` }}
              />
              <span className={cn('relative block text-right font-mono tabular-nums', priceColorClass(i.net_value ?? null))}>
                {fmtVolume(i.net_value ?? null)}
              </span>
            </span>
            <span className="w-14 shrink-0 text-right font-mono tabular-nums text-secondary">
              {i.net_rate == null ? '—' : `${(i.net_rate * 100).toFixed(1)}%`}
            </span>
            {isOrg && (
              <span className={cn('w-20 shrink-0 text-right font-mono tabular-nums', priceColorClass(i.org_net_value ?? null))}>
                {fmtVolume(i.org_net_value ?? null)}
              </span>
            )}
            <span className="w-20 shrink-0 text-right font-mono tabular-nums text-muted">{fmtVolume(i.buy_value ?? null)}</span>
            <span className="w-20 shrink-0 text-right font-mono tabular-nums text-muted">{fmtVolume(i.sell_value ?? null)}</span>
            <span className="w-11 shrink-0 text-right">
              <span className={cn(
                'inline-flex rounded px-1 text-[8px] leading-tight',
                i.range_days === 3
                  ? 'border border-sky-500/25 bg-sky-500/10 text-sky-400/90'
                  : 'border border-border/60 bg-elevated/50 text-muted/80',
              )}>
                {i.range_days === 3 ? '3日' : '当日'}
              </span>
            </span>
          </button>
        )
      })}
    </div>
  )
}

function _DtSeatList({ seats, onOpenStock }: {
  seats: { name?: string | null; buying?: number | null; rows?: DragonTigerStockItem[] | null }[]
  onOpenStock: (s: string) => void
}) {
  if (!seats.length) {
    return <p className="py-4 text-center text-[11px] text-muted">本期无游资上榜数据</p>
  }
  return (
    <div className="grid gap-1.5">
      {seats.map((s, idx) => (
        <div
          key={`${s.name}-${idx}`}
          className="flex items-start gap-2.5 rounded-btn border border-border/50 bg-elevated/30 px-2.5 py-2 transition-colors hover:border-accent/25"
        >
          <span className={cn('grid h-5 w-5 shrink-0 place-items-center rounded-full font-mono text-[9px] font-bold leading-none', _rankCls(idx))}>
            {idx + 1}
          </span>
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-0.5">
              <span className="text-[11px] font-medium text-foreground" title={s.name ?? ''}>{s.name ?? '—'}</span>
              <span className={cn('font-mono text-[10px] tabular-nums', priceColorClass(s.buying ?? null))}>
                {fmtVolume(s.buying ?? null)}
              </span>
            </div>
            <div className="mt-1 flex min-w-0 flex-wrap items-center gap-1.5">
              {(s.rows ?? []).map(r => (
                <button
                  key={`${s.name}-${r.thscode}`}
                  type="button"
                  onClick={() => onOpenStock(r.thscode)}
                  className="inline-flex items-baseline gap-1.5 rounded-full border border-border/60 bg-surface/60 px-2 py-0.5 text-[10px] transition-all hover:border-accent/40 hover:text-accent"
                  title={`查看 ${r.name ?? r.thscode} 详情`}
                >
                  <span>{r.name ?? r.thscode}</span>
                  {(() => { const b = boardTag(r.thscode); return b && (
                    <span className={`inline-flex items-center self-center rounded border px-1 text-[8px] font-bold leading-tight ${b.color}`}>
                      {b.label}
                    </span>
                  ) })()}
                  <span className={cn('font-mono text-[9px] tabular-nums', priceColorClass(r.hot_money_item_net_value ?? r.net_value ?? null))}>
                    {fmtVolume(r.hot_money_item_net_value ?? r.net_value ?? null)}
                  </span>
                </button>
              ))}
            </div>
          </div>
        </div>
      ))}
    </div>
  )
}

/** 追高风险阈值: 60日回测高开≥5%子集当日开盘买 -1.97% (温和高开才是名单 alpha 来源) */

function DragonTigerCard({ date, onOpenStock }: {
  date?: string
  onOpenStock: (symbol: string) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const [tab, setTab] = useState<_DtTabKey>('all')
  const q = useQuery({
    queryKey: QK.dragonTiger(date),
    queryFn: () => api.dragonTiger(date),
    staleTime: 5 * 60_000,
    retry: 1,
  })
  const d = q.data

  if (q.isLoading) {
    return (
      <div className="flex items-center gap-3 rounded-card border border-border bg-surface/80 px-4 py-3">
        <span className="grid h-8 w-8 shrink-0 animate-pulse place-items-center rounded bg-elevated">
          <Trophy className="h-4 w-4 text-muted/50" />
        </span>
        <div className="flex items-center gap-2">
          <span className="h-3 w-14 animate-pulse rounded-full bg-elevated/80" />
          <span className="h-3 w-24 animate-pulse rounded-full bg-elevated/60" />
          <span className="h-3 w-20 animate-pulse rounded-full bg-elevated/40" />
        </div>
      </div>
    )
  }

  // fuyao 未配置: 显式降级提示 (不用死区块, 给配置入口)
  if (d?.state === 'source_unavailable') {
    return (
      <div className="flex items-center gap-3 rounded-card border border-dashed border-border bg-surface/50 px-4 py-3">
        <span className="grid h-8 w-8 shrink-0 place-items-center rounded bg-elevated/60">
          <Trophy className="h-4 w-4 text-muted/50" />
        </span>
        <span className="text-[11px] text-muted">龙虎榜需要 fuyao 数据源 (同花顺特色数据)</span>
        <Link to="/settings?tab=data-sources" className="ml-auto inline-flex items-center gap-0.5 text-[10px] text-accent hover:underline">
          前往配置 <ChevronRight className="h-3 w-3" />
        </Link>
      </div>
    )
  }

  // 拉取失败: 轻提示 + 重试 (不占复盘页视觉重量)
  if (!d || d.state === 'no_data') {
    return (
      <div className="flex items-center gap-3 rounded-card border border-border bg-surface/50 px-4 py-3">
        <span className="grid h-8 w-8 shrink-0 place-items-center rounded bg-elevated/60">
          <Trophy className="h-4 w-4 text-muted/50" />
        </span>
        <span className="text-[11px] text-muted">龙虎榜暂不可用{d?.message ? ` (${d.message.slice(0, 40)})` : ''}</span>
        <button onClick={() => q.refetch()} className="ml-auto text-[10px] text-accent hover:underline">重试</button>
      </div>
    )
  }

  const allItems = d.all?.stock_items ?? []
  const orgItems = d.org?.stock_items ?? []
  const seats = d.hot_money?.hot_money_items ?? []
  const topBuy = _dtSorted(allItems.filter(i => (i.net_value ?? 0) > 0), 'net_value').slice(0, 5)
  const topOrg = _dtSorted(orgItems, 'org_net_value').slice(0, 5)
  const topSell = _dtSorted(allItems.filter(i => (i.net_value ?? 0) < 0), 'net_value', true).slice(0, 5)
  const botOrg = _dtSorted(orgItems.filter(i => (i.org_net_value ?? 0) < 0), 'org_net_value', true).slice(0, 5)
  const isFallback = d.state === 'fallback_prev'

  return (
    <div className="rounded-card border border-border bg-surface/80">
      {/* 头部: 奖杯徽章 + 概要, 常驻可点击展开 */}
      <button
        type="button"
        onClick={() => setExpanded(v => !v)}
        className="group flex w-full items-center gap-3 px-4 py-3 text-left"
      >
        <span className="grid h-8 w-8 shrink-0 place-items-center rounded bg-amber-500/15 text-amber-500 ring-1 ring-amber-500/20">
          <Trophy className={cn('h-4 w-4 transition-transform group-hover:scale-110', expanded && 'scale-110')} />
        </span>
        <span className="leading-tight">
          <span className="flex items-center gap-2">
            <span className="text-[13px] font-semibold text-foreground">龙虎榜</span>
            {isFallback && (
              <span
                className="rounded border border-warning/30 bg-warning/10 px-1.5 py-px text-[9px] leading-tight text-warning"
                title="当日榜单未发布(约17:00后), 已自动显示上一期"
              >
                当日未发布 · 显示上一期
              </span>
            )}
          </span>
          <span className="mt-0.5 block text-[10px] text-muted">
            {d.trade_date} · {d.all?.stock_count ?? allItems.length} 只上榜 · 点击{expanded ? '收起' : '查看三榜明细'}
          </span>
        </span>
        <span className="ml-auto flex items-center gap-1.5">
          <ChevronDown className={cn('h-4 w-4 text-muted transition-transform duration-200 group-hover:text-secondary', expanded && 'rotate-180')} />
        </span>
      </button>

      {/* 收起态: 排名药丸摘要 */}
      {!expanded && (
        <div className="flex flex-col gap-1.5 px-4 pb-3">
          <_DtSummaryRow label="净买 Top5" items={topBuy} pick={i => i.net_value} onOpenStock={onOpenStock} />
          <_DtSummaryRow items={topSell} pick={i => i.net_value} onOpenStock={onOpenStock} />
          <_DtSummaryRow label="机构 Top5" items={topOrg} pick={i => i.org_net_value} onOpenStock={onOpenStock} />
          <_DtSummaryRow items={botOrg} pick={i => i.org_net_value} onOpenStock={onOpenStock} />
        </div>
      )}

      {/* 展开态: 分段式 tab + 三榜内容 */}
      <AnimatePresence initial={false}>
        {expanded && (
          <motion.div
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.18, ease: 'easeOut' }}
            className="overflow-hidden"
          >
            <div className="border-t border-border/60 px-4 py-3">
              {/* 分段式 tab */}
              <div className="mb-2.5 inline-flex items-center gap-0.5 rounded-full border border-border/50 bg-base/70 p-0.5">
                {_DT_TABS.map(t => (
                  <button
                    key={t.key}
                    type="button"
                    onClick={() => setTab(t.key)}
                    className={cn(
                      'rounded-full px-3 py-1 text-[11px] transition-all',
                      tab === t.key
                        ? 'bg-accent/15 font-medium text-accent shadow-sm'
                        : 'text-secondary hover:text-foreground',
                    )}
                  >
                    {t.label}
                  </button>
                ))}
              </div>

              {tab === 'hot_money' ? (
                <_DtSeatList seats={seats} onOpenStock={onOpenStock} />
              ) : (
                <_DtStockTable
                  key={tab}
                  items={_dtSorted(tab === 'org' ? orgItems : allItems, tab === 'org' ? 'org_net_value' : 'net_value')}
                  tab={tab}
                  onOpenStock={onOpenStock}
                />
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}
