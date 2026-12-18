/**
 * 订阅 recapPipelineStore 的 React hooks。
 *
 * mount 时订阅、unmount 时退订；切离 /review 或切换日期不中断模块级后台流。
 */
import { useSyncExternalStore } from 'react'
import {
  getRecapPipelineState,
  subscribeRecapPipeline,
  type RecapPipelineRunState,
  type RecapPipelineStoreState,
} from '@/lib/recapPipelineStore'

export function useRecapPipelineStore(): RecapPipelineStoreState {
  return useSyncExternalStore(
    subscribeRecapPipeline,
    getRecapPipelineState,
    getRecapPipelineState,
  )
}

export function useRecapPipelineRun(asOf: string): RecapPipelineRunState | null {
  const store = useRecapPipelineStore()
  return store.runsByDate[asOf] ?? null
}
