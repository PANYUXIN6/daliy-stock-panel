/**
 * 四步白盒复盘流水线的模块级保活 Store —— 脱离 Review 组件生命周期。
 *
 * - 按 asOf 日期隔离在途流与历史查看视图，切离 /review 或切换日期不中断后台流；
 * - 按 NDJSON 事件 stage_start -> stage_slice -> stage_done -> error -> done 依次更新 4 张环节卡；
 * - 显式忽略后端 with_heartbeat 注入的 {"type": "ping"} 心跳帧。
 */
import {
  api,
  friendlyStreamError,
  type InjectedMemorySnapshot,
  type RecapPipelineArchive,
  type RecapPipelineStreamEvent,
  type RecapStageResult,
  type SkippedMemory,
  type StageId,
  type StageOutputBase,
  type UpstreamTag,
} from '@/lib/api'

export const STAGE_IDS: readonly StageId[] = [
  'index_style',
  'abnormal_ecology',
  'branch_verdict',
  'core_expectation',
]

export const STAGE_META: Record<StageId, { index: number; label: string; shortLabel: string; description: string }> = {
  index_style: {
    index: 1,
    label: '指数与风格真伪',
    shortLabel: '指数风格',
    description: '判定真实周期基准、深 V 性质与防御权重走强含义',
  },
  abnormal_ecology: {
    index: 2,
    label: '投机异动生态周期',
    shortLabel: '异动生态',
    description: '识别进异动多波与绕异动抱团反馈及标杆股效应',
  },
  branch_verdict: {
    index: 3,
    label: '分支主线与轮动证伪',
    shortLabel: '分支证伪',
    description: '结合中位健康度定性热门分支真主线或一波流轮动',
  },
  core_expectation: {
    index: 4,
    label: '核心股异动预期差检验',
    shortLabel: '核心预期差',
    description: '横向对比同方向核心股异动约束与顺逆风强弱',
  },
}

export function isStageId(value: string | null | undefined): value is StageId {
  return value != null && (STAGE_IDS as readonly string[]).includes(value)
}

export const DEFAULT_PIPELINE_RUN_KEY = '__latest__'

export type PipelineRunPhase = 'idle' | 'running' | 'done' | 'error'
export type PipelineStageStatus = 'idle' | 'running' | 'done' | 'error'

export interface PipelineStageRuntime {
  status: PipelineStageStatus
  elapsed_ms: number | null
  data_slice: Record<string, unknown> | null
  upstream_tags: UpstreamTag[]
  injected_memories_snapshot: InjectedMemorySnapshot[]
  skipped_memories?: SkippedMemory[]
  output: StageOutputBase | null
  stale_upstream: boolean
  error: string | null
  error_code: string | null
  hasFreshSlice: boolean
}

export interface RecapPipelineRunState {
  asOf: string
  mode: 'run' | 'rerun'
  targetStage: StageId | null
  phase: PipelineRunPhase
  currentStage: StageId | null
  finalStatus: 'completed' | 'partial' | 'failed' | null
  streamClosed: boolean
  terminalArchiveQueryId: number | null
  terminalArchiveUpdateCount: number | null
  error: string | null
  baselineKnown: boolean
  baselineArchiveFingerprint: string | null
  baselineStageFingerprints: Record<StageId, string | null>
  baselineArchiveData: unknown
  baselineArchiveUpdatedAt: number
  stages: Record<StageId, PipelineStageRuntime>
  updatedAt: number
}

export function getArchiveFingerprint(archive?: RecapPipelineArchive | null): string | null {
  return archive ? JSON.stringify(archive) : null
}

export function getStageFingerprint(stage?: RecapStageResult | null): string | null {
  if (!stage) return null
  const { stale_upstream: _stale, ...executionResult } = stage
  return JSON.stringify(executionResult)
}

function createStageFingerprints(archive?: RecapPipelineArchive | null): Record<StageId, string | null> {
  return {
    index_style: getStageFingerprint(archive?.stages?.index_style),
    abnormal_ecology: getStageFingerprint(archive?.stages?.abnormal_ecology),
    branch_verdict: getStageFingerprint(archive?.stages?.branch_verdict),
    core_expectation: getStageFingerprint(archive?.stages?.core_expectation),
  }
}

export interface RecapPipelineStoreState {
  runsByDate: Record<string, RecapPipelineRunState>
}

export function createEmptyStage(): PipelineStageRuntime {
  return {
    status: 'idle',
    elapsed_ms: null,
    data_slice: null,
    upstream_tags: [],
    injected_memories_snapshot: [],
    skipped_memories: [],
    output: null,
    stale_upstream: false,
    error: null,
    error_code: null,
    hasFreshSlice: false,
  }
}

