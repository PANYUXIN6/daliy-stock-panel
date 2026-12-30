import { useCallback, useEffect, useRef, useState, type ComponentType, type CSSProperties, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { accountStorage } from '@/lib/sessionRuntime'
import { cn } from '@/lib/cn'

export const ORDER_TYPE_LABEL: Record<string, string> = {
  market: '即时',
  next_open: '次日开盘',
  close: '当日收盘',
}

export const STATUS_LABEL: Record<string, string> = {
  pending: '待成交',
  filled: '已成交',
  cancelled: '已撤单',
  expired: '已过期',
}

export function fmtMoney(v: number | null | undefined, digits = 2) {
  if (v == null || Number.isNaN(Number(v))) return '--'
  return Number(v).toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

export function genAccountId() {
  return `acc_${Date.now().toString(36)}${Math.floor(Math.random() * 36).toString(36)}`
}

export function normalizeBase(values: Array<number | null | undefined>): Array<number | null> {
  const first = values.find((v): v is number => v != null && v > 0)
  if (!first) return values.map(() => null)
  return values.map(v => (v != null && v > 0 ? Number(((v / first) * 100).toFixed(2)) : null))
}

export const NEW_ACCOUNT_DEFAULTS_KEY = 'paper.newAccountDefaults'
export const PAPER_BASE_DEFAULTS_KEY = 'paper.baseDefaults.v1'

export type NewAccountDefaults = {
  cash?: string
  commissionWan?: string
  stampQian?: string
  slippageBps?: string
}

export function loadNewAccountDefaults(): Required<NewAccountDefaults> {
  let base: NewAccountDefaults = {}
  let last: NewAccountDefaults = {}
  try { base = JSON.parse(accountStorage.getItem(PAPER_BASE_DEFAULTS_KEY) || '{}') } catch { /* 忽略坏数据 */ }
  try { last = JSON.parse(accountStorage.getItem(NEW_ACCOUNT_DEFAULTS_KEY) || '{}') } catch { /* 忽略坏数据 */ }
  const src = { ...last, ...base }
  return {
    cash: src.cash ?? '1000000',
    commissionWan: src.commissionWan ?? '2.5',
    stampQian: src.stampQian ?? '0.5',
    slippageBps: src.slippageBps ?? '5',
  }
}

export function StatCard({ label, value, sub, valueClass, icon: Icon, iconCls }: {
  label: string
  value: string
  sub?: string
  valueClass?: string
  icon?: ComponentType<{ className?: string }>
  iconCls?: string
}) {
  return (
    <div className="rounded-card border border-border bg-surface px-4 py-3 transition-colors duration-150 hover:border-accent/25 hover:bg-elevated/30">
      <div className="flex items-center gap-1.5 text-[11px] text-muted">
        {Icon && <Icon className={cn('h-3.5 w-3.5', iconCls)} />}
        {label}
      </div>
      <div className={cn('mt-1 font-mono text-xl font-semibold tabular', valueClass)}>{value}</div>
      {sub && <div className="mt-0.5 text-[10px] text-muted">{sub}</div>}
    </div>
  )
}

export interface SuggestOption {
  value: string
  label: string
  left?: string
  hint?: ReactNode
  desc?: string
  badges?: string[]
}

function SuggestDropdown({
  dropStyle, listRef, loading, options, value, activeIdx, onPick,
}: {
  dropStyle: CSSProperties
  listRef: React.RefObject<HTMLDivElement>
  loading?: boolean
  options: SuggestOption[]
  value: string
  activeIdx: number
  onPick: (opt: SuggestOption) => void
}) {
  return createPortal(
    <div
      data-suggest-drop
      style={dropStyle}
      className="z-[70] flex animate-[sg-drop-in_120ms_ease-out] flex-col overflow-hidden rounded-xl border border-border bg-surface shadow-2xl shadow-black/60 ring-1 ring-black/30"
    >
      <div className="flex shrink-0 items-center justify-between border-b border-border/60 bg-elevated/40 px-3 py-1.5 text-[10px] text-muted">
        <span>{loading ? '搜索中…' : `${options.length} 个候选${value.trim() ? ` · “${value.trim()}”` : ''}`}</span>
        <span className="font-mono tracking-tight">↑↓ 导航 · ↵ 选中 · esc 关闭</span>
      </div>
      <div ref={listRef} className="min-h-0 flex-1 overflow-y-auto py-1 [&::-webkit-scrollbar]:w-1 [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-thumb]:bg-border">
        {loading && options.length === 0 ? (
          <div className="space-y-1 px-2 py-1.5">
            {[0, 1, 2].map(i => <div key={i} className="h-9 animate-pulse rounded-lg bg-elevated/60" style={{ animationDelay: `${i * 120}ms` }} />)}
          </div>
        ) : options.length === 0 ? (
          <div className="px-3 py-6 text-center text-[11px] text-muted">无匹配候选 · 换个关键词或检查输入</div>
        ) : (
          options.map((opt, i) => (
            <button
              key={opt.value}
              data-idx={i}
              type="button"
              onClick={() => onPick(opt)}
              className={cn(
                'relative mx-1 flex w-[calc(100%-8px)] flex-col gap-0.5 rounded-lg px-2.5 py-1.5 text-left transition-colors duration-75',
                i === activeIdx ? 'bg-accent/10' : 'hover:bg-elevated/70',
              )}
            >
              {i === activeIdx && <span className="absolute left-0 top-1/2 h-5 w-0.5 -translate-y-1/2 rounded-full bg-accent" />}
              <div className="flex min-w-0 items-center gap-1.5">
                {opt.left && <span className="shrink-0 font-mono text-[11px] text-secondary">{opt.left}</span>}
                <span className={cn('min-w-0 truncate text-xs', i === activeIdx ? 'text-accent' : 'text-foreground')}>{opt.label}</span>
                {(opt.badges ?? []).slice(0, 3).map(b => (
                  <span key={b} className="shrink-0 rounded bg-elevated px-1 py-px text-[9px] leading-4 text-muted">{b}</span>
                ))}
                {opt.hint}
              </div>
              {(opt.desc || opt.value !== opt.label) && (
                <div className="flex min-w-0 items-baseline gap-2">
                  {opt.desc && <span className="min-w-0 flex-1 truncate text-[10px] leading-4 text-muted">{opt.desc}</span>}
                  <span className="ml-auto shrink-0 font-mono text-[9px] text-muted/70">{opt.value}</span>
                </div>
              )}
            </button>
          ))
        )}
      </div>
    </div>,
    document.body,
  )
}

export function SuggestInput({
  value, onChange, options, onSelect, placeholder, className, loading,
}: {
  value: string
  onChange: (v: string) => void
  options: SuggestOption[]
  onSelect: (opt: SuggestOption) => void
  placeholder?: string
  className?: string
  loading?: boolean
}) {
  const [open, setOpen] = useState(false)
  const [activeIdx, setActiveIdx] = useState(-1)
  const containerRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const listRef = useRef<HTMLDivElement>(null)
  const [dropStyle, setDropStyle] = useState<CSSProperties | null>(null)

  const syncDropPos = useCallback(() => {
    const r = inputRef.current?.getBoundingClientRect()
    if (!r) return
    const below = window.innerHeight - r.bottom - 8
    const above = r.top > 300 && below < 200
    setDropStyle(above
      ? { position: 'fixed', left: r.left, top: r.top - 6, width: Math.max(r.width, 280), transform: 'translateY(-100%)', maxHeight: Math.max(160, Math.min(320, r.top - 8)) }
      : { position: 'fixed', left: r.left, top: r.bottom + 6, width: Math.max(r.width, 280), maxHeight: Math.max(160, Math.min(320, below)) })
  }, [])

  useEffect(() => {
    if (!open) { setDropStyle(null); return }
    syncDropPos()
    window.addEventListener('scroll', syncDropPos, true)
    window.addEventListener('resize', syncDropPos)
    return () => { window.removeEventListener('scroll', syncDropPos, true); window.removeEventListener('resize', syncDropPos) }
  }, [open, syncDropPos])

  useEffect(() => {
    function handleClick(e: MouseEvent) {
      const t = e.target as Element
      if (t.closest?.('[data-suggest-drop]')) return
      if (containerRef.current && !containerRef.current.contains(t)) setOpen(false)
    }
    document.addEventListener('mousedown', handleClick)
    return () => document.removeEventListener('mousedown', handleClick)
  }, [])

  useEffect(() => {
    if (activeIdx < 0 || !listRef.current) return
    listRef.current.querySelectorAll('button[data-idx]').forEach(btn => {
      if (Number(btn.getAttribute('data-idx')) === activeIdx) btn.scrollIntoView({ block: 'nearest' })
    })
  }, [activeIdx])

  const handlePick = (opt: SuggestOption) => { onSelect(opt); setOpen(false); setActiveIdx(-1) }
  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Escape') { setOpen(false); return }
    if (!open || options.length === 0) return
    if (e.key === 'ArrowDown') { e.preventDefault(); setActiveIdx(i => Math.min(i + 1, options.length - 1)) }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActiveIdx(i => Math.max(i - 1, 0)) }
    else if (e.key === 'Enter') { e.preventDefault(); const pick = options[activeIdx >= 0 ? activeIdx : 0]; if (pick) handlePick(pick) }
  }

  const showList = open && dropStyle && (loading || options.length > 0 || value.trim().length > 0)
  return (
    <div ref={containerRef} className="relative">
      <input
        ref={inputRef}
        type="text"
        value={value}
        onChange={e => { onChange(e.target.value); setOpen(true); setActiveIdx(0) }}
        onFocus={() => { setOpen(true); syncDropPos(); setActiveIdx(0) }}
        onKeyDown={handleKeyDown}
        placeholder={placeholder}
        className={className}
      />
      {showList && <SuggestDropdown dropStyle={dropStyle} listRef={listRef} loading={loading} options={options} value={value} activeIdx={activeIdx} onPick={handlePick} />}
    </div>
  )
}
