import { AbnormalMoveDetails } from '@/components/AbnormalMove'
import type { EveningObservation, EveningPerformance, EveningPersonalRecord, EveningVariable } from '@/lib/api'
import { fmtPct, fmtPrice, fmtVolume, priceColorClass } from '@/lib/format'
import { boardLabels, phaseLabels } from './EveningFilters'

const variableNames: Record<string, string> = {
  high_10d: '10日最高价', high_60d: '60日最高价', pullback_10d: '距10日高点回撤', low_5d: '5日最低价',
  volume_ratio_5d: '当日量与此前5日均量比', amount_ratio_fallback_5d: '次新股5日成交额比',
  amount_mean_5d: '5日均额', amount_max_5d: '5日最大成交额', amount_median_20d_prior: '此前20日成交额中位数',
  amount_ratio_20d: '量能放大比', close_position: '收盘位置', upper_shadow: '上影比例', touched_limit_up: '触及涨停',
  one_word_limit_up: '一字涨停', prev_one_word_limit_up: '前一日一字涨停', return_20d_prior: '截至昨日的20日涨幅',
  breakout_20d_close: '突破此前20日最高收盘', prior_highest_close: '此前20日最高收盘', limit_up_price: '当日涨停价',
  raw_close: '报告日收盘价', amount_day: '当日成交额', amount_median_20d: '20日成交额中位数',
  change_pct: '当日涨跌幅', return_3d: '3日涨幅', return_5d: '5日涨幅', return_10d: '10日涨幅', return_20d: '20日涨幅',
  identity_score: '辨识度', effective_identity_score: '广义辨识度', space_score: '空间分', high_proximity: '距60日高点比例', acceleration_5_20: '5/20日加速比',
  limit_up_count_20d: '20日涨停次数', consecutive_limit_ups: '连续涨停', ma5: '5日均线', ma10: '10日均线', ma20: '20日均线', bull_bear_line: '多空线',
  distance_ma5: '距5日均线', distance_ma10: '距10日均线', distance_ma20: '距20日均线', distance_bull_bear: '距多空线',
  daily_amplitude: '日振幅',
  rising_lows_3d: '三日低点抬高', intraday_drawdown: '日内高点回撤', first_wave_pullback: '首波回调',
  current_wave_index: '当前主升段', completed_wave_count: '已确认高点段数', first_impulse_return: '首段涨幅',
  retrace_pct: '回撤占首段涨幅比例', provisional_retrace_pct: '候选回撤比例', pivot_density: '20日摆动密度',
  first_pullback_active: '首波观察窗口有效', atr14_pct: '14日ATR占收盘比',
  low_vs_previous: '较前一交易日低点', pullback_volume_mean: '回调均量', impulse_volume_mean: '上涨段均量',
  pullback_volume_ratio: '回调与上涨段均量比', close_vs_open: '收盘相对开盘涨幅', relative_lead_score: '综合领先分',
  beta_pos: '顺风弹性(Beta+)', beta_neg: '逆风弹性(Beta-)', bypass_stalled: '绕异动次日滞涨', asymmetric_weakness: '只跟跌不跟涨',
}
const dipCheckLabels: Record<string, string> = {
  ...variableNames,
  environment: '市场环境', identity: '低吸地位', amount: '推荐日成交额',
  pullback: '有效回撤', trend: '多空线趋势', ge2: '二板及以上家数', first_pullback: '首波回调资格',
  first_impulse_evidence: '首段量价证据', retracement: '回撤比例', volume: '回调缩量', support: '止跌支撑',
}
const attackStatus: Record<string, string> = { pass: '达标', edge: '边缘', fail: '未达标', unavailable: '缺数', unknown: '待核验' }
const dipCheckStatus = { passed: '通过', failed: '未通过', unknown: '待核验', not_applicable: '不适用' }

function variableValue(key: string, value: unknown, unit?: string) {
  if (value === null || value === undefined) return '待核验'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value !== 'number' || !Number.isFinite(value)) return String(value)
  if (key.startsWith('return_') || key.startsWith('distance_') || ['change_pct', 'upper_shadow', 'close_position', 'high_proximity', 'pullback_10d', 'daily_amplitude', 'intraday_drawdown', 'first_wave_pullback', 'first_impulse_return', 'retrace_pct', 'provisional_retrace_pct', 'atr14_pct', 'low_vs_previous', 'close_vs_open'].includes(key)) return fmtPct(value)
  if (unit === '倍' || key === 'amount_ratio_20d') return value.toFixed(2) + '倍'
  if (key === 'beta_pos' || key === 'beta_neg') return value.toFixed(2)
  if (key === 'effective_identity_score') return `${Number(value.toFixed(1))}分`
  if (key.startsWith('amount') || key === 'start_amount') return `${fmtVolume(value)}元`
  if (unit === '元') return `${fmtPrice(value)}元`
  return `${Number(value.toFixed(3))}${unit === '分' || unit === '次' ? unit : ''}`
}

