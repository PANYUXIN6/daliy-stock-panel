import { useEffect, useRef, useState, useCallback, type ComponentType } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import {
  X, Loader2, AlertTriangle, Copy, Check, RefreshCw,
  Settings2, Send, Wand2, Minimize2, History,
} from 'lucide-react'
import { cn } from '@/lib/cn'
import { copyText } from '@/lib/clipboard'
import { toast } from '@/components/Toast'
import { MarkdownRenderer } from '@/components/financials/MarkdownRenderer'
import type { AiFeature } from '@/lib/api'
import { useDialogBackdrop } from '@/lib/useDialogBackdrop'
import { useAiFeature } from '@/lib/useAiCredits'
import { AiCreditHint } from '@/components/AiCreditHint'

export type AnalysisPhase = 'loading' | 'streaming' | 'done' | 'error'

export interface StreamingTaskLike {
  symbol: string
  name?: string
  content?: string
  phase?: AnalysisPhase
  focus?: string
  error?: string
  created_at?: string
  summary?: string
  meta?: { summary?: string } | null
}

export interface StreamingAnalysisDialogProps {
  task: StreamingTaskLike | null
  mode: 'active' | 'history' | null
  minimized: boolean
  feature: AiFeature
  theme: 'purple' | 'sky'
  activeIcon: ComponentType<{ className?: string }>
  metaIcon: ComponentType<{ className?: string }>
  activeTitle: string
  preparingText: string
  loadingTitle: string
  loadingSubtitle: string
  doneFocusPlaceholder: string
  activeDisclaimer: string
  onMinimize: () => void
  onClose: () => void
  onStartAnalysis: (symbol: string, name: string, focus: string) => Promise<unknown> | void
}

const THEME_STYLES = {
  purple: {
    headerBg: 'from-purple-500/[0.06] via-fuchsia-500/[0.04]',
    iconBox: 'from-purple-500/20 to-fuchsia-500/15 border-purple-400/30',
    iconText: 'text-purple-300',
    streamingText: 'text-purple-300',
    streamingDot: 'bg-purple-400',
    spinnerRing: 'text-purple-400/40',
    retryBtn: 'bg-purple-500/15 border-purple-400/30 text-purple-300 hover:bg-purple-500/20',
    cursorBar: 'bg-purple-400',
    inputRing: 'focus:ring-purple-400/30',
    submitBtn: 'from-purple-500/20 to-fuchsia-500/15 border-purple-400/30 text-purple-300 hover:from-purple-500/30 hover:to-fuchsia-500/20',
  },
  sky: {
    headerBg: 'from-sky-500/[0.06] via-blue-500/[0.04]',
    iconBox: 'from-sky-500/20 to-blue-500/15 border-sky-400/30',
    iconText: 'text-sky-300',
    streamingText: 'text-sky-300',
    streamingDot: 'bg-sky-400',
    spinnerRing: 'text-sky-400/40',
    retryBtn: 'bg-sky-500/15 border-sky-400/30 text-sky-300 hover:bg-sky-500/20',
    cursorBar: 'bg-sky-400',
    inputRing: 'focus:ring-sky-400/30',
    submitBtn: 'from-sky-500/20 to-blue-500/15 border-sky-400/30 text-sky-300 hover:from-sky-500/30 hover:to-blue-500/20',
  },
} as const

function fmtRelative(iso: string): string {
  try {
    const diff = Date.now() - new Date(iso).getTime()
    if (diff < 60_000) return '刚刚'
    if (diff < 3600_000) return `${Math.floor(diff / 60_000)} 分钟前`
    if (diff < 86400_000) return `${Math.floor(diff / 3600_000)} 小时前`
    if (diff < 7 * 86400_000) return `${Math.floor(diff / 86400_000)} 天前`
    return new Date(iso).toLocaleDateString('zh-CN')
  } catch { return '' }
}

type ThemeTokens = (typeof THEME_STYLES)[keyof typeof THEME_STYLES]

