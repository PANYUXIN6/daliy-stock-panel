/**
 * 模拟盘 (虚拟账户) — 多账户对比主视图 + 行展开账户操作。
 *
 * 子模块位于 ./paper/:
 * - shared.tsx: 公共格式化、默认值加载、StatCard、SuggestInput
 * - Charts.tsx: NavChart / CompareChart / NavSpark
 * - SetupCard.tsx / BatchCreateModal.tsx / AccountModals.tsx: 账户创建、基础配置、费用与删除弹窗
 * - OrderForm.tsx / AutoRulesPanel.tsx / AccountLedger.tsx / AccountPanel.tsx: 账户详情与台账
 */
import { Fragment, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Banknote, ChevronDown, ChevronUp, GitCompare, Plus, RefreshCw, SlidersHorizontal, Snowflake, Trash2, TrendingUp, Wallet } from 'lucide-react'
import { api, type PaperCompareRow } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useQuoteStatus } from '@/lib/useSharedQueries'
import { cn } from '@/lib/cn'
import { fmtPct, priceColorClass } from '@/lib/format'
import { MethodHelp } from '@/components/MethodHelp'
import { PageHeader } from '@/components/PageHeader'
import { Modal } from '@/components/Modal'
import { fmtMoney, genAccountId, StatCard } from './paper/shared'
import { CompareChart, NavSpark } from './paper/Charts'
import { BaseDefaultsModal, DeleteAccountModal } from './paper/AccountModals'
import { SetupCard } from './paper/SetupCard'
import { BatchCreateModal } from './paper/BatchCreateModal'
import { AccountPanel } from './paper/AccountPanel'

type CmpSortKey = 'name' | 'total' | 'pnl_pct' | 'day_change_pct' | 'win_rate' | 'profit_loss_ratio' | 'rounds' | 'holdings_count' | 'last_nav_date' | 'realized_pnl' | 'max_drawdown'

function displayTotal(r: PaperCompareRow): number {
  return r.estimating ? (r.live_total ?? r.total) : r.total
}

function displayPnlPct(r: PaperCompareRow): number | null {
  return r.estimating ? (r.live_pnl_pct ?? r.pnl_pct) : r.pnl_pct
}

const CMP_NULLABLE: Partial<Record<CmpSortKey, (r: PaperCompareRow) => boolean>> = {
  pnl_pct: r => displayPnlPct(r) == null,
  day_change_pct: r => r.day_change_pct == null,
  profit_loss_ratio: r => r.profit_loss_ratio == null,
  last_nav_date: r => r.last_nav_date == null,
  max_drawdown: r => r.max_drawdown == null,
}

function cmpSortVal(k: CmpSortKey, r: PaperCompareRow): string | number {
  switch (k) {
    case 'name': return r.name
    case 'total': return displayTotal(r)
    case 'pnl_pct': return displayPnlPct(r) ?? 0
    case 'day_change_pct': return r.day_change_pct ?? 0
    case 'win_rate': return r.win_rate ?? 0
    case 'profit_loss_ratio': return r.profit_loss_ratio ?? 0
    case 'rounds': return r.rounds ?? 0
    case 'holdings_count': return r.holdings_count ?? 0
    case 'last_nav_date': return r.last_nav_date ?? ''
    case 'realized_pnl': return r.realized_pnl ?? 0
    case 'max_drawdown': return -(r.max_drawdown ?? 0)
  }
}

function RankBadge({ rank, accent }: { rank: number; accent?: boolean }) {
  return (
    <span className={cn(
      'inline-flex h-5 w-5 items-center justify-center rounded-full font-mono text-[11px] font-semibold',
      accent && rank === 1 ? 'bg-accent/20 text-accent' : accent && rank <= 3 ? 'bg-elevated text-secondary' : 'text-muted',
    )}>
      {rank}
    </span>
  )
}

function SortTh({ label, sortKey, sort, onSort, align = 'left', title }: {
  label: string
  sortKey: CmpSortKey
  sort: { key: CmpSortKey; desc: boolean }
  onSort: (k: CmpSortKey) => void
  align?: 'left' | 'right'
  title?: string
}) {
  const active = sort.key === sortKey
  return (
    <th className={cn('group/th py-1.5 font-medium', align === 'right' && 'text-right')}>
      <button type="button" title={title} onClick={() => onSort(sortKey)} className={cn('inline-flex items-center gap-0.5 transition-colors hover:text-foreground', active && 'text-foreground')}>
        {label}
        {active ? (sort.desc ? <ChevronDown className="h-2.5 w-2.5 opacity-80" /> : <ChevronUp className="h-2.5 w-2.5 opacity-80" />)
          : <ChevronDown className="h-2.5 w-2.5 opacity-0 transition-opacity group-hover/th:opacity-40" />}
      </button>
    </th>
  )
}