export function EveningAllocationRank({ observation, className = 'mt-1 text-xs text-secondary' }: {
  observation?: EveningObservation | null; className?: string
}) {
  if (!observation?.niche) return null
  return <p className={className}>第{observation.primary_branch?.rank}分支 · {observation.niche.label}第{observation.niche.rank}名 · 槽位{observation.quota?.slot_limit}只</p>
}

export function EveningObservationDetails({ observation, definitions = {} }: { observation?: EveningObservation | null; definitions?: Record<string, EveningVariable> }) {
  if (!observation) return <p className="text-sm text-muted">缺少当日观察明细。</p>
  const gaps = observation.price_gaps
  const abnormal = observation.abnormal_move
  const wave = observation.wave
  const points = [['首段起点', wave?.first_wave_start], ['首段高点', wave?.first_wave_high], ['首段回调低点', wave?.first_pullback_low]] as const
  const closeLabels = { closed_by_start: '第二段量价启动', closed_by_new_high: '第二段收盘创新高', closed_by_stale: '候选极值过期' }
  const waveStatuses = { known: '结构已核验', warming_up: '等待首组摆动点确认', data_gap: '存在日线缺口', rebuilding: '结构连续性待恢复' }
  const variables = Object.entries({ ...observation.variables, ...observation.values }).map(([key]) => {
    const variable = { ...definitions[key], ...observation.variables?.[key] }
    const value = key in observation.values ? observation.values[key] : variable.value
    return { key, variable, value }
  })
  const minuteCoverage = observation.attack?.minute_coverage
  const minuteMetrics = minuteCoverage ? [
    `${minuteCoverage.bars}/240 根`,
    typeof minuteCoverage.vwap_hold_ratio === 'number' && Number.isFinite(minuteCoverage.vwap_hold_ratio)
      ? `均价站稳 ${(minuteCoverage.vwap_hold_ratio * 100).toFixed(1)}%`
      : typeof minuteCoverage.positive_amount_ratio === 'number' && Number.isFinite(minuteCoverage.positive_amount_ratio)
        ? `阳额占比 ${(minuteCoverage.positive_amount_ratio * 100).toFixed(1)}%`
        : null,
    typeof minuteCoverage.volume_ratio_5m === 'number' && Number.isFinite(minuteCoverage.volume_ratio_5m)
      ? `5m量比 ${minuteCoverage.volume_ratio_5m.toFixed(2)}倍`
      : null,
  ].filter(Boolean).join(' · ') : ''
  return <div className="space-y-4 text-sm leading-6">
    <p>{boardLabels[observation.board ?? '']} · {observation.primary_branch?.name} · {observation.pool?.reason}</p>
    <EveningAllocationRank observation={observation} />
    {observation.niche && <p>分歧日超额 {fmtPct(observation.niche.evidence?.divergence)} · 首次涨停或突破 {observation.niche.evidence?.first ?? '—'}</p>}
    {observation.attack && <p>进攻等级 {observation.attack.grade ?? '未确认'} · 量能 {attackStatus[observation.attack.checks.amount_ratio]} · 驻留 {attackStatus[observation.attack.checks.residency]} · 分钟验证 {attackStatus[observation.attack.checks.minute]}（{minuteMetrics}）</p>}
    {observation.gem_washout && <p>创业板首板洗盘 · 纯度分 {observation.gem_washout.purity_score.toFixed(2)} · 较首板量比 {(observation.gem_washout.vol_ratio_d1 * 100).toFixed(0)}% · 距5日均线 {fmtPct(observation.gem_washout.dist_ma5)}</p>}
    {observation.slow_climb && <p>趋势慢爬 · 等级 {observation.slow_climb.grade} · 20日对数斜率 {(observation.slow_climb.slope * 100).toFixed(2)}% · R² {observation.slow_climb.r2.toFixed(3)} · 20日最大回撤 {fmtPct(observation.slow_climb.max_drawdown_20d)}</p>}
    {abnormal?.next_day_headroom?.status === 'known' && <p className={abnormal.next_day_headroom.d1_limit_triggers_severe ? 'text-warning' : 'text-secondary'}>次日异动空间：{abnormal.next_day_headroom.d1_limit_triggers_severe ? '次日涨停将触发严重异动' : '次日涨停未触严重异动'} · 安全涨幅空间 {fmtPct(abnormal.next_day_headroom.severe_headroom_pct)}（约束窗口 {abnormal.next_day_headroom.binding_window ?? '—'}）</p>}
    {observation.next_day_plan && <p>{observation.next_day_plan.trigger} · 参考 {fmtPrice(observation.next_day_plan.reference_prices.reference)} · 止损 {fmtPrice(observation.next_day_plan.stop_price)}（{observation.next_day_plan.stop_basis}，按报告日价位）</p>}
    {wave ? <div className="rounded-md border border-border p-3">
      <h4 className="font-medium">波次与首波回调</h4>
      <p className="text-secondary">{waveStatuses[wave.data_status]}{wave.missing_from && ` · 缺口始于 ${wave.missing_from}`}</p>
      {wave.pullback_phase_at_time && <p className="text-secondary">{phaseLabels[wave.pullback_phase_at_time]}{wave.window_close_reason_codes.length > 0 && ` · ${wave.window_close_reason_codes.map(code => closeLabels[code]).join('、')}`}</p>}
      <ul className="text-secondary">{points.map(([label, point]) => point && <li key={point.pivot_id}><span className="whitespace-nowrap">{label} {fmtPrice(point.price)}</span>{' · '}
        <span className="whitespace-nowrap">极值日 {point.extreme_date}</span>{' · '}
        <span className="whitespace-nowrap">确认日 {point.confirmed_at}</span></li>)}</ul>
      {wave.pullback_volume && <p className="text-secondary">回调缩量按 {wave.pullback_volume.start_exclusive} 之后至 {wave.pullback_volume.end} 的 {wave.pullback_volume.sessions} 个成交日计算。</p>}
      {wave.provisional_extreme && <p className="text-secondary">候选{wave.provisional_extreme.kind === 'H' ? '高点' : '低点'} {fmtPrice(wave.provisional_extreme.price)} · {wave.provisional_extreme.extreme_date} · 静置 {wave.provisional_extreme.idle_sessions} 日</p>}
    </div> : <p className="text-muted">波次资料待核验</p>}
    {!!observation.related_branches?.length && <p>关联分支 · {observation.related_branches.map(b => b.name).join('、')}</p>}
    {observation.dip && <div><h4>多波回踩 · {observation.dip.primary_reason}</h4>{observation.dip.checks?.map(c =>
      <p key={c.check_id}>{dipCheckLabels[c.check_id] ?? c.check_id} · {dipCheckStatus[c.status]}</p>)}</div>}
    <div className="grid gap-4 md:grid-cols-2">
      <div><h4 className="font-medium">未回补价格缺口</h4>{gaps?.status === 'known' ? gaps.intervals.length ? <ul className="text-secondary">{gaps.intervals.map((gap, index) => <li key={`${gap.date}:${index}`}>{gap.date} · {gap.direction === 'up' ? '向上' : gap.direction === 'down' ? '向下' : gap.direction} · {fmtPrice(gap.lower)}—{fmtPrice(gap.upper)}</li>)}</ul> : <p className="text-secondary">截止 {gaps.as_of} 未发现未回补缺口。</p> : <p className="text-muted">{gaps?.reason ?? '缺口位置待核验'}</p>}</div>
      <AbnormalMoveDetails move={abnormal} />
    </div>
    <details className="rounded-md border border-border"><summary className="cursor-pointer px-3 py-2 font-medium">变量值与计算依据</summary><dl className="grid gap-3 border-t border-border p-3 sm:grid-cols-2 xl:grid-cols-3">{variables.map(({ key, variable, value }) => <div key={key} className="min-w-0 rounded bg-elevated/40 p-3 text-xs"><dt className="font-medium text-foreground">{variableNames[key] ?? key}<span className="float-right ml-2 font-mono">{variableValue(key, value, variable.unit)}</span></dt><dd className="mt-2 break-words text-secondary">{variable.formula}</dd><dd className="text-muted">{variable.price_basis} · {variable.as_of ?? '时点未知'}</dd>{variable.missing_reason && <dd className="text-warning">{variable.missing_reason}</dd>}</div>)}</dl></details>
  </div>
}