export function stageResultToRuntime(result?: RecapStageResult | null): PipelineStageRuntime {
  if (!result) return createEmptyStage()
  return {
    status: result.status,
    elapsed_ms: result.elapsed_ms,
    data_slice: result.data_slice ?? null,
    upstream_tags: result.upstream_tags ?? [],
    injected_memories_snapshot: result.injected_memories_snapshot ?? [],
    skipped_memories: result.skipped_memories ?? [],
    output: result.output ?? null,
    stale_upstream: Boolean(result.stale_upstream),
    error: result.error ?? null,
    error_code: null,
    hasFreshSlice: false,
  }
}

function createInitialStages(seedArchive?: RecapPipelineArchive | null): Record<StageId, PipelineStageRuntime> {
  return {
    index_style: stageResultToRuntime(seedArchive?.stages?.index_style),
    abnormal_ecology: stageResultToRuntime(seedArchive?.stages?.abnormal_ecology),
    branch_verdict: stageResultToRuntime(seedArchive?.stages?.branch_verdict),
    core_expectation: stageResultToRuntime(seedArchive?.stages?.core_expectation),
  }
}

type Listener = () => void
let storeState: RecapPipelineStoreState = { runsByDate: {} }
const abortCtrls = new Map<string, AbortController>()
const listeners = new Set<Listener>()

function notify() {
  for (const listener of listeners) listener()
}

function setRunState(key: string, next: RecapPipelineRunState) {
  storeState = {
    runsByDate: { ...storeState.runsByDate, [key]: next },
  }
  notify()
}

function patchRunState(key: string, updater: (prev: RecapPipelineRunState) => RecapPipelineRunState) {
  const prev = storeState.runsByDate[key]
  if (!prev) return
  setRunState(key, updater(prev))
}

export function getRecapPipelineState(): RecapPipelineStoreState {
  return storeState
}

export function subscribeRecapPipeline(listener: Listener): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function isRecapPipelineRunning(asOf?: string): boolean {
  if (asOf) return storeState.runsByDate[asOf]?.phase === 'running'
  return Object.values(storeState.runsByDate).some(r => r.phase === 'running')
}

export function getRunningPipelineDates(): string[] {
  return Object.values(storeState.runsByDate)
    .filter(r => r.phase === 'running')
    .map(r => r.asOf)
}

export function cancelRecapPipelineRun(asOf: string): void {
  const ctrl = abortCtrls.get(asOf)
  ctrl?.abort()
  abortCtrls.delete(asOf)
  const next = { ...storeState.runsByDate }
  delete next[asOf]
  storeState = { runsByDate: next }
  notify()
}

export function clearRecapPipelineRun(asOf: string): void {
  if (abortCtrls.has(asOf)) return
  if (!(asOf in storeState.runsByDate)) return
  const next = { ...storeState.runsByDate }
  delete next[asOf]
  storeState = { runsByDate: next }
  notify()
}

export function markRecapPipelineSyncBaseline(
  asOf: string,
  archiveUpdateCount: number,
  archiveQueryId: number | null = null,
): void {
  patchRunState(asOf, prev => ({
    ...prev,
    terminalArchiveQueryId: archiveQueryId,
    terminalArchiveUpdateCount: archiveUpdateCount,
    updatedAt: Date.now(),
  }))
}

export function resetRecapPipelineStore(): void {
  for (const ctrl of abortCtrls.values()) ctrl.abort()
  abortCtrls.clear()
  storeState = { runsByDate: {} }
  notify()
}

interface BaselineOptions {
  baselineKnown?: boolean
  baselineArchiveData?: unknown
  baselineArchiveUpdatedAt?: number
}

