import { fetchAiCredits, runAiGeneration } from '@/lib/aiGeneration'
import { COMPUTE_REQUEST_TIMEOUT_MS, DEFAULT_REQUEST_TIMEOUT_MS, request } from '../client'
import { streamNdjson } from '../stream'
import type {
  AiFinancialReport,
  AiStockReport,
  FinancialBalanceSheetRecord,
  FinancialCashFlowRecord,
  FinancialIncomeRecord,
  FinancialMetricRecord,
  FinancialSharesRecord,
  FinancialStatus,
  FinancialTable,
  FinancialTableData,
  LevelType,
  PriceLevel,
  StockAnnouncementSnapshot,
  StockLevels,
} from '../types/financials'
import type {
  AiReviewReport,
  AuctionBenchmarkPayload,
  AuctionOverview,
  AuctionStatus,
  DragonTigerPayload,
  ReviewPromptConfig,
  ReviewPromptSnapshot,
  ReviewPublication,
} from '../types/review'

export const aiEndpoints = {
  aiCredits: fetchAiCredits,
  // ===== Financials =====
  financialStatus: () =>
    request<FinancialStatus>('/api/financials/status'),

  financialCollectionOptions: () =>
    request<{ tables: FinancialTable[] }>('/api/financials/collection-options'),

  financialFetch: (symbol: string, table: FinancialTable, before?: string) =>
    request<{ symbol: string; table: FinancialTable; rows: number; reused: boolean; complete: boolean; missing_periods: string[]; start_date: string; end_date: string }>('/api/financials/fetch', {
      method: 'POST', body: JSON.stringify({ symbol, table, before }), timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
    }),

  financialMetrics: (symbol?: string, signal?: AbortSignal) =>
    request<FinancialTableData<FinancialMetricRecord>>(
      `/api/financials/metrics${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''}`,
      { signal, timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS },
    ),

  financialIncome: (symbol?: string) =>
    request<FinancialTableData<FinancialIncomeRecord>>(
      `/api/financials/income${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''}`,
    ),

  financialBalanceSheet: (symbol?: string) =>
    request<FinancialTableData<FinancialBalanceSheetRecord>>(
      `/api/financials/balance-sheet${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''}`,
    ),

  financialCashFlow: (symbol?: string) =>
    request<FinancialTableData<FinancialCashFlowRecord>>(
      `/api/financials/cash-flow${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''}`,
    ),

  financialShares: (symbol?: string) =>
    request<FinancialTableData<FinancialSharesRecord>>(
      `/api/financials/shares${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ''}`,
    ),

  /** AI 分析报告 CRUD */
  financialReportsList: () =>
    request<{ reports: AiFinancialReport[] }>('/api/financials/reports'),

  financialReportSave: (r: {
    symbol: string; name?: string; focus?: string; content: string
    periods?: number; summary?: string
  }) =>
    request<{ ok: boolean; report: AiFinancialReport }>('/api/financials/reports', {
      method: 'POST', body: JSON.stringify(r),
    }),

  financialReportDelete: (reportId: string) =>
    request<{ ok: boolean }>(`/api/financials/reports/${encodeURIComponent(reportId)}`, { method: 'DELETE' }),

  /**
   * AI 财务分析 — 流式调用。
   *
   * 返回一个可逐行读取的 async generator,每行是 JSON:
   *   {type:"meta",symbol,summary,periods}
   *   {type:"delta",content:"..."}    ← 文本片段,逐个累加
   *   {type:"error",message:"..."}
   *   {type:"done"}
   *
   * 用 ReadableStream 解析(而非 SSE EventSource),支持 POST body 且更简单。
   */
  async *financialAnalyzeStream(symbol: string, focus?: string, signal?: AbortSignal): AsyncGenerator<{
    type: 'meta' | 'delta' | 'error' | 'done' | 'ping'
    archived?: boolean
    report_id?: string
    symbol?: string
    summary?: string
    periods?: number
    content?: string
    message?: string
  }> {
    yield* runAiGeneration(
      'financial_analysis',
      creditHeaders => streamNdjson('/api/financials/analyze', { symbol, focus: focus ?? '' }, { headers: creditHeaders, signal }),
      signal,
    )
  },

  // ===== 个股分析 =====
  stockAnnouncements: (symbol: string, signal?: AbortSignal) =>
    request<StockAnnouncementSnapshot>(`/api/stock-analysis/announcements?symbol=${encodeURIComponent(symbol)}`, { signal, quiet: true }),

  stockAnnouncementsRefresh: (symbol: string) =>
    request<StockAnnouncementSnapshot>('/api/stock-analysis/announcements/refresh', {
      method: 'POST', body: JSON.stringify({ symbol }), quiet: true,
    }),

  stockAnalysisLevels: (symbol: string, days = 120) =>
    request<StockLevels>(`/api/stock-analysis/levels?symbol=${encodeURIComponent(symbol)}&days=${days}`),

  stockAnalysisReportsList: () =>
    request<{ reports: AiStockReport[] }>('/api/stock-analysis/reports'),

  stockAnalysisReportSave: (r: {
    symbol: string; name?: string; focus?: string; content: string
    summary?: string; close?: number | null
    levels?: Record<LevelType, PriceLevel[]>
  }) =>
    request<{ ok: boolean; report: AiStockReport }>('/api/stock-analysis/reports', {
      method: 'POST', body: JSON.stringify(r),
    }),

  stockAnalysisReportDelete: (reportId: string) =>
    request<{ ok: boolean }>(`/api/stock-analysis/reports/${encodeURIComponent(reportId)}`, { method: 'DELETE' }),

  /**
   * AI 个股四维分析 — 流式调用(NDJSON,与财务分析同协议)。
   * meta 里额外带 levels(关键价位)供图表回放。
   */
  async *stockAnalyzeStream(symbol: string, focus?: string, signal?: AbortSignal): AsyncGenerator<{
    type: 'meta' | 'delta' | 'error' | 'done' | 'ping'
    archived?: boolean
    report_id?: string
    symbol?: string
    summary?: string
    levels?: Record<LevelType, PriceLevel[]>
    close?: number | null
    content?: string
    message?: string
  }> {
    yield* runAiGeneration(
      'stock_analysis',
      creditHeaders => streamNdjson('/api/stock-analysis/analyze', { symbol, focus: focus ?? '' }, { headers: creditHeaders, signal }),
      signal,
    )
  },

  // ===== 大盘复盘 =====
  reviewPrompt: () => request<ReviewPromptConfig>('/api/market-recap/prompt'),
  updateReviewPrompt: (prompt: string) => request<ReviewPromptConfig>('/api/market-recap/prompt', {
    method: 'PUT', body: JSON.stringify({ prompt }),
  }),
  reviewPublication: (date?: string) =>
    request<ReviewPublication>(`/api/market-recap/publication${date ? `?date=${encodeURIComponent(date)}` : ''}`),

  reviewReportsList: () =>
    request<{ reports: AiReviewReport[] }>('/api/market-recap/reports'),

  /** 龙虎榜三榜 (fuyao 专有; 历史日按服务端缓存, 当日未发布自动回退上一期) */
  dragonTiger: (date?: string) =>
    request<DragonTigerPayload>(
      `/api/market-recap/dragon-tiger${date ? `?date=${encodeURIComponent(date)}` : ''}`,
    ),

  /** 盘前风向标 (fuyao 专有; 同花顺竞价筛选名单, 含当日/次日真实收益) */
  auctionDates: () => request<{ dates: string[] }>('/api/auction-board/dates'),
  auctionStatus: () => request<AuctionStatus>('/api/auction-board/status'),
  auctionOverview: (date: string, signal?: AbortSignal, includeObservation = false) =>
    request<AuctionOverview>(`/api/auction-board/overview?date=${encodeURIComponent(date)}&include_observation=${includeObservation}`, { signal }),
  auctionCollect: () => request<AuctionStatus>('/api/auction-board/collect', { method: 'POST' }),
  auctionSchedule: (enabled: boolean) => request<AuctionStatus>('/api/auction-board/schedule', {
    method: 'PUT', body: JSON.stringify({ enabled }),
  }),
  auctionBenchmark: (date?: string) =>
    request<AuctionBenchmarkPayload>(
      `/api/market-recap/auction-benchmark${date ? `?date=${encodeURIComponent(date)}` : ''}`,
    ),

  reviewReportSave: (r: {
    as_of: string; focus?: string; content: string
    summary?: string; emotion_score?: number | null; emotion_label?: string
    push?: boolean
  }) =>
    request<{ ok: boolean; report: AiReviewReport }>('/api/market-recap/reports', {
      method: 'POST', body: JSON.stringify(r),
    }),

  reviewReportDelete: (reportId: string) =>
    request<{ ok: boolean }>(`/api/market-recap/reports/${encodeURIComponent(reportId)}`, { method: 'DELETE' }),

  /**
   * AI 大盘复盘 — 流式调用(NDJSON,与个股/财务分析同协议)。
   * meta 里带 as_of / emotion_score / emotion_label / summary,供前端先渲染信号灯。
   */
  async *reviewStream(asOf?: string, focus?: string, signal?: AbortSignal): AsyncGenerator<{
    type: 'meta' | 'delta' | 'error' | 'done' | 'ping'
    archived?: boolean
    report_id?: string
    as_of?: string
    emotion_score?: number
    emotion_label?: string
    summary?: string
    system_prompt?: ReviewPromptSnapshot
    content?: string
    message?: string
  }> {
    yield* runAiGeneration(
      'market_recap',
      creditHeaders => streamNdjson('/api/market-recap/analyze', { as_of: asOf ?? null, focus: focus ?? '' }, { headers: creditHeaders, signal }),
      signal,
    )
  },

  /** AI 概念轮动分析 — 流式 NDJSON。 */
  async *rotationAnalyzeStream(days: number, focus?: string, kind?: 'concept' | 'industry', level?: number, signal?: AbortSignal): AsyncGenerator<{
    type: 'meta' | 'delta' | 'error' | 'done' | 'ping'
    days?: number
    summary?: string
    content?: string
    message?: string
  }> {
    yield* runAiGeneration(
      kind === 'industry' ? 'industry_rotation' : 'concept_rotation',
      creditHeaders => streamNdjson(
        '/api/rps/rotation-analyze',
        { days, focus: focus ?? '', kind: kind ?? 'concept', level: level ?? null },
        { headers: creditHeaders, signal },
      ),
      signal,
    )
  },
}
