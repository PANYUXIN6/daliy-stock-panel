import { useState } from 'react'
import { AlertCircle, Bell, X } from 'lucide-react'
import { api, type LimitLadderStock, type MonitorRule } from '@/lib/api'
import { useDialogBackdrop } from '@/lib/useDialogBackdrop'
import { usePreferences } from '@/lib/useSharedQueries'
import { MissingCapChip } from '@/lib/capability-labels'
import type { Direction } from './helpers'

const VOL_UNITS = [
  { key: '1', label: '手', mult: 1 },
  { key: '10000', label: '万手', mult: 10000 },
]
const AMT_UNITS = [
  { key: '1', label: '元', mult: 1 },
  { key: '10000', label: '万元', mult: 10000 },
  { key: '100000000', label: '亿元', mult: 100000000 },
]
const PUSH_CHANNELS = [
  { key: 'feishu', label: '飞书' },
  { key: 'wecom', label: '企微' },
  { key: 'custom', label: '第三方' },
  { key: 'email', label: '邮件' },
] as const

export interface MonitorMenuProps {
  stock: LimitLadderStock
  direction: Direction
  sealMode: 'vol' | 'amount'
  monitorRule?: MonitorRule
  anchorRect: DOMRect
  hasDepth: boolean
  onClose: () => void
  onChanged: () => void
}

function useMonitorMenuState(stock: LimitLadderStock, direction: Direction, sealMode: 'vol' | 'amount', monitorRule: MonitorRule | undefined, onClose: () => void, onChanged: () => void) {
  const ruleId = `mr_ladder_${stock.symbol.replace(/[^a-zA-Z0-9]/g, '_').toLowerCase()}`
  const { data: prefs } = usePreferences()
  const webhookDefaultChannels = prefs?.webhook_default_channels ?? []

  const [metric, setMetric] = useState<'sealed_vol' | 'sealed_amount'>(
    monitorRule?.metric === 'sealed_amount' || (!monitorRule && sealMode === 'amount') ? 'sealed_amount' : 'sealed_vol',
  )
  const units = metric === 'sealed_amount' ? AMT_UNITS : VOL_UNITS
  const initUnit = (() => {
    if (!monitorRule || !monitorRule.threshold) return metric === 'sealed_amount' ? '100000000' : '10000'
    const thr = monitorRule.threshold
    const matched = [...units].reverse().find(u => thr >= u.mult && thr % u.mult === 0)
    return matched ? matched.key : units[0].key
  })()
  const [unitKey, setUnitKey] = useState(initUnit)
  const [threshold, setThreshold] = useState<string>(() => {
    if (!monitorRule || !monitorRule.threshold) return ''
    const mult = units.find(u => u.key === initUnit)?.mult ?? 1
    return String(monitorRule.threshold / mult)
  })
  const [pushChannels, setPushChannels] = useState<string[]>(monitorRule?.webhook_channels ?? webhookDefaultChannels)
  const [saving, setSaving] = useState(false)

  const togglePushChannel = (ch: string) =>
    setPushChannels(cur => cur.includes(ch) ? cur.filter(c => c !== ch) : [...cur, ch])
  const switchMetric = (m: 'sealed_vol' | 'sealed_amount') => {
    setMetric(m)
    setUnitKey(m === 'sealed_amount' ? '100000000' : '10000')
    setThreshold('')
  }

  const handleSave = async () => {
    const inputValue = Number(threshold)
    if (!threshold || isNaN(inputValue) || inputValue < 0) return
    const mult = units.find(u => u.key === unitKey)?.mult ?? 1
    setSaving(true)
    try {
      await api.monitorRuleSave({
        id: ruleId,
        name: `封单监控 · ${stock.name ?? stock.symbol}`,
        enabled: true,
        type: 'ladder',
        scope: 'symbols',
        symbols: [stock.symbol],
        direction: direction === 'down' ? 'down' : 'up',
        metric,
        threshold: Math.round(inputValue * mult),
        conditions: [],
        logic: 'and',
        cooldown_seconds: monitorRule?.cooldown_seconds ?? 600,
        severity: 'warn',
        message: '',
        webhook_channels: pushChannels,
      } as MonitorRule)
      onChanged()
      onClose()
    } catch { /* toast 已在 api 层处理 */ }
    finally { setSaving(false) }
  }

  const handleRemove = async () => {
    setSaving(true)
    try {
      await api.monitorRuleDelete(ruleId)
      onChanged()
      onClose()
    } catch { /* ignore */ }
    finally { setSaving(false) }
  }

  return { metric, units, unitKey, setUnitKey, threshold, setThreshold, pushChannels, togglePushChannel, saving, switchMetric, handleSave, handleRemove }
}