async function consumePipelineStream(
  key: string,
  mode: 'run' | 'rerun',
  targetStage: StageId | null,
  streamFactory: (signal: AbortSignal) => AsyncGenerator<RecapPipelineStreamEvent>,
  seedArchive: RecapPipelineArchive | null | undefined,
  onDone?: (resolvedAsOf: string, status: 'completed' | 'partial' | 'failed' | null) => void,
  baselineOptions?: BaselineOptions,
): Promise<void> {
  if (isRecapPipelineRunning(key)) return

  const baselineKnown = baselineOptions?.baselineKnown ?? (seedArchive != null)
  const effectiveBaselineArchive = baselineKnown ? (seedArchive ?? null) : null
  const stages = mode === 'rerun' ? createInitialStages(seedArchive) : createInitialStages(null)
  if (mode === 'rerun' && targetStage) {
    stages[targetStage] = {
      ...stages[targetStage],
      status: 'running',
      elapsed_ms: null,
      output: null,
      error: null,
      error_code: null,
      stale_upstream: false,
      hasFreshSlice: false,
    }
  }

  setRunState(key, {
    asOf: key,
    mode,
    targetStage,
    phase: 'running',
    currentStage: targetStage,
    finalStatus: null,
    streamClosed: false,
    terminalArchiveQueryId: null,
    terminalArchiveUpdateCount: null,
    error: null,
    baselineKnown,
    baselineArchiveFingerprint: getArchiveFingerprint(effectiveBaselineArchive),
    baselineStageFingerprints: createStageFingerprints(effectiveBaselineArchive),
    baselineArchiveData: baselineOptions?.baselineArchiveData,
    baselineArchiveUpdatedAt: baselineOptions?.baselineArchiveUpdatedAt ?? 0,
    stages,
    updatedAt: Date.now(),
  })

  const controller = new AbortController()
  abortCtrls.set(key, controller)
  const signal = controller.signal
  const stagesWithFreshSlice = new Set<StageId>()
  let completed = false
  let hasError = false
  let resolvedAsOf = key
  let finalStatus: 'completed' | 'partial' | 'failed' | null = null

  try {
    for await (const evt of streamFactory(signal)) {
      if (signal.aborted) break
      if (evt.type === 'ping') continue

      if (evt.type === 'stage_start') {
        patchRunState(key, prev => ({
          ...prev,
          currentStage: evt.stage,
          updatedAt: Date.now(),
          stages: {
            ...prev.stages,
            [evt.stage]: {
              ...prev.stages[evt.stage],
              status: 'running',
              elapsed_ms: null,
              output: null,
              error: null,
              error_code: null,
              stale_upstream: false,
              hasFreshSlice: false,
            },
          },
        }))
      } else if (evt.type === 'stage_slice') {
        stagesWithFreshSlice.add(evt.stage)
        patchRunState(key, prev => ({
          ...prev,
          updatedAt: Date.now(),
          stages: {
            ...prev.stages,
            [evt.stage]: {
              ...prev.stages[evt.stage],
              data_slice: evt.data_slice ?? null,
              upstream_tags: evt.upstream_tags ?? [],
              injected_memories_snapshot: evt.injected_memories_snapshot ?? [],
              skipped_memories: evt.skipped_memories ?? [],
              output: null,
              hasFreshSlice: true,
            },
          },
        }))
      } else if (evt.type === 'stage_done') {
        const doneIdx = STAGE_IDS.indexOf(evt.stage)
        patchRunState(key, prev => {
          const nextStages = {
            ...prev.stages,
            [evt.stage]: {
              ...prev.stages[evt.stage],
              status: 'done' as const,
              output: evt.output,
              elapsed_ms: evt.elapsed_ms,
              stale_upstream: false,
              error: null,
              error_code: null,
            },
          }
          if (mode === 'rerun' && doneIdx >= 0) {
            for (let i = doneIdx + 1; i < STAGE_IDS.length; i++) {
              const downstream = STAGE_IDS[i]
              if (nextStages[downstream].status === 'done') {
                nextStages[downstream] = { ...nextStages[downstream], stale_upstream: true }
              }
            }
          }
          return { ...prev, updatedAt: Date.now(), stages: nextStages }
        })
      } else if (evt.type === 'error') {
        hasError = true
        patchRunState(key, prev => ({
          ...prev,
          error: evt.message || '环节执行失败',
          updatedAt: Date.now(),
          stages: evt.stage
            ? {
                ...prev.stages,
                [evt.stage]: {
                  ...prev.stages[evt.stage],
                  status: 'error',
                  output: null,
                  error: evt.message || '环节执行失败',
                  error_code: evt.code ?? null,
                },
              }
            : prev.stages,
        }))
      } else if (evt.type === 'done') {
        completed = true
        if (evt.as_of) resolvedAsOf = evt.as_of
        const hasPersistedStatus = evt.status === 'completed' || evt.status === 'partial' || evt.status === 'failed'
        finalStatus = hasPersistedStatus ? evt.status! : (hasError ? null : 'completed')
        patchRunState(key, prev => {
          const isErrorEnd = hasError || finalStatus === 'failed'
          const nextStages = isErrorEnd
            ? resolveUnfinishedRunningStages(
                prev.stages,
                mode,
                seedArchive,
                stagesWithFreshSlice,
                finalStatus === null,
                prev.error || '环节执行失败',
              )
            : prev.stages
          return {
            ...prev,
            asOf: evt.as_of || prev.asOf,
            phase: isErrorEnd ? 'error' : 'done',
            currentStage: null,
            finalStatus,
            updatedAt: Date.now(),
            stages: nextStages,
          }
        })
      }
    }

    if (abortCtrls.get(key) === controller) {
      abortCtrls.delete(key)
    }

    if (!signal.aborted) {
      if (!completed) {
        markRunningStagesError(
          key,
          mode,
          seedArchive,
          stagesWithFreshSlice,
          '四步研判流已中断，未收到完成确认，请重试',
        )
      } else {
        patchRunState(key, prev => ({
          ...prev,
          streamClosed: true,
          updatedAt: Date.now(),
        }))
        onDone?.(resolvedAsOf, finalStatus)
      }
    }
  } catch (err: unknown) {
    if (!signal.aborted) {
      const msg = friendlyStreamError(err instanceof Error ? err.message : String(err)) || '四步研判运行失败'
      markRunningStagesError(key, mode, seedArchive, stagesWithFreshSlice, msg)
    }
  } finally {
    if (abortCtrls.get(key) === controller) {
      abortCtrls.delete(key)
    }
  }
}