export function Paper() {
  const qc = useQueryClient()
  const [draftId, setDraftId] = useState<string | null>(null)
  const [setupOpen, setSetupOpen] = useState(false)
  const close = () => { setSetupOpen(false); setDraftId(null) }
  return (
    <>
      <CompareView onCreateSingle={() => { setDraftId(genAccountId()); setSetupOpen(true) }} />
      {setupOpen && (
        <Modal onClose={close} labelledBy="setup-card-title" panelClassName="w-[94vw] max-w-md bg-surface border border-border rounded-card shadow-xl">
          <SetupCard accId={draftId ?? 'default'} onDone={() => { qc.invalidateQueries({ queryKey: QK.paperAll }); close() }} onCancel={close} />
        </Modal>
      )}
    </>
  )
}

function CompareTable({
  rows, sorted, sort, onSort, expanded, onToggleExpand, onFreeze, freezePending, onDelete,
}: {
  rows: PaperCompareRow[]
  sorted: PaperCompareRow[]
  sort: { key: CmpSortKey; desc: boolean }
  onSort: (k: CmpSortKey) => void
  expanded: string | null
  onToggleExpand: (acc: string | null) => void
  onFreeze: (acc: string, frozen: boolean) => void
  freezePending: boolean
  onDelete: (r: PaperCompareRow) => void
}) {
  return (
    <div className="rounded-card border border-border bg-surface p-4">
      <div className="flex items-center gap-2">
        <div className="text-sm font-medium">收益对比</div>
        <span className="text-[10px] text-muted">点表头排序 · 点行展开完整账户操作</span>
        <span className="ml-auto text-[10px] text-muted" title="定版字段结算后更新; 盘中快照就绪时总资产/收益显示实时估算 (估 徽标)">
          {rows.some(r => r.estimating) ? '总资产 / 收益为盘中实时估算 · 其余截至最近结算日' : '数据截至最近结算日'}
        </span>
      </div>
      <div className="mt-2 overflow-x-auto">
        <table className="w-full min-w-[1100px] text-xs">
          <thead>
            <tr className="border-b border-border text-left text-[10px] text-muted">
              <th className="py-1.5 pr-1 font-medium">#</th>
              <SortTh label="账户" sortKey="name" sort={sort} onSort={onSort} />
              <SortTh label="总资产" sortKey="total" sort={sort} onSort={onSort} align="right" title="盘中快照就绪时使用实时估算, 否则使用定版值" />
              <SortTh label="累计收益" sortKey="pnl_pct" sort={sort} onSort={onSort} align="right" />
              <SortTh label="最新日" sortKey="day_change_pct" sort={sort} onSort={onSort} align="right" title="最近两个定版净值的涨跌" />
              <SortTh label="已实现" sortKey="realized_pnl" sort={sort} onSort={onSort} align="right" title="FIFO 回合已落袋盈亏 (含费用)" />
              <SortTh label="回撤" sortKey="max_drawdown" sort={sort} onSort={onSort} align="right" title="定版净值序列最大回撤" />
              <SortTh label="胜率" sortKey="win_rate" sort={sort} onSort={onSort} align="right" />
              <SortTh label="盈亏比" sortKey="profit_loss_ratio" sort={sort} onSort={onSort} align="right" title="平均盈利回合 / 平均亏损回合, 无亏损回合时为空" />
              <SortTh label="回合" sortKey="rounds" sort={sort} onSort={onSort} align="right" title="FIFO 配对的完整买卖回合" />
              <SortTh label="持仓" sortKey="holdings_count" sort={sort} onSort={onSort} align="right" />
              <th className="py-1.5 text-center font-medium">净值趋势</th>
              <SortTh label="最近结算" sortKey="last_nav_date" sort={sort} onSort={onSort} align="right" />
              <th className="sticky right-0 z-10 w-16 border-l border-border/60 bg-surface/95 py-1.5 text-center font-medium backdrop-blur-sm" title="冻结切换 / 删除账户">操作</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((r, i) => {
              const open = expanded === r.account
              return (
                <Fragment key={r.account}>
                  <tr
                    className={cn('cursor-pointer border-t border-border/50 transition-colors hover:bg-elevated/40', open && 'bg-elevated/30', r.status === 'frozen' && !open && 'opacity-60')}
                    onClick={() => onToggleExpand(open ? null : r.account)}
                  >
                    <td className="py-2 pr-1" title="当前排序列位 (仅按累计收益降序时高亮为收益名次)"><RankBadge rank={i + 1} accent={sort.key === 'pnl_pct' && sort.desc} /></td>
                    <td className="py-2">
                      <div className="flex items-center gap-1.5">
                        <span className="max-w-44 truncate text-xs font-medium">{r.name}</span>
                        {r.status === 'frozen' && <span className="rounded-full bg-warning/15 px-1.5 py-px text-[9px] leading-4 text-warning">冻结</span>}
                        {(r.auto_rules ?? []).slice(0, 2).map((ar, j) => (
                          <span key={`${ar.match_id}-${j}`} className={cn('max-w-32 truncate rounded-full px-1.5 py-px text-[9px] leading-4', ar.enabled ? 'bg-accent/10 text-accent' : 'bg-elevated text-muted')} title={`${ar.name} · ${ar.match_kind === 'strategy' ? '跟策略' : '跟规则'} ${ar.match_id}${ar.side === 'sell' ? ' · 卖出方向' : ''}`}>
                            {ar.name}{ar.side === 'sell' ? '·卖' : ''}
                          </span>
                        ))}
                        {(r.auto_rules?.length ?? 0) > 2 && <span className="shrink-0 text-[9px] text-muted" title={r.auto_rules!.slice(2).map(a => a.name).join(' / ')}>+{r.auto_rules!.length - 2}</span>}
                      </div>
                      <div className="font-mono text-[10px] text-muted">{r.account}</div>
                    </td>
                    <td className="py-2 text-right font-mono tabular">
                      <span className="inline-flex items-baseline justify-end gap-1">
                        {fmtMoney(displayTotal(r), 0)}
                        {r.estimating && <span className="text-[9px] font-sans text-accent" title="盘中快照价实时估算, 收盘后定版">估</span>}
                      </span>
                    </td>
                    <td className="py-2 text-right font-mono font-semibold tabular">
                      <span className={priceColorClass((displayPnlPct(r) ?? 0) / 100)}>{fmtPct((displayPnlPct(r) ?? 0) / 100)}</span>
                    </td>
                    <td className="py-2 text-right font-mono tabular">
                      {r.day_change_pct != null ? <span className={priceColorClass(r.day_change_pct / 100)}>{fmtPct(r.day_change_pct / 100)}</span> : <span className="text-muted">—</span>}
                    </td>
                    <td className={cn('py-2 text-right font-mono tabular', priceColorClass(r.realized_pnl ?? 0))}>{(r.realized_pnl ?? 0) >= 0 ? '+' : ''}{fmtMoney(r.realized_pnl ?? 0, 0)}</td>
                    <td className="py-2 text-right font-mono tabular text-secondary">{r.max_drawdown != null ? (r.max_drawdown > 0 ? `-${r.max_drawdown.toFixed(1)}%` : '0.0%') : <span className="text-muted">—</span>}</td>
                    <td className="py-2 text-right font-mono tabular text-secondary">{r.win_rate.toFixed(1)}%</td>
                    <td className="py-2 text-right font-mono tabular text-secondary">{r.profit_loss_ratio != null ? r.profit_loss_ratio : <span className="text-muted">—</span>}</td>
                    <td className="py-2 text-right font-mono tabular text-muted">{r.rounds}</td>
                    <td className="py-2 text-right font-mono tabular text-secondary">{r.holdings_count ?? 0}</td>
                    <td className="py-1.5"><NavSpark nav={r.nav} /></td>
                    <td className="py-2 text-right font-mono text-[11px] text-muted">{r.last_nav_date ?? '—'}</td>
                    <td className="sticky right-0 z-10 border-l border-border/60 bg-surface/95 py-2 text-right backdrop-blur-sm" onClick={e => e.stopPropagation()}>
                      <div className="flex items-center justify-end gap-0.5">
                        <button onClick={() => onFreeze(r.account, r.status !== 'frozen')} disabled={freezePending} className={cn('rounded p-1 transition-colors', r.status === 'frozen' ? 'text-warning hover:bg-warning/10' : 'text-muted hover:bg-elevated hover:text-warning')} title={r.status === 'frozen' ? '解冻账户 (恢复下单与跟单)' : '冻结账户 (拒绝新订单, 持仓只读)'}>
                          <Snowflake className="h-3.5 w-3.5" />
                        </button>
                        <button onClick={() => onDelete(r)} className="rounded p-1 text-muted transition-colors hover:bg-danger/10 hover:text-danger" title="删除账户 (含全部数据, 需二次确认)">
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                        <ChevronDown className={cn('ml-0.5 inline h-3.5 w-3.5 text-muted transition-transform duration-150', open && 'rotate-180')} />
                      </div>
                    </td>
                  </tr>
                  {open && (
                    <tr className="border-t border-border/50 bg-base/40">
                      <td colSpan={14} className="px-4 py-4">
                        <AccountPanel acc={r.account} name={r.name} onDeleted={() => onToggleExpand(null)} />
                      </td>
                    </tr>
                  )}
                </Fragment>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function CompareView({ onCreateSingle }: { onCreateSingle: () => void }) {
  const [createOpen, setCreateOpen] = useState(false)
  const [baseOpen, setBaseOpen] = useState(false)
  const [expanded, setExpanded] = useState<string | null>(null)
  const [deleting, setDeleting] = useState<PaperCompareRow | null>(null)
  const qc = useQueryClient()
  const [sort, setSort] = useState<{ key: CmpSortKey; desc: boolean }>({ key: 'pnl_pct', desc: true })
  const onSortCmp = (k: CmpSortKey) => setSort(s => (s.key === k ? { key: k, desc: !s.desc } : { key: k, desc: k !== 'name' }))
  const freezeM = useMutation({
    mutationFn: (args: { acc: string; frozen: boolean }) => api.paperFreeze(args.frozen, args.acc),
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.paperAll }),
  })
  const { data: quoteStatus } = useQuoteStatus()
  const cmpQ = useQuery({
    queryKey: QK.paperCompare,
    queryFn: api.paperCompare,
    refetchInterval: () => (quoteStatus?.is_trading_hours === false ? 300_000 : 60_000),
    placeholderData: (prev: any) => prev,
  })

  const rows = cmpQ.data?.accounts ?? []
  const byPnl = useMemo(() => [...rows].sort((a, b) => (displayPnlPct(b) ?? -1e9) - (displayPnlPct(a) ?? -1e9)), [rows])
  const sorted = useMemo(() => {
    const dir = sort.desc ? -1 : 1
    const isNull = CMP_NULLABLE[sort.key]
    return [...rows].sort((a, b) => {
      if (isNull) {
        const na = isNull(a), nb = isNull(b)
        if (na || nb) return na === nb ? 0 : na ? 1 : -1
      }
      const va = cmpSortVal(sort.key, a)
      const vb = cmpSortVal(sort.key, b)
      const c = typeof va === 'string' || typeof vb === 'string' ? String(va).localeCompare(String(vb), 'zh-Hans-CN') : va - vb
      return c * dir
    })
  }, [rows, sort])

  const chartRows = byPnl.filter(r => r.nav.length > 0).slice(0, 8)
  const avgPct = rows.length > 0 ? rows.reduce((s, r) => s + (displayPnlPct(r) ?? 0), 0) / rows.length : null
  const totalAssets = rows.reduce((s, r) => s + displayTotal(r), 0)

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <PageHeader
        title="模拟盘"
        className="flex-col items-stretch sm:flex-row sm:items-center"
        subtitle="多账户并行对比 · 点表头排序，点行展开账户操作"
        right={
          <div className="flex shrink-0 flex-wrap items-center gap-2 whitespace-nowrap">
            <div className="inline-flex items-center">
              <button onClick={() => setCreateOpen(true)} className="flex items-center gap-1 rounded-btn bg-accent px-2.5 py-1 text-[11px] font-medium text-white transition-opacity hover:bg-accent/90">
                <Plus className="h-3 w-3" />批量创建账户
              </button>
              <MethodHelp label="批量账户对比口径"><p>同批账户使用相同的本金、费率与跟单参数，各绑定一条策略或监控规则。</p></MethodHelp>
            </div>
            <button onClick={onCreateSingle} className="flex items-center gap-0.5 rounded-btn border border-border px-2 py-1 text-[11px] text-muted transition-colors hover:border-accent/40 hover:text-accent" title="新建单个虚拟账户 (原流程)">
              <Plus className="h-3 w-3" />单账户
            </button>
            <button onClick={() => setBaseOpen(true)} className="flex items-center gap-1 rounded-btn border border-border px-2 py-1 text-[11px] text-muted transition-colors hover:border-accent/40 hover:text-accent" title="新建账户的默认初始资金与费率 (佣金/印花税/滑点), 创建时自动加载">
              <SlidersHorizontal className="h-3 w-3" />基础配置
            </button>
            <button onClick={() => cmpQ.refetch()} className="flex items-center gap-1 rounded-btn border border-border px-2 py-1 text-[11px] text-muted transition-colors hover:border-accent/40 hover:text-accent">
              <RefreshCw className={cn('h-3 w-3', cmpQ.isFetching && 'animate-spin')} />刷新
            </button>
          </div>
        }
      />
      <div className="min-h-0 flex-1 overflow-y-auto p-5">
        {cmpQ.isLoading ? (
          <div className="py-16 text-center text-sm text-muted">加载中…</div>
        ) : cmpQ.isError ? (
          <div className="py-16 text-center text-sm text-danger">
            对比数据加载失败
            <button onClick={() => cmpQ.refetch()} className="ml-2 rounded-btn border border-border px-2 py-0.5 text-xs text-secondary hover:text-foreground">重试</button>
          </div>
        ) : rows.length === 0 ? (
          <div className="mx-auto mt-16 max-w-md rounded-card border border-dashed border-border bg-surface/50 px-6 py-14 text-center">
            <GitCompare className="mx-auto h-8 w-8 text-muted/50" />
            <div className="mt-3 text-sm font-medium">还没有对比账户</div>
            <div className="mt-1.5 text-xs leading-relaxed text-muted">同本金、同费率批量创建一批账户, 各绑一个策略或监控规则, 信号自动跟单 — 同口径的并行对比才有参考意义。</div>
            <div className="mt-4 flex justify-center gap-2">
              <button onClick={() => setCreateOpen(true)} className="flex items-center gap-1 rounded-btn bg-accent px-3 py-1.5 text-xs font-medium text-white transition-opacity hover:bg-accent/90"><Plus className="h-3.5 w-3.5" />批量创建账户</button>
              <button onClick={onCreateSingle} className="rounded-btn border border-border px-3 py-1.5 text-xs text-secondary transition-colors hover:bg-elevated hover:text-foreground">先建一个单账户</button>
            </div>
          </div>
        ) : (
          <div className="space-y-4">
            <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
              <StatCard label="对比账户" value={String(rows.length)} icon={Wallet} iconCls="text-accent" />
              <StatCard label="合计虚拟资产" value={fmtMoney(totalAssets, 0)} icon={Banknote} iconCls="text-muted" />
              <StatCard label="平均累计收益" value={avgPct == null ? '—' : fmtPct(avgPct / 100)} valueClass={priceColorClass((avgPct ?? 0) / 100)} icon={TrendingUp} iconCls={priceColorClass((avgPct ?? 0) / 100)} />
              <StatCard label="收益最高" value={byPnl[0].name} sub={byPnl.length > 1 ? `+${(displayPnlPct(byPnl[0]) ?? 0).toFixed(2)}% 高于第2名 ${((displayPnlPct(byPnl[0]) ?? 0) - (displayPnlPct(byPnl[1]) ?? 0)).toFixed(2)}pct` : undefined} valueClass="text-accent" icon={TrendingUp} iconCls="text-accent" />
            </div>
            {chartRows.length > 1 && (
              <div className="rounded-card border border-border bg-surface p-4">
                <div className="text-sm font-medium">归一化净值叠加 <span className="ml-1 text-[10px] text-muted">起点 = 1, 收益前 8 名 · 不同本金公平对比</span></div>
                <CompareChart rows={chartRows} />
              </div>
            )}
            <CompareTable rows={rows} sorted={sorted} sort={sort} onSort={onSortCmp} expanded={expanded} onToggleExpand={setExpanded} onFreeze={(acc, frozen) => freezeM.mutate({ acc, frozen })} freezePending={freezeM.isPending} onDelete={setDeleting} />
          </div>
        )}
      </div>
      {createOpen && <BatchCreateModal onClose={() => setCreateOpen(false)} onCreated={() => setCreateOpen(false)} />}
      {baseOpen && <BaseDefaultsModal onClose={() => setBaseOpen(false)} />}
      {deleting && (
        <DeleteAccountModal acc={deleting.account} name={deleting.name} holdingsCount={deleting.holdings_count ?? 0} onClose={() => setDeleting(null)} onDeleted={() => { setDeleting(null); setExpanded(null); qc.invalidateQueries({ queryKey: QK.paperAll }) }} />
      )}
    </div>
  )
}
