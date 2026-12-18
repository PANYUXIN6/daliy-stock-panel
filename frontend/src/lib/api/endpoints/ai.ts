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
  MemoryCard,
  MemoryCardCreate,
  MemoryCardUpdate,
  MemoryDraftCard,
  MemoryListResponse,
  RecapPipelineArchiveResponse,
  RecapPipelineStreamEvent,
  RecapPipelineSummary,
  RecapPushResult,
  ReviewPromptConfig,
  ReviewPromptSnapshot,
  ReviewPublication,
  StageId,
} from '../types/review'

function createAiRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = [...bytes].map(b => b.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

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

  // ===== 四步白盒复盘与长期记忆库 =====
  async *recapPipelineRunStream(
    asOf?: string,
    focus?: string,
    signal?: AbortSignal,
  ): AsyncGenerator<RecapPipelineStreamEvent> {
    yield* runAiGeneration(
      'market_recap',
      creditHeaders => streamNdjson<RecapPipelineStreamEvent>(
        '/api/market-recap/pipeline/run',
        { as_of: asOf ?? null, focus: focus ?? '' },
        { headers: creditHeaders, signal },
      ),
      signal,
    )
  },

  async *recapPipelineRerunStream(
    params: { as_of: string; stage: StageId; focus?: string; reuse_slice?: boolean },
    signal?: AbortSignal,
  ): AsyncGenerator<RecapPipelineStreamEvent> {
    yield* runAiGeneration(
      'market_recap',
      creditHeaders => streamNdjson<RecapPipelineStreamEvent>(
        '/api/market-recap/pipeline/rerun',
        {
          as_of: params.as_of,
          stage: params.stage,
          focus: params.focus ?? '',
          reuse_slice: params.reuse_slice ?? false,
        },
        { headers: creditHeaders, signal },
      ),
      signal,
    )
  },

  recapPipelineArchive: (date?: string) =>
    request<RecapPipelineArchiveResponse>(
      `/api/market-recap/pipeline/archive${date ? `?date=${encodeURIComponent(date)}` : ''}`,
    ),

  recapPipelineDates: () =>
    request<{ dates: string[]; default_date?: string | null }>('/api/market-recap/pipeline/dates'),

  recapPipelineSummary: (date?: string) =>
    request<RecapPipelineSummary>(
      `/api/market-recap/pipeline/summary${date ? `?date=${encodeURIComponent(date)}` : ''}`,
    ),

  recapPipelinePush: (date: string) =>
    request<RecapPushResult>('/api/market-recap/pipeline/push', {
      method: 'POST',
      body: JSON.stringify({ date }),
    }),

  recapMemoriesList: (stage?: StageId) =>
    request<MemoryListResponse>(
      `/api/market-recap/memories${stage ? `?stage=${encodeURIComponent(stage)}` : ''}`,
    ),

  recapMemoryCreate: (card: MemoryCardCreate) =>
    request<MemoryCard>('/api/market-recap/memories', {
      method: 'POST',
      body: JSON.stringify(card),
    }),

  recapMemoryUpdate: (cardId: string, patch: MemoryCardUpdate) =>
    request<MemoryCard>(`/api/market-recap/memories/${encodeURIComponent(cardId)}`, {
      method: 'PUT',
      body: JSON.stringify(patch),
    }),

  recapMemoryDelete: (cardId: string) =>
    request<{ deleted: string }>(`/api/market-recap/memories/${encodeURIComponent(cardId)}`, {
      method: 'DELETE',
    }),

  recapMemoriesBatchCreate: (cards: MemoryCardCreate[]) =>
    request<{ cards: MemoryCard[] }>('/api/market-recap/memories/batch', {
      method: 'POST',
      body: JSON.stringify({ cards }),
    }),

  recapMemoriesDistill: (sourceText: string, sourceNote?: string, signal?: AbortSignal) =>
    request<{ drafts: MemoryDraftCard[] }>('/api/market-recap/memories/distill', {
      method: 'POST',
      body: JSON.stringify({
        source_text: sourceText,
        ...(sourceNote ? { source_note: sourceNote } : {}),
      }),
      headers: { 'X-AI-Request-ID': createAiRequestId() },
      timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
      signal,
    }),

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