function DialogBody({
  scrollRef,
  phase,
  content,
  error,
  themeTokens,
  ActiveIcon,
  loadingTitle,
  loadingSubtitle,
  onRetry,
}: {
  scrollRef: React.RefObject<HTMLDivElement>
  phase: AnalysisPhase
  content: string
  error: string
  themeTokens: ThemeTokens
  ActiveIcon: ComponentType<{ className?: string }>
  loadingTitle: string
  loadingSubtitle: string
  onRetry: () => void
}) {
  return (
    <div ref={scrollRef} className="flex-1 overflow-y-auto px-5 py-4 min-h-[280px]">
      {phase === 'loading' && !content && (
        <div className="flex flex-col items-center justify-center py-16 gap-3">
          <div className="relative">
            <div className={cn('h-10 w-10 rounded-full bg-gradient-to-br border flex items-center justify-center', themeTokens.iconBox)}>
              <ActiveIcon className={cn('h-4.5 w-4.5 animate-pulse', themeTokens.iconText)} />
            </div>
            <Loader2 className={cn('absolute -inset-1 h-12 w-12 animate-spin', themeTokens.spinnerRing)} style={{ animationDuration: '3s' }} />
          </div>
          <div className="text-xs text-secondary">{loadingTitle}</div>
          <div className="text-[10px] text-muted">{loadingSubtitle}</div>
        </div>
      )}

      {phase === 'error' && (
        <div className="flex flex-col items-center justify-center py-14 gap-3">
          <div className="h-11 w-11 rounded-full bg-danger/10 flex items-center justify-center">
            <AlertTriangle className="h-5 w-5 text-danger" />
          </div>
          <div className="text-sm font-medium text-foreground">分析失败</div>
          <div className="text-xs text-secondary text-center max-w-md px-4">{error}</div>
          {error.includes('AI') && (
            <button onClick={() => { window.location.href = `${import.meta.env.BASE_URL}settings?tab=ai` }}
              className="mt-1 inline-flex items-center gap-1.5 h-8 px-3 rounded-lg bg-elevated border border-border text-xs text-secondary hover:text-foreground transition-colors">
              <Settings2 className="h-3.5 w-3.5" /> 去配置 AI
            </button>
          )}
          <button onClick={onRetry}
            className={cn('mt-1 inline-flex items-center gap-1.5 h-8 px-3 rounded-lg border text-xs transition-colors', themeTokens.retryBtn)}>
            <RefreshCw className="h-3.5 w-3.5" /> 重试
          </button>
        </div>
      )}

      {(content || phase === 'streaming') && (
        <div className="relative">
          <MarkdownRenderer content={content} />
          {phase === 'streaming' && (
            <span className={cn('inline-block w-1.5 h-3.5 ml-0.5 align-middle animate-pulse rounded-sm', themeTokens.cursorBar)} />
          )}
        </div>
      )}
    </div>
  )
}

