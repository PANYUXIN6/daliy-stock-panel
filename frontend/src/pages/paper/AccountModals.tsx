import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Settings, ShieldAlert, SlidersHorizontal } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { accountStorage } from '@/lib/sessionRuntime'
import { cn } from '@/lib/cn'
import { MethodHelp } from '@/components/MethodHelp'
import { Modal } from '@/components/Modal'
import { loadNewAccountDefaults, PAPER_BASE_DEFAULTS_KEY } from './shared'

export function FeeSettingsModal({ accId, fees, queue, onSaved, onClose }: {
  accId: string
  fees: { commission_pct: number; stamp_tax_pct: number; slippage_bps: number }
  queue: boolean
  onSaved: () => void
  onClose: () => void
}) {
  const [commissionWan, setCommissionWan] = useState((fees.commission_pct * 10000).toFixed(2))
  const [stampQian, setStampQian] = useState((fees.stamp_tax_pct * 1000).toFixed(2))
  const [slippageBps, setSlippageBps] = useState(String(fees.slippage_bps))
  const [queueOn, setQueueOn] = useState(queue)
  const [err, setErr] = useState<string | null>(null)
  const qc = useQueryClient()
  const m = useMutation({
    mutationFn: () => api.paperSettings({
      commission_pct: Number(commissionWan) / 10000,
      stamp_tax_pct: Number(stampQian) / 1000,
      slippage_bps: Number(slippageBps),
      queue_limit_orders: queueOn,
    }, accId),
    onSuccess: () => { qc.invalidateQueries({ queryKey: QK.paperAll }); onSaved() },
    onError: e => setErr(String((e as Error).message)),
  })
  const valid = Number(commissionWan) >= 0 && Number(commissionWan) <= 100
    && Number(stampQian) >= 0 && Number(stampQian) <= 50
    && Number(slippageBps) >= 0 && Number(slippageBps) <= 200
  const inputCls = 'mt-1 w-full rounded-btn border border-border bg-base px-2 py-1.5 font-mono text-sm outline-none focus:border-accent/50'

  return (
    <Modal onClose={onClose} labelledBy="fee-settings-title">
      <div className="p-5">
        <div className="flex items-center gap-2">
          <Settings className="h-4 w-4 text-accent" />
          <h3 id="fee-settings-title" className="text-sm font-semibold text-foreground">
            费用与撮合设置
            <span className="ml-1.5 font-mono text-[10px] text-muted">{accId}</span>
          </h3>
          <MethodHelp label="费用与撮合设置口径"><p>费用采用与回测相同的模型。</p></MethodHelp>
        </div>
        <p className="mt-2 text-[11px] leading-relaxed text-muted">新设置仅影响之后的成交，已有台账与统计沿用原记录。</p>
        <div className="mt-4 grid grid-cols-3 gap-2">
          <div>
            <label className="block text-[11px] text-muted">佣金 (万)</label>
            <input type="number" step="0.1" min="0" max="100" value={commissionWan} onChange={e => setCommissionWan(e.target.value)} className={inputCls} />
          </div>
          <div>
            <label className="block text-[11px] text-muted">印花税 (千, 卖出)</label>
            <input type="number" step="0.1" min="0" max="50" value={stampQian} onChange={e => setStampQian(e.target.value)} className={inputCls} />
          </div>
          <div>
            <label className="block text-[11px] text-muted">滑点 (bps)</label>
            <input type="number" step="1" min="0" max="200" value={slippageBps} onChange={e => setSlippageBps(e.target.value)} className={inputCls} />
          </div>
        </div>
        <label className="mt-4 flex cursor-pointer items-center justify-between rounded-btn border border-border bg-base px-3 py-2">
          <span className="text-xs text-secondary">
            涨跌停排队
            <span className="ml-1 text-[10px] text-muted">触及涨跌停不直接拒单, 转次日开盘重试 (最多顺延 3 日)</span>
          </span>
          <input type="checkbox" checked={queueOn} onChange={e => setQueueOn(e.target.checked)} className="h-4 w-4 shrink-0" />
        </label>
        <div className="mt-4 flex gap-2">
          <button onClick={() => m.mutate()} disabled={!valid || m.isPending} className="flex-1 rounded-btn bg-accent py-2 text-sm font-medium text-white transition-opacity hover:bg-accent/90 disabled:opacity-50">
            {m.isPending ? '保存中…' : '保存'}
          </button>
          <button onClick={onClose} className="rounded-btn border border-border px-4 text-sm text-secondary transition-colors hover:bg-elevated hover:text-foreground">取消</button>
        </div>
        {err && <div className="mt-2 rounded-btn bg-danger/10 px-2 py-1.5 text-[11px] text-danger">{err}</div>}
      </div>
    </Modal>
  )
}

