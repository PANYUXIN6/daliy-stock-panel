import { useEffect, useRef, useState } from 'react'
import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useIsPresent } from 'framer-motion'
import { ChevronDown, ChevronRight, ExternalLink, RefreshCw } from 'lucide-react'
import { api } from '@/lib/api'
import { useCurrentUser } from '@/lib/auth'
import { cnDateFromUtc, cnDateTimeFromUtc } from '@/lib/format'
import { QK } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import { toast } from './Toast'

type Props = { symbol: string; assetType: 'stock' | 'index' | 'etf' | undefined }

export function StockAnnouncementsSection({ symbol, assetType }: Props) {
  const attempted = useRef(new Set<string>())
  // AnimatePresence 会在退场动画中保留弹窗节点，开始退场即取消首拉计时。
  const present = useIsPresent()
  useEffect(() => {
    if (!present) attempted.current.clear()
  }, [present])
  return assetType === 'stock' && present
    ? <Announcements key={symbol} symbol={symbol} attempted={attempted.current} />
    : null
}

function Announcements({ symbol, attempted }: { symbol: string; attempted: Set<string> }) {
  const isAdmin = useCurrentUser()?.role === 'admin'
  const client = useQueryClient()
  const [expanded, setExpanded] = useState(() => storage.stockAnnouncementsExpanded.get(true))
  const key = QK.stockAnnouncements(symbol)
  const query = useQuery({
    queryKey: key, queryFn: ({ signal }) => api.stockAnnouncements(symbol, signal),
    staleTime: 0, retry: false,
  })
  const pending = useIsMutating({ mutationKey: key }) > 0
  const { mutate, error } = useMutation({
    mutationKey: key,
    mutationFn: (_manual: boolean) => api.stockAnnouncementsRefresh(symbol),
    onSuccess: async snapshot => {
      const target = QK.stockAnnouncements(snapshot.symbol)
      await client.cancelQueries({ queryKey: target, exact: true })
      client.setQueryData(target, snapshot)
    },
    onError: (err, manual) => {
      if (manual) toast(err.message || '公告刷新失败，请稍后重试', 'error')
    },
  })
  const today = cnDateFromUtc(new Date().toISOString())
  const data = query.data
  useEffect(() => {
    if (!isAdmin || !query.isSuccess || query.isFetching || attempted.has(symbol) || pending ||
        cnDateFromUtc(data?.fetched_at) >= today) return
    const timer = window.setTimeout(() => {
      if (attempted.has(symbol)) return
      attempted.add(symbol)
      mutate(false)
    }, 400)
    return () => window.clearTimeout(timer)
  }, [isAdmin, attempted, symbol, data?.fetched_at, query.isSuccess, query.isFetching, pending, today, mutate])

  const manualRefresh = () => {
    attempted.add(symbol)
    mutate(true)
  }
  const freshCount = data?.items.filter(item => item.published_date >= today).length ?? 0
  const Arrow = expanded ? ChevronDown : ChevronRight
  const failure = error || query.error
  return (
    <section className="mt-3 rounded border border-border/50 bg-base/30 text-xs">
      <div className="flex min-h-8 items-center gap-2 px-2">
        <button type="button" aria-expanded={expanded} className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5 py-1 text-left" onClick={() => {
          storage.stockAnnouncementsExpanded.set(!expanded)
          setExpanded(!expanded)
        }}>
          <Arrow size={14} />
          <span className="font-semibold">近期公告</span>
          {data?.fetched_at && <span className="font-mono text-muted">{data.items.length}</span>}
          {freshCount > 0 && <span className="rounded bg-warning/10 px-1 text-[10px] text-warning">今日/预披露 {freshCount} 条</span>}
        </button>
        <span className="text-[10px] text-muted">{data?.fetched_at ? `更新于 ${cnDateTimeFromUtc(data.fetched_at).slice(5, 16)}` : '尚未拉取'}</span>
        {isAdmin && <button type="button" aria-label="刷新近期公告" disabled={pending} onClick={manualRefresh} className="flex shrink-0 items-center gap-1 text-secondary disabled:opacity-50">
          <RefreshCw size={12} className={pending ? 'animate-spin' : ''} />刷新
        </button>}
      </div>
      {expanded && (data?.items.length ? (
        <ul className="max-h-44 divide-y divide-border/40 overflow-y-auto border-t border-border/40 px-2">
          {data.items.map(item => <li key={item.id} className="flex items-center gap-2 py-1.5">
            <span className="shrink-0 font-mono text-[11px] text-muted" title={item.published_at ?? item.published_date}>{item.published_date}</span>
            {item.published_date >= today && <span className="shrink-0 text-[10px] text-warning">{item.published_date === today ? '今日' : '预披露'}</span>}
            {item.pdf_url ? (
              <a className="group flex min-w-0 items-center gap-1 hover:underline" href={item.pdf_url} target="_blank" rel="noopener noreferrer" title={item.title}>
                <span className="truncate">{item.title}</span><ExternalLink size={11} className="shrink-0 opacity-0 group-hover:opacity-100 group-focus:opacity-100" />
              </a>
            ) : <span className="truncate" title={item.title}>{item.title}</span>}
          </li>)}
        </ul>
      ) : (
        <div className="border-t border-border/40 px-3 py-2 text-muted" role="status">
          {pending || query.isLoading ? '正在同步近期公告…' : data?.fetched_at ? '近两周暂无上市公司公告' : <>
            {failure?.message || '尚未拉取近期公告'}
            {isAdmin && <button type="button" onClick={manualRefresh} className="ml-2 text-primary">立即拉取</button>}
          </>}
        </div>
      ))}
    </section>
  )
}
