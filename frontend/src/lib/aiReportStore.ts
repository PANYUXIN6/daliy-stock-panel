import { api } from './api'
import {
  createAiAnalysisStore,
  type AiAnalysisPhase,
  type AiAnalysisTask,
  type AiHistoryReportBase,
} from './createAiAnalysisStore'

/**
 * AI 财务分析 —— 全局任务/报告 store(与 UI 解耦)。
 * 基于 createAiAnalysisStore 工厂配置, 独立维护财务分析状态池。
 */

export type Phase = AiAnalysisPhase

export interface FinancialTaskMeta {
  summary?: string
  periods?: number
}

export type ActiveTask = AiAnalysisTask<FinancialTaskMeta>

export interface HistoryReport extends AiHistoryReportBase {
  periods?: number
  summary?: string
}

const store = createAiAnalysisStore<
  FinancialTaskMeta,
  HistoryReport,
  Awaited<ReturnType<typeof api.financialAnalyzeStream>> extends AsyncGenerator<infer C> ? C : never
>({
  idPrefix: 'task_',
  listReports: () => api.financialReportsList(),
  deleteReportApi: reportId => api.financialReportDelete(reportId),
  analyzeStream: (symbol, focus, signal) => api.financialAnalyzeStream(symbol, focus, signal),
  extractMeta: chunk => ({ summary: chunk.summary, periods: chunk.periods }),
})

export const {
  useBubbleTasks,
  useHistoryReports,
  useDialogState,
  useDialogTask,
  loadHistory,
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
} = store

/** 兼容旧调用名(Layout 等处可能引用) */
export const useActiveTasks = useBubbleTasks