function resolveUnfinishedRunningStages(
  stages: Record<StageId, PipelineStageRuntime>,
  mode: 'run' | 'rerun',
  seedArchive: RecapPipelineArchive | null | undefined,
  stagesWithFreshSlice: ReadonlySet<StageId>,
  restoreUnstartedRerun: boolean,
  message: string,
): Record<StageId, PipelineStageRuntime> {
  let changed = false
  const nextStages = { ...stages }
  for (const id of STAGE_IDS) {
    if (nextStages[id].status === 'running') {
      changed = true
      if (restoreUnstartedRerun && mode === 'rerun' && !stagesWithFreshSlice.has(id)) {
        nextStages[id] = stageResultToRuntime(seedArchive?.stages?.[id])
      } else {
        nextStages[id] = { ...nextStages[id], status: 'error', output: null, error: message }
      }
    }
  }
  return changed ? nextStages : stages
}

function markRunningStagesError(
  key: string,
  mode: 'run' | 'rerun',
  seedArchive: RecapPipelineArchive | null | undefined,
  stagesWithFreshSlice: ReadonlySet<StageId>,
  message: string,
) {
  patchRunState(key, prev => ({
    ...prev,
    phase: 'error',
    currentStage: null,
    finalStatus: null,
    streamClosed: true,
    error: prev.error || message,
    updatedAt: Date.now(),
    stages: resolveUnfinishedRunningStages(
      prev.stages,
      mode,
      seedArchive,
      stagesWithFreshSlice,
      true,
      message,
    ),
  }))
}

export function startRecapPipelineRun(
  asOf?: string,
  focus = '',
  onDone?: (resolvedAsOf: string, status: 'completed' | 'partial' | 'failed' | null) => void,
  options?: {
    baselineArchive?: RecapPipelineArchive | null
    baselineKnown?: boolean
    baselineArchiveData?: unknown
    baselineArchiveUpdatedAt?: number
  },
): Promise<void> {
  const trimmed = asOf?.trim() || ''
  const runKey = trimmed || DEFAULT_PIPELINE_RUN_KEY
  return consumePipelineStream(
    runKey,
    'run',
    null,
    signal => api.recapPipelineRunStream(trimmed || undefined, focus, signal),
    options?.baselineArchive ?? null,
    onDone,
    {
      baselineKnown: options?.baselineKnown,
      baselineArchiveData: options?.baselineArchiveData,
      baselineArchiveUpdatedAt: options?.baselineArchiveUpdatedAt,
    },
  )
}

export function startRecapPipelineRerun(
  asOf: string,
  stage: StageId,
  options?: {
    focus?: string
    reuseSlice?: boolean
    seedArchive?: RecapPipelineArchive | null
    baselineKnown?: boolean
    baselineArchiveData?: unknown
    baselineArchiveUpdatedAt?: number
    onDone?: (resolvedAsOf: string, status: 'completed' | 'partial' | 'failed' | null) => void
  },
): Promise<void> {
  return consumePipelineStream(
    asOf,
    'rerun',
    stage,
    signal => api.recapPipelineRerunStream(
      { as_of: asOf, stage, focus: options?.focus ?? '', reuse_slice: options?.reuseSlice ?? false },
      signal,
    ),
    options?.seedArchive,
    options?.onDone,
    {
      baselineKnown: options?.baselineKnown,
      baselineArchiveData: options?.baselineArchiveData,
      baselineArchiveUpdatedAt: options?.baselineArchiveUpdatedAt,
    },
  )
}
