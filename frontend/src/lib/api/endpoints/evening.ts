import { request } from '../client'
import type {
  EveningBacktest,
  EveningIntradaySlot,
  EveningIntradaySlotName,
  EveningPersonal,
  EveningPersonalHistory,
  EveningReport,
  EveningReportStatus,
  IndexWaves,
} from '../types/evening'
import type {
  SectorReviewAvailability,
  SectorReviewMembers,
  SectorReviewMode,
  SectorReviewParams,
  SectorReviewResult,
} from '../types/market'

function sectorReviewQuery(params: object): string {
  return new URLSearchParams(Object.entries(params).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)])).toString()
}

export const eveningEndpoints = {
  indexWaves: (start: string, end: string, signal?: AbortSignal) =>
    request<IndexWaves>(`/api/evening-report/index-waves?${new URLSearchParams({ start, end })}`, { signal, quiet: true }),
  eveningBacktest: (params: Record<string, string>, signal?: AbortSignal) =>
    request<EveningBacktest>(`/api/evening-report/backtest?${new URLSearchParams(params)}`, { signal, quiet: true }),
  replayEvening: (start: string, end: string) =>
    request<{job_id: string}>('/api/evening-report/backtest/replay', { method: 'POST', body: JSON.stringify({ start, end }) }),
  eveningPersonal: (date: string, version: string, signal?: AbortSignal) => request<EveningPersonal>(`/api/evening-report/personal?${new URLSearchParams({ date, version })}`, { signal, quiet: true }),
  eveningHistory: (month: string, signal?: AbortSignal) => request<EveningPersonalHistory>(`/api/evening-report/history?${new URLSearchParams({ month })}`, { signal, quiet: true }),
  eveningReport: (date: string, version = '', signal?: AbortSignal) => request<EveningReport | EveningReportStatus>(`/api/evening-report?${new URLSearchParams({ date, mode: 'live', ...(version ? { version } : {}) })}`, { signal, quiet: true }),
  // 未指定日期时返回本地日历中截至北京时间今日的最近交易日状态。
  eveningReportStatus: (date = '', signal?: AbortSignal) => request<EveningReportStatus>(`/api/evening-report/status${date ? `?date=${encodeURIComponent(date)}` : ''}`, { signal, quiet: true }),
  eveningIntradaySlot: (date: string, slot: EveningIntradaySlotName, signal?: AbortSignal) =>
    request<EveningIntradaySlot>(`/api/evening-report/intraday-slot?${new URLSearchParams({ date, slot })}`, { signal, quiet: true }),
  eveningReportRebuild: (date: string, force = false) => request<{ job_id?: string; status: string; version?: string }>('/api/evening-report/rebuild', { method: 'POST', body: JSON.stringify(force ? { date, force: true } : { date }), quiet: true }),
  sectorReviewAvailability: (signal?: AbortSignal) => request<SectorReviewAvailability>('/api/sector-review/availability', { signal, quiet: true }),
  sectorReview: (mode: SectorReviewMode, params: SectorReviewParams, signal?: AbortSignal) => request<SectorReviewResult>(`/api/sector-review/${mode}?${sectorReviewQuery(params)}`, { signal, quiet: true }),
  sectorReviewMembers: (mode: SectorReviewMode, params: SectorReviewParams, sectorId: string, snapshotId: string, page: number, signal?: AbortSignal) => request<SectorReviewMembers>(`/api/sector-review/members?${sectorReviewQuery({ ...params, mode, sector_id: sectorId, snapshot_id: snapshotId, page, page_size: 30 })}`, { signal, quiet: true }),
}
