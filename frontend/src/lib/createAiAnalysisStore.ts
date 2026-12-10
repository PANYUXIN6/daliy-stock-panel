import { useSyncExternalStore } from 'react'
import { friendlyStreamError } from './api'

export type AiAnalysisPhase = 'loading' | 'streaming' | 'done' | 'error'

export interface AiAnalysisTask<TMeta> {
  id: string
  symbol: string
  name: string
  focus: string
  phase: AiAnalysisPhase
  content: string
  error: string
  meta: TMeta | null
  createdAt: number
  savedReportId?: string
  doneAt?: number
  dismissed?: boolean
}

export interface AiHistoryReportBase {
  id: string
  symbol: string
  name: string
  focus: string
  content: string
  created_at: string
}

export interface AiStreamChunkBase {
  type: 'meta' | 'delta' | 'error' | 'done' | 'ping'
  archived?: boolean
  report_id?: string
  content?: string
  message?: string
}

export interface DialogSnap {
  taskId: string | null
  minimized: boolean
}

export interface AiAnalysisStoreConfig<
  TMeta,
  TReport extends AiHistoryReportBase,
  TChunk extends AiStreamChunkBase,
> {
  idPrefix: string
  maxActive?: number
  maxActiveMessage?: (maxActive: number) => string
  listReports: () => Promise<{ reports?: TReport[] }>
  deleteReportApi: (reportId: string) => Promise<unknown>
  analyzeStream: (symbol: string, focus: string, signal?: AbortSignal) => AsyncGenerator<TChunk>
  extractMeta: (chunk: TChunk) => TMeta
}

export function normalizeAiError(msg: string): string {
  return msg.includes('API Key') || msg.includes('api_key')
    ? 'AI 未配置或无效,请在「设置 → AI」中检查当前 AI 提供方'
    : msg
}

const EMPTY_LIST: never[] = []
const DEFAULT_DIALOG_SNAP: DialogSnap = { taskId: null, minimized: false }

export function createAiAnalysisStore<
  TMeta,
  TReport extends AiHistoryReportBase,
  TChunk extends AiStreamChunkBase,
