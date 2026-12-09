import { api, type PriceLevel, type LevelType } from './api'
import { cnToday } from './format'
import {
  createAiAnalysisStore,
  type AiAnalysisPhase,
  type AiAnalysisTask,
  type AiHistoryReportBase,
} from './createAiAnalysisStore'

/**
 * AI 个股分析 —— 全局任务/报告 store(与 aiReportStore 解耦、并行存在)。
 * 基于 createAiAnalysisStore 工厂配置, 独立维护个股分析状态池。
 */

export type Phase = AiAnalysisPhase

export interface StockAnalysisTaskMeta {
  summary?: string
  levels?: Record<LevelType, PriceLevel[]>
  close?: number | null
}

export type ActiveTask = AiAnalysisTask<StockAnalysisTaskMeta>

export interface HistoryReport extends AiHistoryReportBase {
  summary?: string
  close?: number | null
  levels?: Record<LevelType, PriceLevel[]>
}

const store = createAiAnalysisStore<
  StockAnalysisTaskMeta,
  HistoryReport,
  Awaited<ReturnType<typeof api.stockAnalyzeStream>> extends AsyncGenerator<infer C> ? C : never
>({
  idPrefix: 'stask_',
  maxActiveMessage: n => `同时进行的个股分析任务不能超过 ${n} 个,请等待现有任务完成`,
  listReports: () => api.stockAnalysisReportsList(),
  deleteReportApi: reportId => api.stockAnalysisReportDelete(reportId),
  analyzeStream: (symbol, focus, signal) => api.stockAnalyzeStream(symbol, focus, signal),
  extractMeta: chunk => ({ summary: chunk.summary, levels: chunk.levels, close: chunk.close }),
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

/**
 * 查询某只股票【当日】是否已生成过分析报告(用于二次确认)。
 * 判断依据:created_at（北京墙钟）的日期部分 == 北京时间今天。
 * @returns 当天最近一条报告,或 null
 */
export async function findTodayReport(symbol: string): Promise<HistoryReport | null> {
  const today = cnToday()
  return store.findHistoryReport(r => r.symbol === symbol && (r.created_at ?? '').slice(0, 10) === today)
}
