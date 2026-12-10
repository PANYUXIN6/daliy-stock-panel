/**
 * 看板布局持久化 hook — 后端偏好加载 + 本地改动防抖落盘。
 *
 * 返回 { items, setItems }:
 * - items: 本地有改动取本地, 否则取后端保存布局(规范化), 再退内置默认。
 * - setItems: 本地改动入口; 800ms 防抖保存到 PUT /preferences/dashboard-layout,
 *   与内置默认布局完全一致时存 null(清除), 让代码内置默认可随版本演进。
 */
import { useEffect, useMemo, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { ApiError, api, type Preferences } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { usePreferences } from '@/lib/useSharedQueries'
import { toast } from '@/components/Toast'
import { DEFAULT_LAYOUT } from './registry'
import { normalizeDashboardLayout } from './DashboardGrid'
import { toBlob, type DashboardItem } from './layout'

const SAVE_DEBOUNCE_MS = 800

export function useDashboardLayout(): {
  items: DashboardItem[]
  setItems: (next: DashboardItem[]) => void
} {
  const qc = useQueryClient()
  const { data: prefs } = usePreferences()
  const saved = useMemo(
    () => normalizeDashboardLayout(prefs?.dashboard_layout ?? undefined),
    [prefs?.dashboard_layout],
  )
  const [local, setLocal] = useState<DashboardItem[] | null>(null)

  useEffect(() => {
    if (local === null) return
    const blob = toBlob(local)
    const isDefault = JSON.stringify(blob.items) === JSON.stringify(DEFAULT_LAYOUT)
    const payload = isDefault ? null : blob
    const timer = window.setTimeout(() => {
      api.saveDashboardLayout(payload)
        .then((res) => {
          const nextLayout = res?.dashboard_layout !== undefined ? res.dashboard_layout : payload
          qc.setQueryData<Preferences>(QK.preferences, old => old ? { ...old, dashboard_layout: nextLayout } : old)
        })
        .catch((err) => {
          if (err instanceof DOMException && err.name === 'AbortError') return
          if (err instanceof ApiError && err.status === 401) return
          toast('看板布局保存失败，刷新后可能恢复原布局', 'error')
        })
    }, SAVE_DEBOUNCE_MS)
    return () => window.clearTimeout(timer)
  }, [local, qc])

  return { items: local ?? saved, setItems: setLocal }
}