export function MonitorMenu({ stock, direction, sealMode, monitorRule, anchorRect, hasDepth, onClose, onChanged }: MonitorMenuProps) {
  const backdrop = useDialogBackdrop(onClose)
  const st = useMonitorMenuState(stock, direction, sealMode, monitorRule, onClose, onChanged)
  const warnLabel = direction === 'down' ? '翘板预警' : '炸板预警'
  const MENU_W = 240
  const MENU_H = 370
  const left = Math.max(8, Math.min(anchorRect.right - MENU_W, window.innerWidth - MENU_W - 8))
  const top = anchorRect.bottom + MENU_H > window.innerHeight ? Math.max(8, anchorRect.top - MENU_H) : anchorRect.bottom + 4

  return (
    <>
      <div className="fixed inset-0 z-40" {...backdrop} />
      <div className="fixed z-50 w-60 rounded-lg bg-surface border border-border shadow-xl text-xs overflow-hidden" style={{ left, top }}>
        <div className="flex items-center justify-between px-3 py-2 border-b border-border bg-elevated/40">
          <div className="flex items-center gap-1.5 min-w-0">
            <Bell className="h-3.5 w-3.5 text-amber-400 shrink-0" />
            <span className="font-medium text-foreground truncate">{stock.name ?? stock.symbol}</span>
          </div>
          <button onClick={onClose} className="text-muted hover:text-foreground shrink-0"><X className="h-3.5 w-3.5" /></button>
        </div>

        <div className="px-3 py-2.5 space-y-2.5">
          <div className="flex items-center gap-2">
            <span className="text-[10px] text-muted shrink-0">类型</span>
            <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${direction === 'down' ? 'bg-bear/15 text-bear' : 'bg-bull/15 text-bull'}`}>{warnLabel}</span>
          </div>
          <div className="flex items-center gap-2">
            <span className="text-[10px] text-muted shrink-0 w-8">指标</span>
            <div className="flex gap-0.5 flex-1 bg-elevated/50 rounded p-0.5">
              <button onClick={() => st.switchMetric('sealed_vol')} className={`flex-1 px-2 py-1 rounded text-[11px] transition-colors ${st.metric === 'sealed_vol' ? 'bg-surface text-foreground shadow-sm' : 'text-muted hover:text-secondary'}`}>封单量</button>
              <button onClick={() => st.switchMetric('sealed_amount')} className={`flex-1 px-2 py-1 rounded text-[11px] transition-colors ${st.metric === 'sealed_amount' ? 'bg-surface text-foreground shadow-sm' : 'text-muted hover:text-secondary'}`}>封单额</button>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <span className="text-[10px] text-muted shrink-0 w-8">阈值</span>
            <input type="number" value={st.threshold} onChange={e => st.setThreshold(e.target.value)} placeholder="≤ 报警" className="flex-1 min-w-0 h-7 px-2 rounded bg-base border border-border text-foreground text-center tabular-nums placeholder:text-muted/40 focus:outline-none focus:border-accent/50" />
            <select value={st.unitKey} onChange={e => st.setUnitKey(e.target.value)} className="h-7 px-1.5 rounded bg-base border border-border text-secondary text-[11px] focus:outline-none focus:border-accent/50 cursor-pointer">
              {st.units.map(u => <option key={u.key} value={u.key}>{u.label}</option>)}
            </select>
          </div>
          <div className="flex items-start gap-2">
            <span className="text-[10px] text-muted shrink-0 w-8">推送</span>
            <div className="flex flex-wrap gap-1">
              {PUSH_CHANNELS.map(ch => {
                const on = st.pushChannels.includes(ch.key)
                return (
                  <button key={ch.key} type="button" onClick={() => st.togglePushChannel(ch.key)} className={`inline-flex items-center gap-1 px-2 py-1 rounded-full text-[10px] font-medium transition-colors border cursor-pointer ${on ? 'bg-accent/15 text-accent border-accent/40' : 'bg-elevated/40 text-muted border-border hover:text-secondary'}`}>
                    <span className={`w-1.5 h-1.5 rounded-full ${on ? 'bg-accent' : 'bg-muted/50'}`} />
                    {ch.label}
                  </button>
                )
              })}
            </div>
          </div>
          {!hasDepth && (
            <div className="flex flex-col items-start gap-1.5 rounded border border-amber-400/30 bg-amber-400/5 px-2 py-1.5 text-[10px] leading-relaxed text-amber-400/90">
              <div className="flex items-start gap-1.5">
                <AlertCircle className="h-3 w-3 shrink-0 mt-px" />
                <span>需要五档盘口能力，请前往 设置 → 数据源 配置支持五档盘口的数据源</span>
              </div>
              <MissingCapChip capKey="depth5" />
            </div>
          )}
        </div>

        <div className="flex items-center gap-2 px-3 py-2.5 border-t border-border bg-elevated/30">
          {monitorRule && (
            <button onClick={st.handleRemove} disabled={st.saving || !hasDepth} className="shrink-0 h-7 px-2.5 rounded text-[11px] text-muted hover:text-danger hover:bg-danger/5 disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer transition-colors">关闭监控</button>
          )}
          <button onClick={st.handleSave} disabled={st.saving || !st.threshold || !hasDepth} title={!hasDepth ? '需要五档盘口能力，请前往 设置 → 数据源 配置' : ''} className="flex-1 h-7 rounded text-[11px] font-medium transition-all cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed bg-accent text-white hover:bg-accent/90 active:scale-[0.98] disabled:active:scale-100">
            {st.saving ? '保存中…' : !hasDepth ? '五档盘口不可用' : monitorRule ? '更新监控' : '开启监控'}
          </button>
        </div>
      </div>
    </>
  )
}