export function BaseDefaultsModal({ onClose }: { onClose: () => void }) {
  const defaults = loadNewAccountDefaults()
  const [cash, setCash] = useState(defaults.cash)
  const [commissionWan, setCommissionWan] = useState(defaults.commissionWan)
  const [stampQian, setStampQian] = useState(defaults.stampQian)
  const [slippageBps, setSlippageBps] = useState(defaults.slippageBps)
  const [saved, setSaved] = useState(false)
  const hasBase = (() => { try { return !!accountStorage.getItem(PAPER_BASE_DEFAULTS_KEY) } catch { return false } })()
  const valid = Number(cash) > 0
    && Number(commissionWan) >= 0 && Number(commissionWan) <= 100
    && Number(stampQian) >= 0 && Number(stampQian) <= 50
    && Number(slippageBps) >= 0 && Number(slippageBps) <= 200
  const save = () => {
    try {
      accountStorage.setItem(PAPER_BASE_DEFAULTS_KEY, JSON.stringify({ cash, commissionWan, stampQian, slippageBps }))
      setSaved(true)
      setTimeout(onClose, 600)
    } catch { /* 存储不可用时静默 */ }
  }
  const reset = () => {
    try { accountStorage.removeItem(PAPER_BASE_DEFAULTS_KEY) } catch { /* 静默 */ }
    setCash('1000000'); setCommissionWan('2.5'); setStampQian('1'); setSlippageBps('5')
  }
  const inputCls = 'mt-1 w-full rounded-btn border border-border bg-base px-2 py-1.5 font-mono text-sm outline-none focus:border-accent/50'

  return (
    <Modal onClose={onClose} labelledBy="base-defaults-title">
      <div className="p-5">
        <div className="flex items-center gap-2">
          <SlidersHorizontal className="h-4 w-4 text-accent" />
          <h3 id="base-defaults-title" className="text-sm font-semibold text-foreground">基础配置 · 新账户默认</h3>
        </div>
        <p className="mt-2 text-[11px] leading-relaxed text-muted">
          新建账户 (单账户 / 批量) 自动加载以下默认值, 优先于「记住上次取值」;
          已有账户不受影响, 各账户费率仍可单独调整。
        </p>
        <label className="mt-4 block text-[11px] text-muted">初始虚拟资金 (元)</label>
        <input type="number" min="1" value={cash} onChange={e => setCash(e.target.value)} className={inputCls} />
        <div className="mt-3 grid grid-cols-3 gap-2">
          <div>
            <label className="block text-[11px] text-muted">佣金 (万)</label>
            <input type="number" step="0.1" min="0" max="100" value={commissionWan} onChange={e => setCommissionWan(e.target.value)} className={inputCls} />
          </div>
          <div>
            <label className="block text-[11px] text-muted">印花税 (千, 卖出)</label>
            <input type="number" step="0.1" min="0" max="50" value={stampQian} onChange={e => setStampQian(e.target.value)} className={inputCls} />
          </div>
          <div>
            <label className="block text-[11px] text-muted">滑点 (bps)</label>
            <input type="number" step="1" min="0" max="200" value={slippageBps} onChange={e => setSlippageBps(e.target.value)} className={inputCls} />
          </div>
        </div>
        <div className="mt-4 flex gap-2">
          <button onClick={save} disabled={!valid} className="flex-1 rounded-btn bg-accent py-2 text-sm font-medium text-white transition-opacity hover:bg-accent/90 disabled:opacity-50">
            {saved ? '已保存 ✓' : '保存为基础默认'}
          </button>
          {hasBase && (
            <button onClick={reset} className="rounded-btn border border-border px-3 text-xs text-muted transition-colors hover:border-warning/40 hover:text-warning" title="清除自定义基础配置, 回落内置默认 (100万 / 万2.5 / 千1 / 5bps)">
              恢复内置默认
            </button>
          )}
          <button onClick={onClose} className="rounded-btn border border-border px-4 text-sm text-secondary transition-colors hover:bg-elevated hover:text-foreground">取消</button>
        </div>
      </div>
    </Modal>
  )
}