export function eveningPerformanceLabel(value?: EveningPerformance) {
  switch (value?.status) {
    case 'evaluated': return fmtPct(value.return)
    case 'overdue_pending_review': return '已到期，待回看'
    case 'unavailable': return '不可评价'
    default: return value?.target_date ? '未到期' : '目标日待确认'
  }
}

export function EveningPerformanceDetails({ record }: { record: EveningPersonalRecord }) {
  return <div className="space-y-2 text-xs"><h4 className="font-medium text-sm">推荐后价格表现</h4><p className="text-muted">以推荐日收盘为观察基准，不代表可成交收益。</p><div className="grid gap-3 sm:grid-cols-3">{(['1', '3', '5'] as const).map(window => {
    const value = record.performance[window]
    const separateDates = value?.path?.as_of && value.path.as_of !== value.as_of
    return <div key={window} className="rounded-lg border border-border p-3"><p className="font-medium">D+{window} · {value?.target_date ?? '目标交易日待确认'}</p><p className={`mt-2 font-mono text-lg ${priceColorClass(value?.return)}`}>{eveningPerformanceLabel(value)}</p>{value?.reason && <p className="mt-1 text-muted">{value.reason}</p>}{!!value?.trading_constraints?.length && <p className="mt-1 text-warning">成交限制：{value.trading_constraints.join('、')}</p>}{value?.path && <p className="mt-1 text-muted">{value.path.status === 'evaluated'
      ? `期间最好 ${fmtPct(value.path.max_favorable_return)} · 最差 ${fmtPct(value.path.max_adverse_return)}`
      : '期间路径资料不足'} · 有效 {value.path.valid_count}/{value.path.expected_count} 日
      {value.path.suspended_count > 0 && ` · 停牌 ${value.path.suspended_count} 日`}{separateDates && ` · 期间路径截至 ${value.path.as_of}`}</p>}{value?.as_of && <p className="mt-1 text-muted">{separateDates ? '端点收益截至' : '评价截至'} {value.as_of}</p>}</div>
  })}</div></div>
}