function DialogFooter({
  feature,
  themeTokens,
  phase,
  isHistory,
  isWorking,
  focus,
  onFocusChange,
  doneFocusPlaceholder,
  activeDisclaimer,
  quota,
  onStartNew,
  onNavigateConfig,
}: {
  feature: AiFeature
  themeTokens: ThemeTokens
  phase: AnalysisPhase
  isHistory: boolean
  isWorking: boolean
  focus: string
  onFocusChange: (value: string) => void
  doneFocusPlaceholder: string
  activeDisclaimer: string
  quota: { available: boolean; reason?: string | null; priceLabel: string }
  onStartNew: () => void
  onNavigateConfig?: () => void
}) {
  return (
    <div className="border-t border-border/50 bg-surface/60 px-5 py-3">
      <div className="flex items-center gap-2">
        <div className="flex items-center gap-1.5 text-[10px] text-muted shrink-0">
          <Wand2 className="h-3 w-3" />
          <span className="hidden sm:inline">关注重点</span>
        </div>
        <input
          type="text"
          value={focus}
          onChange={e => onFocusChange(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter' && (phase === 'done' || phase === 'error' || isHistory)) onStartNew() }}
          disabled={isWorking}
          placeholder={isHistory ? '修改关注重点,回车重新生成' : (phase === 'done' ? doneFocusPlaceholder : '可留空,留空则全面分析')}
          className={cn(
            'flex-1 h-8 px-3 rounded-lg bg-base ring-1 ring-border/30 text-xs text-foreground placeholder:text-muted/40',
            'focus:outline-none focus:ring-2 transition-shadow disabled:opacity-50',
            themeTokens.inputRing,
          )}
        />
        {isHistory ? (
          <button
            onClick={onStartNew}
            disabled={!quota.available}
            className={cn('inline-flex items-center gap-1.5 h-8 px-3 rounded-lg bg-gradient-to-r border text-xs font-medium transition-all shrink-0 disabled:opacity-40 disabled:cursor-not-allowed', themeTokens.submitBtn)}
            title={quota.reason || '以此关注点重新生成新报告'}
          >
            <RefreshCw className="h-3.5 w-3.5" />重新生成{quota.priceLabel ? ` · ${quota.priceLabel}` : ''}
          </button>
        ) : (
          <button
            onClick={onStartNew}
            disabled={isWorking || !quota.available}
            className={cn('inline-flex items-center gap-1.5 h-8 px-3 rounded-lg bg-gradient-to-r border text-xs font-medium transition-all shrink-0 disabled:opacity-40 disabled:cursor-not-allowed', themeTokens.submitBtn)}
            title={quota.reason || (focus.trim() ? '按关注重点重新分析' : '重新分析')}
          >
            {isWorking ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : phase === 'done' ? <RefreshCw className="h-3.5 w-3.5" /> : <Send className="h-3.5 w-3.5" />}
            {phase === 'done' ? '重新分析' : '分析'}{quota.priceLabel ? ` · ${quota.priceLabel}` : ''}
          </button>
        )}
      </div>
      <AiCreditHint feature={feature} className="mt-1.5" onNavigateConfig={onNavigateConfig} />
      <p className="mt-1.5 text-[10px] text-muted/50 leading-relaxed">
        {isHistory
          ? '历史报告为静态记录;修改关注重点后将作为新任务重新生成。报告仅供参考,不构成投资建议。'
          : activeDisclaimer}
      </p>
    </div>
  )
}

export function StreamingAnalysisDialog({
  task, mode, minimized, feature, theme,
  activeIcon: ActiveIcon, metaIcon: MetaIcon,
  activeTitle, preparingText, loadingTitle, loadingSubtitle,
  doneFocusPlaceholder, activeDisclaimer,
  onMinimize, onClose, onStartAnalysis,
}: StreamingAnalysisDialogProps) {
  const scrollRef = useRef<HTMLDivElement>(null)
  const [focus, setFocus] = useState('')
  const [copied, setCopied] = useState(false)

  const phase: AnalysisPhase = !task ? 'loading' : (task.phase ?? 'done')
  const content = task?.content ?? ''
  const summary = task ? (task.meta !== undefined ? task.meta?.summary : task.summary) : undefined
  const isHistory = mode === 'history'
  const isWorking = phase === 'loading' || phase === 'streaming'
  const open = !!task && !minimized
  const quota = useAiFeature(feature, open)
  const themeTokens = THEME_STYLES[theme]

  useEffect(() => {
    if (open && phase === 'streaming' && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight
    }
  }, [content, phase, open])

  useEffect(() => { setFocus(task?.focus ?? '') }, [task])

  const handleStartNew = useCallback(async () => {
    if (!task || !quota.available) return
    await onStartAnalysis(task.symbol, task.name ?? '', focus.trim())
  }, [task, focus, quota.available, onStartAnalysis])

  const handleCopy = async () => {
    if (!content) return
    const success = await copyText(content)
    if (!success) { toast('复制失败,请手动选择文本', 'error'); return }
    setCopied(true)
    toast('已复制到剪贴板', 'success')
    setTimeout(() => setCopied(false), 2000)
  }

  const backdrop = useDialogBackdrop(onClose, () => !isWorking)
  if (!open) return null
  const error = task?.error ?? ''

  return (
    <AnimatePresence>
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-sm p-4" {...backdrop}>
        <motion.div initial={{ opacity: 0, scale: 0.96, y: 12 }} animate={{ opacity: 1, scale: 1, y: 0 }} exit={{ opacity: 0, scale: 0.96, y: 12 }} transition={{ type: 'spring', damping: 26, stiffness: 320 }} className="w-full max-w-3xl max-h-[88vh] bg-surface/95 backdrop-blur-xl border border-border/50 rounded-2xl shadow-2xl flex flex-col overflow-hidden">
          <div className={cn('relative px-5 py-3.5 border-b border-border/50 bg-gradient-to-r to-transparent', themeTokens.headerBg)}>
            <div className="flex items-center gap-3">
              <div className={cn('flex h-9 w-9 items-center justify-center rounded-xl bg-gradient-to-br border shrink-0', themeTokens.iconBox)}>
                {isHistory ? <History className={cn('h-4.5 w-4.5', themeTokens.iconText)} /> : <ActiveIcon className={cn('h-4.5 w-4.5', themeTokens.iconText)} />}
              </div>
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <span className="text-sm font-semibold text-foreground truncate">{isHistory ? '历史分析报告' : activeTitle}</span>
                  {task && <span className="text-xs text-secondary truncate">{task.name}</span>}
                  {task && <span className="text-[10px] font-mono text-muted shrink-0">{task.symbol}</span>}
                </div>
                <div className="flex items-center gap-2 mt-0.5 text-[10px] text-muted">
                  {summary ? (
                    <span className="flex items-center gap-1 truncate"><MetaIcon className="h-2.5 w-2.5 shrink-0" /><span className="truncate">{summary}</span></span>
                  ) : isWorking ? <span>{preparingText}</span> : null}
                  {phase === 'streaming' && (
                    <span className={cn('flex items-center gap-1 shrink-0', themeTokens.streamingText)}>
                      <span className={cn('h-1.5 w-1.5 rounded-full animate-pulse', themeTokens.streamingDot)} />生成中
                    </span>
                  )}
                  {isHistory && task?.created_at && <span className="shrink-0">{fmtRelative(task.created_at)}</span>}
                </div>
              </div>
              <div className="flex items-center gap-1 shrink-0">
                {content && !isWorking && (
                  <button onClick={handleCopy} title="复制全文" className="p-1.5 rounded-lg hover:bg-elevated text-muted hover:text-foreground transition-colors">
                    {copied ? <Check className="h-4 w-4 text-emerald-400" /> : <Copy className="h-4 w-4" />}
                  </button>
                )}
                {!isHistory && isWorking && (
                  <button onClick={onMinimize} title="最小化为气泡,后台继续生成" className="p-1.5 rounded-lg hover:bg-elevated text-muted hover:text-foreground transition-colors">
                    <Minimize2 className="h-4 w-4" />
                  </button>
                )}
                {(!isWorking || isHistory) && (
                  <button onClick={onClose} title="关闭" className="p-1.5 rounded-lg hover:bg-elevated text-muted hover:text-foreground transition-colors">
                    <X className="h-4 w-4" />
                  </button>
                )}
              </div>
            </div>
          </div>

          <DialogBody scrollRef={scrollRef} phase={phase} content={content} error={error} themeTokens={themeTokens} ActiveIcon={ActiveIcon} loadingTitle={loadingTitle} loadingSubtitle={loadingSubtitle} onRetry={handleStartNew} />
          <DialogFooter feature={feature} themeTokens={themeTokens} phase={phase} isHistory={isHistory} isWorking={isWorking} focus={focus} onFocusChange={setFocus} doneFocusPlaceholder={doneFocusPlaceholder} activeDisclaimer={activeDisclaimer} quota={quota} onStartNew={handleStartNew} onNavigateConfig={onClose} />
        </motion.div>
      </motion.div>
    </AnimatePresence>
  )
}