export function DeleteAccountModal({ acc, name, holdingsCount, onClose, onDeleted }: {
  acc: string
  name?: string
  holdingsCount: number
  onClose: () => void
  onDeleted: () => void
}) {
  const [ack, setAck] = useState(false)
  const [forceHint, setForceHint] = useState<string | null>(null)
  const [forceMode, setForceMode] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const m = useMutation({
    mutationFn: (force: boolean) => api.paperDeleteAccount(force, acc),
    onSuccess: onDeleted,
    onError: e => {
      const msg = String((e as Error).message)
      if (msg.includes('force')) setForceHint(msg)
      else setErr(msg)
    },
  })

  return (
    <Modal onClose={onClose} labelledBy="del-acc-title">
      <div className="p-5">
        <div className="flex items-center gap-2">
          <ShieldAlert className="h-4 w-4 text-danger" />
          <h3 id="del-acc-title" className="text-sm font-semibold text-foreground">
            删除账户 <span className="font-medium">{name || acc}</span>
          </h3>
          <span className="font-mono text-[10px] text-muted">{acc}</span>
        </div>
        <p className="mt-2 rounded-btn bg-danger/[0.06] px-2.5 py-2 text-[11px] leading-relaxed text-danger">
          将永久删除该账户的全部数据: 成交台账、持仓、净值曲线与跟单规则, <b>不可恢复</b>。
          {holdingsCount > 0 && <> 当前还有 {holdingsCount} 个持仓标的。</>}
        </p>
        <label className="mt-3 flex cursor-pointer items-start gap-2 text-xs text-secondary">
          <input type="checkbox" checked={ack} onChange={e => setAck(e.target.checked)} className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          我已知晓该账户数据将被永久删除且无法找回
        </label>
        {forceHint && (
          <div className="mt-3 rounded-btn border border-warning/30 bg-warning/[0.08] px-2.5 py-2 text-[11px] leading-relaxed text-warning">
            {forceHint}
            {!forceMode && (
              <button onClick={() => setForceMode(true)} className="ml-1 underline underline-offset-2">我仍要删除全部数据 →</button>
            )}
          </div>
        )}
        <div className="mt-4 flex gap-2">
          <button
            onClick={() => m.mutate(forceMode)}
            disabled={!ack || m.isPending || (!!forceHint && !forceMode)}
            className={cn(
              'flex-1 rounded-btn py-2 text-sm font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-40',
              forceMode ? 'bg-danger hover:bg-danger/85' : 'bg-danger/70 hover:bg-danger',
            )}
          >
            {m.isPending ? '删除中…' : forceMode ? '强制删除 (含持仓)' : '删除账户'}
          </button>
          <button onClick={onClose} className="rounded-btn border border-border px-4 py-2 text-sm text-secondary transition-colors hover:bg-elevated hover:text-foreground">取消</button>
        </div>
        {err && <div className="mt-2 rounded-btn bg-danger/10 px-2 py-1.5 text-[11px] text-danger">{err}</div>}
      </div>
    </Modal>
  )
}