>(config: AiAnalysisStoreConfig<TMeta, TReport, TChunk>) {
  const maxActive = config.maxActive ?? 3
  const maxActiveMsg = config.maxActiveMessage
    ?? (n => `同时进行的分析任务不能超过 ${n} 个,请等待现有任务完成`)

  let activeTasks: AiAnalysisTask<TMeta>[] = []
  let history: TReport[] = []
  let historyLoaded = false
  const listeners = new Set<() => void>()
  const controllers = new Map<string, AbortController>()

  let activeDialogTaskId: string | null = null
  let dialogMinimized = false

  let _activeSnap: AiAnalysisTask<TMeta>[] = []
  let _historySnap: TReport[] = []
  let _dialogSnap: DialogSnap = { taskId: activeDialogTaskId, minimized: dialogMinimized }

  function emit() { listeners.forEach(fn => fn()) }
  function subscribe(fn: () => void) {
    listeners.add(fn)
    return () => { listeners.delete(fn) }
  }

  function rebuildSnap() {
    _activeSnap = activeTasks
    _historySnap = history
    if (_dialogSnap.taskId !== activeDialogTaskId || _dialogSnap.minimized !== dialogMinimized) {
      _dialogSnap = { taskId: activeDialogTaskId, minimized: dialogMinimized }
    }
  }

  function getActiveSnapshot() { return _activeSnap }
  function getHistorySnapshot() { return _historySnap }
  function getDialogSnapshot() { return _dialogSnap }

  function patchTask(id: string, patch: Partial<AiAnalysisTask<TMeta>>) {
    activeTasks = activeTasks.map(t => {
      if (t.id !== id) return t
      const next = { ...t, ...patch }
      if ((patch.phase === 'done' || patch.phase === 'error') && t.phase !== patch.phase && !next.doneAt) {
        next.doneAt = Date.now()
      }
      return next
    })
    rebuildSnap()
    emit()
  }

  function useBubbleTasks(): AiAnalysisTask<TMeta>[] {
    const all = useSyncExternalStore(subscribe, getActiveSnapshot, () => EMPTY_LIST as AiAnalysisTask<TMeta>[])
    const ds = useSyncExternalStore(subscribe, getDialogSnapshot, () => DEFAULT_DIALOG_SNAP)
    return all.filter(t => {
      if (t.phase === 'loading' || t.phase === 'streaming') {
        return !(ds.taskId === t.id && !ds.minimized)
      }
      if (t.dismissed) return false
      if (!ds.minimized && ds.taskId === t.id) return false
      return true
    })
  }

  function useHistoryReports(): { reports: TReport[]; loaded: boolean } {
    const reports = useSyncExternalStore(subscribe, getHistorySnapshot, () => EMPTY_LIST as TReport[])
    return { reports, loaded: historyLoaded }
  }

  function useDialogState(): DialogSnap {
    return useSyncExternalStore(subscribe, getDialogSnapshot, () => DEFAULT_DIALOG_SNAP)
  }

  function useDialogTask(): { task: AiAnalysisTask<TMeta> | TReport | null; mode: 'active' | 'history' | null } {
    const ds = useDialogState()
    const active = useSyncExternalStore(subscribe, getActiveSnapshot, () => EMPTY_LIST as AiAnalysisTask<TMeta>[])
    const hist = useSyncExternalStore(subscribe, getHistorySnapshot, () => EMPTY_LIST as TReport[])
    if (!ds.taskId) return { task: null, mode: null }
    if (ds.taskId.startsWith('history:')) {
      const rid = ds.taskId.slice('history:'.length)
      return { task: hist.find(r => r.id === rid) ?? null, mode: 'history' }
    }
    return { task: active.find(t => t.id === ds.taskId) ?? null, mode: 'active' }
  }

  async function loadHistory(): Promise<void> {
    try {
      const res = await config.listReports()
      history = res.reports ?? []
      historyLoaded = true
      rebuildSnap()
      emit()
    } catch { /* 静默失败, 列表会显示空 */ }
  }

  async function findHistoryReport(predicate: (report: TReport) => boolean): Promise<TReport | null> {
    if (!historyLoaded) await loadHistory()
    return history.find(predicate) ?? null
  }

  async function findLatestHistoryReport(symbol: string): Promise<TReport | null> {
    return findHistoryReport(r => r.symbol === symbol)
  }

  async function startAnalysis(symbol: string, name: string, focus = ''): Promise<{ id?: string; error?: string }> {
    const existing = activeTasks.find(t => t.symbol === symbol && (t.phase === 'loading' || t.phase === 'streaming'))
    if (existing) {
      activeDialogTaskId = existing.id
      dialogMinimized = false
      rebuildSnap()
      emit()
      return { id: existing.id }
    }
    const ongoing = activeTasks.filter(t => t.phase === 'loading' || t.phase === 'streaming')
    if (ongoing.length >= maxActive) {
      return { error: maxActiveMsg(maxActive) }
    }

    const id = `${config.idPrefix}${Date.now()}_${Math.random().toString(36).slice(2, 6)}`
    const task: AiAnalysisTask<TMeta> = {
      id, symbol, name, focus,
      phase: 'loading', content: '', error: '',
      meta: null, createdAt: Date.now(),
    }
    activeTasks = [...activeTasks, task]
    activeDialogTaskId = id
    dialogMinimized = false
    rebuildSnap()
    emit()

    void runStream(id, symbol, focus)
    return { id }
  }

  async function runStream(id: string, symbol: string, focus: string) {
    const controller = new AbortController()
    controllers.set(id, controller)
    try {
      let firstDelta = true
      for await (const chunk of config.analyzeStream(symbol, focus, controller.signal)) {
        const cur = activeTasks.find(t => t.id === id)
        if (!cur) return
        switch (chunk.type) {
          case 'meta':
            patchTask(id, { meta: config.extractMeta(chunk) })
            break
          case 'delta':
            patchTask(id, {
              ...(firstDelta ? { phase: 'streaming' as const } : {}),
              content: cur.content + (chunk.content ?? ''),
            })
            firstDelta = false
            break
          case 'error':
            patchTask(id, { phase: 'error', error: chunk.message ?? '分析失败' })
            return
          case 'done':
            // collector 已归档；只恢复历史列表，不再次提交保存。
            patchTask(id, { phase: 'done', savedReportId: chunk.report_id })
            if (chunk.archived) await loadHistory()
            break
        }
      }
      const final = activeTasks.find(task => task.id === id)
      if (final && (final.phase === 'loading' || final.phase === 'streaming')) {
        patchTask(id, { phase: 'error', error: '分析流已中断，未收到完成确认，请重试' })
      }
    } catch (e: any) {
      if (!activeTasks.some(t => t.id === id)) return
      const msg = String(e?.message ?? '分析失败')
      patchTask(id, {
        phase: 'error',
        error: normalizeAiError(friendlyStreamError(msg)),
      })
    } finally {
      controllers.delete(id)
    }
  }

  function openDialog(taskId: string) {
    activeDialogTaskId = taskId
    dialogMinimized = false
    rebuildSnap()
    emit()
  }

  function minimizeDialog() {
    dialogMinimized = true
    rebuildSnap()
    emit()
  }

  function closeDialog() {
    activeDialogTaskId = null
    dialogMinimized = false
    rebuildSnap()
    emit()
  }

  function restoreDialog(taskId: string) {
    const t = activeTasks.find(x => x.id === taskId)
    if (t && (t.phase === 'done' || t.phase === 'error')) {
      patchTask(taskId, { dismissed: true })
    }
    activeDialogTaskId = taskId
    dialogMinimized = false
    rebuildSnap()
    emit()
  }

  async function retryAnalysis(task: { symbol: string; name: string; focus: string }): Promise<{ error?: string }> {
    return startAnalysis(task.symbol, task.name, task.focus)
  }

  async function deleteReport(reportId: string): Promise<void> {
    try {
      await config.deleteReportApi(reportId)
      history = history.filter(r => r.id !== reportId)
      rebuildSnap()
      emit()
    } catch { /* 静默 */ }
  }

  function openHistoryReport(reportId: string) {
    activeDialogTaskId = `history:${reportId}`
    dialogMinimized = false
    rebuildSnap()
    emit()
  }

  /** 取消并移除指定任务（若正在流式传输则中止请求）。 */
  function cancelTask(taskId: string) {
    const ctl = controllers.get(taskId)
    if (ctl) {
      controllers.delete(taskId)
      ctl.abort()
    }
    const next = activeTasks.filter(t => t.id !== taskId)
    const dialogChanged = activeDialogTaskId === taskId
    if (next.length === activeTasks.length && !dialogChanged) return
    activeTasks = next
    if (dialogChanged) {
      activeDialogTaskId = null
      dialogMinimized = false
    }
    rebuildSnap()
    emit()
  }

  /** 清理已完成/失败且未在弹窗前台展示的任务。 */
  function clearFinishedTasks() {
    const next = activeTasks.filter(t => {
      if (t.phase === 'loading' || t.phase === 'streaming') return true
      return !dialogMinimized && activeDialogTaskId === t.id
    })
    if (next.length === activeTasks.length) return
    activeTasks = next
    rebuildSnap()
    emit()
  }

  return {
    useBubbleTasks,
    useHistoryReports,
    useDialogState,
    useDialogTask,
    loadHistory,
    findHistoryReport,
    findLatestHistoryReport,
    startAnalysis,
    openDialog,
    minimizeDialog,
    closeDialog,
    restoreDialog,
    retryAnalysis,
    deleteReport,
    openHistoryReport,
    cancelTask,
    clearFinishedTasks,
  }
}
