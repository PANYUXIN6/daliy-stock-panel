// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { RecapPipelineStreamEvent } from '@/lib/api'
import { PipelineStageCard } from './PipelineStageCard'
import {
  getArchiveFingerprint,
  getRecapPipelineState,
  getStageFingerprint,
  markRecapPipelineSyncBaseline,
  resetRecapPipelineStore,
  startRecapPipelineRerun,
  startRecapPipelineRun,
  type PipelineStageRuntime,
} from '@/lib/recapPipelineStore'
import type { RecapPipelineArchive } from '@/lib/api'

const streamMocks = vi.hoisted(() => ({
  runStream: vi.fn(),
  rerunStream: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  api: {
    recapPipelineRunStream: streamMocks.runStream,
    recapPipelineRerunStream: streamMocks.rerunStream,
  },
  friendlyStreamError: (s: string) => s,
}))

const sampleStageData: PipelineStageRuntime = {
  status: 'done',
  elapsed_ms: 1450,
  data_slice: {
    news_catalyst: null,
    avg_consecutive_days: 3.2,
    branches: [
      { sector_id: 's1', name: '商业航天', mid_big_loss_rate: 0.62 },
    ],
  },
  upstream_tags: [
    { stage: 'index_style', verdict_tag: '护盘失真防御占优', summary_80c: '上证护盘但创业板连续走弱' },
  ],
  injected_memories_snapshot: [
    {
      id: 'M05',
      stage: 'branch_verdict',
      title: '中位股亏钱效应证伪主线',
      condition: '热门分支中位股大面率显著扩散',
      principle: '立即降级为轮动一波流做法，砍中后排只留最高地位核心',
      enabled: true,
      source_note: '内置初始记忆卡',
      updated_at: '2026-01-01T00:00:00+08:00',
    },
  ],
  output: {
    stage: 'branch_verdict',
    verdict_tag: '主线证伪降级轮动',
    summary_80c: '商业航天中位股大面率超 50%，降级按轮动套利处理',
    key_points: ['商业航天中位承接塌方', '只保留最高地位核心观察'],
    cited_memory_ids: ['M05'],
    branch_verdicts: [
      { sector_id: 's1', sector_name: '商业航天', tag: '主线证伪降级轮动', reason: '中位大面率 62%' },
    ],
  },
  stale_upstream: true,
  error: null,
  error_code: null,
  hasFreshSlice: false,
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.clearAllMocks()
  resetRecapPipelineStore()
})

describe('PipelineStageCard', () => {
  it('renders verdict tag, cited memory capsule, stale marker, and admin-only rerun button', async () => {
    const onRerun = vi.fn()
    const host = document.createElement('div')
    const root = createRoot(host)
    try {
      await act(async () => root.render(
        <PipelineStageCard
          stage="branch_verdict"
          data={sampleStageData}
          isAdmin={true}
          aiAvailable={true}
          canRerun={true}
          isRunningAny={false}
          onRerun={onRerun}
        />,
      ))
      expect(host.textContent).toContain('分支主线与轮动证伪')
      expect(host.textContent).toContain('主线证伪降级轮动')
      expect(host.textContent).toContain('命中 #M05')
      expect(host.textContent).toContain('上游已更新')
      expect(host.textContent).toContain('商业航天')

      const rerunBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
      expect(rerunBtn).toBeTruthy()
      expect(rerunBtn.disabled).toBe(false)
      await act(async () => rerunBtn.click())
      expect(onRerun).toHaveBeenCalledWith('branch_verdict')

      // 切换为普通用户：隐藏仅重跑本步按钮
      await act(async () => root.render(
        <PipelineStageCard
          stage="branch_verdict"
          data={sampleStageData}
          isAdmin={false}
          aiAvailable={true}
          canRerun={true}
          isRunningAny={false}
          onRerun={onRerun}
        />,
      ))
      expect([...host.querySelectorAll('button')].some(b => b.textContent?.includes('仅重跑本步'))).toBe(false)
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('expands white-box audit evidence on click and supports controlled expansion', async () => {
    const onChange = vi.fn()
    const host = document.createElement('div')
    const root = createRoot(host)
    try {
      await act(async () => root.render(
        <PipelineStageCard
          stage="branch_verdict"
          data={sampleStageData}
          isAdmin={true}
          aiAvailable={false}
          aiDisabledReason="未配置 AI Key"
          canRerun={true}
          isRunningAny={false}
          onRerun={vi.fn()}
        />,
      ))
      // 未配置 AI Key 时重跑按钮禁用
      const rerunBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('仅重跑本步'))!
      expect(rerunBtn.disabled).toBe(true)

      // 初始折叠态不显示切片明细
      expect(host.textContent).not.toContain('avg_consecutive_days')
      const toggleBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('展开白盒证据与输入'))!
      await act(async () => toggleBtn.click())

      expect(host.textContent).toContain('avg_consecutive_days')
      expect(host.textContent).toContain('护盘失真防御占优')
      expect(host.textContent).toContain('中位股亏钱效应证伪主线')
      expect(host.textContent).toContain('完整参与')
      expect(host.textContent).toContain('已被 AI 引用')

      // 受控模式：外部传入 auditExpanded=true 直接展开
      await act(async () => root.render(
        <PipelineStageCard
          stage="branch_verdict"
          data={sampleStageData}
          isAdmin={false}
          aiAvailable={true}
          canRerun={true}
          isRunningAny={false}
          auditExpanded={true}
          onAuditExpandedChange={onChange}
        />,
      ))
      const collapseBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('收起白盒证据与输入'))!
      await act(async () => collapseBtn.click())
      expect(onChange).toHaveBeenCalledWith(false)
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('renders full, degraded+cited dual badges, skipped memories, and version tags without leaking fact keys', async () => {
    const richStageData: PipelineStageRuntime = {
      ...sampleStageData,
      injected_memories_snapshot: [
        {
          id: 'M_FULL',
          stage: 'index_style',
          title: '止跌次日确认',
          condition: '单日长下影反抽',
          principle: '次日放量站稳才确认止跌',
          enabled: true,
          source_note: '内置初始记忆卡',
          updated_at: '2026-01-01T00:00:00+08:00',
          verification_status: 'unassessed',
          revision: 1,
          injection_status: 'full',
          missing_data: [],
          runtime_constraint: null,
        },
        {
          id: 'M_DEG',
          stage: 'index_style',
          title: '多维度转折窗口识别',
          condition: '日线与60分钟结构接近低九窗口',
          principle: '综合时间窗口与20日低点位置判断拐点',
          invalidation_condition: '次日放量跌破窗口最低点',
          enabled: true,
          source_note: '候选模板',
          updated_at: '2026-01-02T00:00:00+08:00',
          verification_status: 'pending',
          revision: 2,
          data_requirements: { any_of: ['sh_daily_nine', 'sh_intraday_5d'], optional: ['sh_position_20d'] },
          injection_status: 'degraded',
          missing_data: ['上证60分钟线'],
          runtime_constraint: '上证 60 分钟线缺失，禁止判断小时线低九或双周期共振',
        },
      ],
      skipped_memories: [
        {
          id: 'M_SKIP',
          revision: 3,
          verification_status: 'verified',
          title: '极致缩量与下跌效率衰减',
          missing_data: ['上证20日连续日线', '沪深60日成交额分位'],
          reason: '缺少必备数据：上证20日连续日线、沪深60日成交额分位',
        },
      ],
      output: {
        stage: 'index_style',
        verdict_tag: '时间窗口观察',
        summary_80c: '日线低九出现但小时线缺口，按降级范围观察',
        key_points: ['仅确认日线窗口，未确认双周期共振'],
        cited_memory_ids: ['M_DEG'],
      },
    }

    const host = document.createElement('div')
    const root = createRoot(host)
    try {
      await act(async () => root.render(
        <PipelineStageCard
          stage="index_style"
          data={richStageData}
          isAdmin={false}
          aiAvailable={true}
          canRerun={false}
          isRunningAny={false}
          auditExpanded={true}
        />,
      ))
      expect(host.textContent).toContain('记忆快照 2 张 · 跳过 1 张')
      // 完整参与且未引用
      expect(host.textContent).toContain('止跌次日确认')
      expect(host.textContent).toContain('完整参与')
      // 降级参与 + 已被 AI 引用双标签同时展示
      const degCard = [...host.querySelectorAll('div')].find(
        el => el.textContent?.includes('多维度转折窗口识别') && el.textContent?.includes('结论限制：'),
      )!
      expect(degCard).toBeTruthy()
      expect(degCard.textContent).toContain('v2')
      expect(degCard.textContent).toContain('部分数据缺失')
      expect(degCard.textContent).toContain('已被 AI 引用')
      expect(degCard.textContent).toContain('反证条件：次日放量跌破窗口最低点')
      expect(degCard.textContent).toContain('缺失数据：上证60分钟线')
      expect(degCard.textContent).toContain('结论限制：上证 60 分钟线缺失，禁止判断小时线低九或双周期共振')
      // 因数据不足跳过
      expect(host.textContent).toContain('极致缩量与下跌效率衰减')
      expect(host.textContent).toContain('v3')
      expect(host.textContent).toContain('因数据不足跳过')
      expect(host.textContent).toContain('缺少必备数据：上证20日连续日线、沪深60日成交额分位')
      // 不泄露内部数据依赖键名
      expect(host.textContent).not.toContain('sh_intraday_5d')
      expect(host.textContent).not.toContain('sh_daily_nine')
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('renders D+1/D+3 scorecard badges and Stage 3 three-state news_catalyst & seal_sequence', async () => {
    const stage3Data: PipelineStageRuntime = {
      ...sampleStageData,
      data_slice: {
        top_branches: [
          {
            sector_id: 's1',
            sector_name: '商业航天',
            seal_sequence: [
              { symbol: '000001.SZ', name: '航天一哥', first_seal_time: '09:31:00', open_board_count: 0, is_broken: false },
            ],
            prev_seal_sequence: [
              { symbol: '000002.SZ', name: '旧龙', first_seal_time: '09:40:00', open_board_count: 2, is_broken: true },
            ],
          },
          {
            sector_id: 's2',
            sector_name: '人形机器人',
            seal_sequence: [],
            prev_seal_sequence: null,
          },
          {
            sector_id: 's3',
            sector_name: '固态电池',
            seal_sequence: [],
            prev_seal_sequence: [],
          },
        ],
        news_catalyst: {
          coverage_status: 'partial',
          ext_news_enabled: true,
          branches: {
            s1: {
              status: 'has_items',
              covered_leaders: 3,
              total_leaders: 3,
              items: [{
                symbol: '000001.SZ',
                name: '航天一哥',
                title: '签订重大火箭发射合同',
                category: 'business_catalyst',
                published_date: '2026-10-08',
                source: 'cninfo',
              }],
            },
            s2: {
              status: 'no_recent_material_announcement',
              covered_leaders: 3,
              total_leaders: 3,
              items: [],
            },
            s3: {
              status: 'fetch_unavailable',
              covered_leaders: 1,
              total_leaders: 3,
              items: [],
            },
          },
        },
      },
    }
    const scorecard = {
      d1_due_date: '2026-10-09',
      d3_due_date: '2026-10-13',
      stages: {
        index_style: { verdict: 'bullish', verdict_tag: '看多', d1: 'hit' as const, d3: 'pending' as const },
        branch_verdict: [
          { sector_id: 's1', sector_name: '商业航天', tag: '主线证伪降级轮动', d1: 'hit' as const, d3: 'miss' as const },
        ],
      },
    }

    const host = document.createElement('div')
    const root = createRoot(host)
    try {
      await act(async () => root.render(
        <PipelineStageCard
          stage="branch_verdict"
          data={stage3Data}
          scorecard={scorecard}
          isAdmin={false}
          aiAvailable={true}
          canRerun={false}
          isRunningAny={false}
          auditExpanded={true}
        />,
      ))
      expect(host.querySelector('[data-scorecard-badge="branch_verdict-D+1"]')?.textContent).toContain('已验证命中')
      expect(host.querySelector('[data-scorecard-badge="branch_verdict-D+3"]')?.textContent).toContain('事后证伪')
      // 三态公告催化明确区分
      const catEl = host.querySelector('[data-stage3-catalysts]')!
      expect(catEl.textContent).toContain('签订重大火箭发射合同')
      expect(catEl.textContent).toContain('近5日无重要公告')
      expect(catEl.textContent).toContain('公告抓取不可用（1/3 · 非无公告）')
      expect(catEl.textContent).toContain('含扩展快讯')
      // 当日 vs 前日首封时序
      const sealEl = host.querySelector('[data-stage3-seal-sequence]')!
      expect(sealEl.textContent).toContain('09:31:00')
      expect(sealEl.textContent).toContain('航天一哥')
      expect(sealEl.textContent).toContain('旧龙')
      expect(sealEl.textContent).toContain('炸板')
      expect(sealEl.textContent).toContain('封板时序缺失')
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('attributes frozen scorecard to original verdict instead of mismatched Stage 1 & Stage 2 reruns', async () => {
    const scorecard = {
      d1_due_date: '2026-10-09',
      d3_due_date: '2026-10-13',
      stages: {
        index_style: { verdict: 'bullish', verdict_tag: '偏多', d1: 'hit' as const, d3: 'pending' as const },
        abnormal_ecology: { verdict: 'multi_wave', verdict_tag: '进异动多波', d1: 'hit' as const, d3: 'hit' as const },
      },
    }
    const stage1Rerun: PipelineStageRuntime = {
      ...sampleStageData,
      stale_upstream: false,
      output: {
        stage: 'index_style',
        direction_bias: 'defensive_bearish',
        verdict_tag: '偏空',
        summary_80c: '重跑后指数转弱，采取防御策略',
        key_points: ['收缩仓位'],
        cited_memory_ids: [],
      },
    }
    const stage2Rerun: PipelineStageRuntime = {
      ...sampleStageData,
      stale_upstream: false,
      output: {
        stage: 'abnormal_ecology',
        regime_preference: 'contracting',
        verdict_tag: '生态收缩退潮',
        summary_80c: '重跑后异动生态确认退潮',
        key_points: ['规避高位接力'],
        cited_memory_ids: [],
      },
    }

    const host = document.createElement('div')
    const root = createRoot(host)
    try {
      await act(async () => root.render(
        <PipelineStageCard
          stage="index_style"
          data={stage1Rerun}
          scorecard={scorecard}
          isAdmin={false}
          aiAvailable={true}
          canRerun={false}
          isRunningAny={false}
        />,
      ))
      expect(host.textContent).toContain('偏空')
      expect(host.querySelector('[data-scorecard-badge]')).toBeNull()
      const s1Mismatch = host.querySelector('[data-scorecard-mismatch="index_style"]')
      expect(s1Mismatch?.textContent).toContain('原冻结「偏多」')
      expect(s1Mismatch?.textContent).toContain('D+1 已验证命中')
      expect(s1Mismatch?.textContent).toContain('当前重跑已变更')

      await act(async () => root.render(
        <PipelineStageCard
          stage="abnormal_ecology"
          data={stage2Rerun}
          scorecard={scorecard}
          isAdmin={false}
          aiAvailable={true}
          canRerun={false}
          isRunningAny={false}
        />,
      ))
      expect(host.textContent).toContain('生态收缩退潮')
      expect(host.querySelector('[data-scorecard-badge]')).toBeNull()
      const s2Mismatch = host.querySelector('[data-scorecard-mismatch="abnormal_ecology"]')
      expect(s2Mismatch?.textContent).toContain('原冻结「进异动多波」')
      expect(s2Mismatch?.textContent).toContain('D+1 已验证命中')
      expect(s2Mismatch?.textContent).toContain('当前重跑已变更')
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('hides stale hit badges when Stage 3 branch tag or Stage 4 stock polarity flips on rerun', async () => {
    const scorecard = {
      d1_due_date: '2026-10-09',
      d3_due_date: '2026-10-13',
      stages: {
        branch_verdict: [
          { sector_id: 's1', sector_name: '商业航天', tag: '真主线扩张', d1: 'hit' as const, d3: 'hit' as const },
          { sector_id: 's2', sector_name: '算力租赁', tag: '一波流套利', d1: 'miss' as const, d3: 'neutral' as const },
        ],
        core_expectation: [
          { symbol: '000001.SZ', polarity: 'positive_karwei' as const, d1: 'hit' as const },
          { symbol: '000002.SZ', polarity: 'negative_warning' as const, d1: 'miss' as const },
        ],
      },
    }
    const stage3Rerun: PipelineStageRuntime = {
      ...sampleStageData,
      stale_upstream: false,
      output: {
        stage: 'branch_verdict',
        verdict_tag: '轮动套利为主',
        summary_80c: '商业航天重跑后改判一波流套利',
        key_points: ['控制追高节奏'],
        cited_memory_ids: [],
        branch_verdicts: [
          { sector_id: 's1', sector_name: '商业航天', tag: '一波流套利', reason: '承接不足改判一波流' },
          { sector_id: 's2', sector_name: '算力租赁', tag: '一波流套利', reason: '维持原判断' },
        ],
      },
    }
    const stage4Rerun: PipelineStageRuntime = {
      ...sampleStageData,
      stale_upstream: false,
      output: {
        stage: 'core_expectation',
        verdict_tag: '核心分歧转预警',
        summary_80c: '000001.SZ 重跑后由正向卡位转为负向预警',
        key_points: ['高位兑现压力上升'],
        cited_memory_ids: [],
        stock_warnings: [
          { symbol: '000001.SZ', name: '航天一哥', polarity: 'negative_warning', tag: '高位分歧预警', reason: '尾盘炸板转弱' },
          { symbol: '000002.SZ', name: '旧龙二号', polarity: 'negative_warning', tag: '弱转弱预警', reason: '维持负向预警' },
        ],
      },
    }

    const host = document.createElement('div')
    const root = createRoot(host)
    try {
      await act(async () => root.render(
        <PipelineStageCard
          stage="branch_verdict"
          data={stage3Rerun}
          scorecard={scorecard}
          isAdmin={false}
          aiAvailable={true}
          canRerun={false}
          isRunningAny={false}
        />,
      ))
      expect(host.querySelector('[data-scorecard-badge]')).toBeNull()
      expect(host.querySelector('[data-scorecard-mismatch="branch_verdict"]')?.textContent).toContain('1/2 项仍一致')
      const s1Card = host.querySelector('[data-branch-verdict="s1"]')!
      expect(s1Card.querySelector('[data-branch-scorecard-badge]')).toBeNull()
      expect(s1Card.textContent).not.toContain('已验证命中')
      expect(s1Card.querySelector('[data-branch-scorecard-mismatch="s1"]')?.textContent).toContain('原冻结「真主线扩张」已变更')
      const s2Card = host.querySelector('[data-branch-verdict="s2"]')!
      expect(s2Card.querySelector('[data-branch-scorecard-badge="s2-D+1"]')?.textContent).toContain('事后证伪')

      await act(async () => root.render(
        <PipelineStageCard
          stage="core_expectation"
          data={stage4Rerun}
          scorecard={scorecard}
          isAdmin={false}
          aiAvailable={true}
          canRerun={false}
          isRunningAny={false}
        />,
      ))
      expect(host.querySelector('[data-scorecard-badge]')).toBeNull()
      expect(host.querySelector('[data-scorecard-mismatch="core_expectation"]')?.textContent).toContain('1/2 项仍一致')
      const st1Card = host.querySelector('[data-core-warning="000001.SZ"]')!
      expect(st1Card.querySelector('[data-core-scorecard-badge]')).toBeNull()
      expect(st1Card.textContent).not.toContain('已验证命中')
      expect(st1Card.querySelector('[data-core-scorecard-mismatch="000001.SZ"]')?.textContent).toContain('原冻结「正向卡位」已变更')
      const st2Card = host.querySelector('[data-core-warning="000002.SZ"]')!
      expect(st2Card.querySelector('[data-core-scorecard-badge="000002.SZ-D+1"]')?.textContent).toContain('事后证伪')
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('renders normal D+1/D+3 badges when all 4 stages match frozen scorecard and handles legacy null enums gracefully', async () => {
    const scorecard = {
      d1_due_date: '2026-10-09',
      d3_due_date: '2026-10-13',
      stages: {
        index_style: { verdict: 'bullish', verdict_tag: '偏多', d1: 'hit' as const, d3: 'pending' as const },
        abnormal_ecology: { verdict: 'multi_wave', verdict_tag: '进异动多波', d1: 'hit' as const, d3: 'miss' as const },
        branch_verdict: [
          { sector_id: 's1', sector_name: '商业航天', tag: '真主线扩张', d1: 'hit' as const, d3: 'hit' as const },
        ],
        core_expectation: [
          { symbol: '000001.SZ', polarity: 'positive_karwei' as const, d1: 'hit' as const },
        ],
      },
    }
    const cases: Array<{ stage: 'index_style' | 'abnormal_ecology' | 'branch_verdict' | 'core_expectation'; output: PipelineStageRuntime['output']; expectD3?: string }> = [
      {
        stage: 'index_style',
        output: { stage: 'index_style', direction_bias: 'bullish', verdict_tag: '偏多', summary_80c: 'ok', key_points: [], cited_memory_ids: [] },
        expectD3: '待到期',
      },
      {
        stage: 'abnormal_ecology',
        output: { stage: 'abnormal_ecology', regime_preference: 'multi_wave', verdict_tag: '进异动多波', summary_80c: 'ok', key_points: [], cited_memory_ids: [] },
        expectD3: '事后证伪',
      },
      {
        stage: 'branch_verdict',
        output: {
          stage: 'branch_verdict',
          verdict_tag: '真主线扩张',
          summary_80c: 'ok',
          key_points: [],
          cited_memory_ids: [],
          branch_verdicts: [{ sector_id: 's1', sector_name: '商业航天', tag: '真主线扩张', reason: '一致' }],
        },
        expectD3: '已验证命中',
      },
      {
        stage: 'core_expectation',
        output: {
          stage: 'core_expectation',
          verdict_tag: '核心卡位',
          summary_80c: 'ok',
          key_points: [],
          cited_memory_ids: [],
          stock_warnings: [{ symbol: '000001.SZ', name: '航天一哥', polarity: 'positive_karwei', tag: '核心卡位', reason: '一致' }],
        },
      },
    ]

    const host = document.createElement('div')
    const root = createRoot(host)
    try {
      for (const tc of cases) {
        await act(async () => root.render(
          <PipelineStageCard
            stage={tc.stage}
            data={{ ...sampleStageData, stale_upstream: false, output: tc.output }}
            scorecard={scorecard}
            isAdmin={false}
            aiAvailable={true}
            canRerun={false}
            isRunningAny={false}
          />,
        ))
        expect(host.querySelector('[data-scorecard-mismatch]')).toBeNull()
        expect(host.querySelector(`[data-scorecard-badge="${tc.stage}-D+1"]`)?.textContent).toContain('已验证命中')
        if (tc.expectD3) {
          expect(host.querySelector(`[data-scorecard-badge="${tc.stage}-D+3"]`)?.textContent).toContain(tc.expectD3)
        }
      }

      // 旧归档缺失 direction_bias / regime_preference 时优雅降级不崩溃
      await act(async () => root.render(
        <PipelineStageCard
          stage="index_style"
          data={{
            ...sampleStageData,
            stale_upstream: false,
            output: { stage: 'index_style', direction_bias: null, verdict_tag: '偏多', summary_80c: 'legacy', key_points: [], cited_memory_ids: [] },
          }}
          scorecard={scorecard}
          isAdmin={false}
          aiAvailable={true}
          canRerun={false}
          isRunningAny={false}
        />,
      ))
      expect(host.querySelector('[data-scorecard-badge="index_style-D+1"]')?.textContent).toContain('已验证命中')
      expect(host.querySelector('[data-scorecard-mismatch]')).toBeNull()
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('suppresses stage-level hit badge when Stage 4 rerun adds a new stock while keeping item-level matching exact', async () => {
    const scorecard = {
      d1_due_date: '2026-10-09',
      d3_due_date: '2026-10-13',
      stages: {
        core_expectation: [
          { symbol: '000001.SZ', polarity: 'negative_warning' as const, d1: 'hit' as const },
        ],
      },
    }
    const stage4WithAddedStock: PipelineStageRuntime = {
      ...sampleStageData,
      stale_upstream: false,
      output: {
        stage: 'core_expectation',
        verdict_tag: '双标的负向预警',
        summary_80c: '重跑保留甲并新增乙的负向预警',
        key_points: ['甲延续弱势', '新增乙高位兑现风险'],
        cited_memory_ids: [],
        stock_warnings: [
          { symbol: '000001.SZ', name: '甲', polarity: 'negative_warning', tag: '高位分歧预警', reason: '原冻结标的' },
          { symbol: '000002.SZ', name: '乙', polarity: 'negative_warning', tag: '补跌风险预警', reason: '重跑新增标的' },
        ],
      },
    }

    const host = document.createElement('div')
    const root = createRoot(host)
    try {
      await act(async () => root.render(
        <PipelineStageCard
          stage="core_expectation"
          data={stage4WithAddedStock}
          scorecard={scorecard}
          isAdmin={false}
          aiAvailable={true}
          canRerun={false}
          isRunningAny={false}
        />,
      ))
      expect(host.querySelector('[data-scorecard-badge]')).toBeNull()
      const mismatch = host.querySelector('[data-scorecard-mismatch="core_expectation"]')
      expect(mismatch?.textContent).toContain('原冻结名单（1 只）')
      expect(mismatch?.textContent).toContain('D+1 已验证命中')
      expect(mismatch?.textContent).toContain('重跑名单已变更')

      const stockA = host.querySelector('[data-core-warning="000001.SZ"]')!
      expect(stockA.querySelector('[data-core-scorecard-badge="000001.SZ-D+1"]')?.textContent).toContain('已验证命中')
      expect(stockA.querySelector('[data-core-scorecard-mismatch]')).toBeNull()

      const stockB = host.querySelector('[data-core-warning="000002.SZ"]')!
      expect(stockB.querySelector('[data-core-scorecard-badge]')).toBeNull()
      expect(stockB.querySelector('[data-core-scorecard-mismatch]')).toBeNull()
      expect(stockB.textContent).not.toContain('已验证命中')
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('suppresses stage-level hit badge when Stage 3 rerun adds a new branch while keeping exact-match sets intact', async () => {
    const scorecard = {
      d1_due_date: '2026-10-09',
      d3_due_date: '2026-10-13',
      stages: {
        branch_verdict: [
          { sector_id: 'b_a', sector_name: 'Branch A', tag: '真主线扩张', d1: 'hit' as const, d3: 'hit' as const },
        ],
      },
    }
    const stage3WithAddedBranch: PipelineStageRuntime = {
      ...sampleStageData,
      stale_upstream: false,
      output: {
        stage: 'branch_verdict',
        verdict_tag: '主线与套利并存',
        summary_80c: '重跑保留 Branch A 并新增 Branch B',
        key_points: ['Branch A 延续扩张', '新增 Branch B 套利观察'],
        cited_memory_ids: [],
        branch_verdicts: [
          { sector_id: 'b_a', sector_name: 'Branch A', tag: '真主线扩张', reason: '原冻结分支' },
          { sector_id: 'b_b', sector_name: 'Branch B', tag: '一波流套利', reason: '重跑新增分支' },
        ],
      },
    }
    const stage3ExactMatch: PipelineStageRuntime = {
      ...sampleStageData,
      stale_upstream: false,
      output: {
        stage: 'branch_verdict',
        verdict_tag: '真主线扩张',
        summary_80c: '与冻结分支名单完全一致',
        key_points: ['Branch A 维持原判'],
        cited_memory_ids: [],
        branch_verdicts: [
          { sector_id: 'b_a', sector_name: 'Branch A', tag: '真主线扩张', reason: '原冻结分支' },
        ],
      },
    }

    const host = document.createElement('div')
    const root = createRoot(host)
    try {
      await act(async () => root.render(
        <PipelineStageCard
          stage="branch_verdict"
          data={stage3WithAddedBranch}
          scorecard={scorecard}
          isAdmin={false}
          aiAvailable={true}
          canRerun={false}
          isRunningAny={false}
        />,
      ))
      expect(host.querySelector('[data-scorecard-badge]')).toBeNull()
      const mismatch = host.querySelector('[data-scorecard-mismatch="branch_verdict"]')
      expect(mismatch?.textContent).toContain('原冻结分支（1 个）')
      expect(mismatch?.textContent).toContain('D+1 已验证命中')
      expect(mismatch?.textContent).toContain('重跑名单已变更')

      const branchA = host.querySelector('[data-branch-verdict="b_a"]')!
      expect(branchA.querySelector('[data-branch-scorecard-badge="b_a-D+1"]')?.textContent).toContain('已验证命中')
      expect(branchA.querySelector('[data-branch-scorecard-badge="b_a-D+3"]')?.textContent).toContain('已验证命中')
      expect(branchA.querySelector('[data-branch-scorecard-mismatch]')).toBeNull()

      const branchB = host.querySelector('[data-branch-verdict="b_b"]')!
      expect(branchB.querySelector('[data-branch-scorecard-badge]')).toBeNull()
      expect(branchB.querySelector('[data-branch-scorecard-mismatch]')).toBeNull()
      expect(branchB.textContent).not.toContain('已验证命中')

      // 名单与方向完全一致时正常展示整步核销徽章
      await act(async () => root.render(
        <PipelineStageCard
          stage="branch_verdict"
          data={stage3ExactMatch}
          scorecard={scorecard}
          isAdmin={false}
          aiAvailable={true}
          canRerun={false}
          isRunningAny={false}
        />,
      ))
      expect(host.querySelector('[data-scorecard-mismatch]')).toBeNull()
      expect(host.querySelector('[data-scorecard-badge="branch_verdict-D+1"]')?.textContent).toContain('已验证命中')
      expect(host.querySelector('[data-scorecard-badge="branch_verdict-D+3"]')?.textContent).toContain('已验证命中')
    } finally {
      await act(async () => root.unmount())
    }
  })
})

describe('recapPipelineStore', () => {
  it('ignores ping heartbeat frames and isolates stream state by asOf', async () => {
    async function* fakeStream(): AsyncGenerator<RecapPipelineStreamEvent> {
      yield { type: 'ping' }
      yield { type: 'stage_start', stage: 'index_style', index: 1 }
      yield { type: 'ping' }
      yield {
        type: 'stage_slice',
        stage: 'index_style',
        data_slice: { index_distortion: true },
        upstream_tags: [],
        injected_memories_snapshot: [
          {
            id: 'M_DEG',
            stage: 'index_style',
            title: '多维度转折窗口识别',
            condition: '窗口接近低九',
            principle: '分记时间与位置',
            revision: 2,
            verification_status: 'pending',
            injection_status: 'degraded',
            missing_data: ['上证60分钟线'],
            runtime_constraint: '禁止判断双周期共振',
          },
        ],
        skipped_memories: [
          {
            id: 'M_SKIP',
            revision: 1,
            verification_status: 'pending',
            title: '极致缩量与下跌效率衰减',
            missing_data: ['上证20日连续日线'],
            reason: '缺少必备数据：上证20日连续日线',
          },
        ],
      }
      yield {
        type: 'stage_done',
        stage: 'index_style',
        elapsed_ms: 820,
        output: {
          stage: 'index_style',
          verdict_tag: '护盘失真',
          summary_80c: '权重护盘而中小盘走弱',
          key_points: ['控制进攻仓位'],
          cited_memory_ids: [],
        },
      }
      yield { type: 'done', as_of: '2026-10-09', status: 'completed' }
    }
    streamMocks.runStream.mockImplementation(() => fakeStream())
    const onDone = vi.fn()

    await startRecapPipelineRun('2026-10-09', '', onDone)

    const state = getRecapPipelineState()
    expect(state.runsByDate['2026-10-09']?.phase).toBe('done')
    expect(state.runsByDate['2026-10-09']?.stages.index_style.output?.verdict_tag).toBe('护盘失真')
    expect(state.runsByDate['2026-10-09']?.stages.index_style.injected_memories_snapshot[0]?.injection_status).toBe('degraded')
    expect(state.runsByDate['2026-10-09']?.stages.index_style.skipped_memories).toHaveLength(1)
    expect(state.runsByDate['2026-10-09']?.stages.index_style.skipped_memories?.[0]?.id).toBe('M_SKIP')
    expect(state.runsByDate['2026-10-08']).toBeUndefined()
    expect(onDone).toHaveBeenCalledWith('2026-10-09', 'completed')
  })

  it('clears only the target stage output on rerun start/slice/error while preserving other stages', async () => {
    const m01 = {
      id: 'M01',
      stage: 'index_style' as const,
      title: '护盘失真与止跌 K 次日确认',
      condition: '上证护盘失真',
      principle: '严控仓位',
      enabled: true,
      source_note: '内置初始记忆卡',
      updated_at: '2026-01-01T00:00:00+08:00',
    }
    const m02 = {
      id: 'M02',
      stage: 'index_style' as const,
      title: '红利平推的存量失血镜像',
      condition: '缩量防御权重走强',
      principle: '定性为存量避险',
      enabled: true,
      source_note: '新增规则',
      updated_at: '2026-01-02T00:00:00+08:00',
    }
    const seedArchive: RecapPipelineArchive = {
      as_of: '2026-10-08',
      status: 'completed',
      updated_at: '2026-10-08T16:30:00+08:00',
      evening_report_available: true,
      degraded_without_evening_report: false,
      stages: {
        index_style: {
          status: 'done',
          elapsed_ms: 700,
          data_slice: { version: 'old' },
          upstream_tags: [],
          injected_memories_snapshot: [m01],
          output: {
            stage: 'index_style',
            verdict_tag: '旧结论护盘失真',
            summary_80c: '旧结论命中 M01',
            key_points: ['旧要点'],
            cited_memory_ids: ['M01'],
          },
          stale_upstream: false,
          error: null,
        },
        abnormal_ecology: {
          status: 'done',
          elapsed_ms: 600,
          data_slice: { regime: 'neutral' },
          upstream_tags: [],
          injected_memories_snapshot: [],
          output: {
            stage: 'abnormal_ecology',
            verdict_tag: '异动生态保留',
            summary_80c: '非目标环节保持完好',
            key_points: ['保留要点'],
            cited_memory_ids: [],
          },
          stale_upstream: false,
          error: null,
        },
      },
    }

    let markSliceYielded!: () => void
    const sliceYielded = new Promise<void>(resolve => { markSliceYielded = resolve })
    let releaseAfterSlice!: () => void
    const afterSliceGate = new Promise<void>(resolve => { releaseAfterSlice = resolve })
    async function* fakeRerunStream(): AsyncGenerator<RecapPipelineStreamEvent> {
      yield { type: 'stage_start', stage: 'index_style', index: 1 }
      yield {
        type: 'stage_slice',
        stage: 'index_style',
        data_slice: { version: 'new-slice' },
        upstream_tags: [],
        injected_memories_snapshot: [m02],
      }
      markSliceYielded()
      await afterSliceGate
      yield {
        type: 'error',
        stage: 'index_style',
        code: 'STAGE_SCHEMA_INVALID',
        message: '模型输出未通过 Schema 校验',
      }
      yield { type: 'done', as_of: '2026-10-08', status: 'partial' }
    }
    streamMocks.rerunStream.mockImplementation(() => fakeRerunStream())
    const onDone = vi.fn()

    const rerunPromise = startRecapPipelineRerun('2026-10-08', 'index_style', {
      seedArchive,
      onDone,
    })

    // 发起单步重跑并收到新切片后，目标环节旧 output 已清空，非目标环节完好保留
    await sliceYielded
    const midState = getRecapPipelineState().runsByDate['2026-10-08']!
    expect(midState.stages.index_style.status).toBe('running')
    expect(midState.stages.index_style.output).toBeNull()
    expect(midState.stages.index_style.injected_memories_snapshot.map(c => c.id)).toEqual(['M02'])
    expect(midState.stages.abnormal_ecology.status).toBe('done')
    expect(midState.stages.abnormal_ecology.output?.verdict_tag).toBe('异动生态保留')

    releaseAfterSlice()
    await rerunPromise

    const finalState = getRecapPipelineState().runsByDate['2026-10-08']!
    expect(finalState.phase).toBe('error')
    expect(finalState.finalStatus).toBe('partial')
    expect(finalState.stages.index_style.status).toBe('error')
    expect(finalState.stages.index_style.output).toBeNull()
    expect(finalState.stages.index_style.injected_memories_snapshot.map(c => c.id)).toEqual(['M02'])
    expect(finalState.stages.abnormal_ecology.status).toBe('done')
    expect(finalState.stages.abnormal_ecology.output?.verdict_tag).toBe('异动生态保留')
    expect(onDone).toHaveBeenCalledWith('2026-10-08', 'partial')

    // 渲染卡片验证不会混显新快照 M02 与旧结论命中 M01
    const host = document.createElement('div')
    const root = createRoot(host)
    try {
      await act(async () => root.render(
        <PipelineStageCard
          stage="index_style"
          data={finalState.stages.index_style}
          isAdmin={true}
          aiAvailable={true}
          canRerun={true}
          isRunningAny={false}
          auditExpanded={true}
        />,
      ))
      expect(host.textContent).toContain('红利平推的存量失血镜像')
      expect(host.textContent).toContain('模型输出未通过 Schema 校验')
      expect(host.textContent).not.toContain('命中 #M01')
      expect(host.textContent).not.toContain('旧结论护盘失真')
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('passes undefined asOf when default date is unresolved and captures resolved as_of on done', async () => {
    async function* fakeDefaultStream(): AsyncGenerator<RecapPipelineStreamEvent> {
      yield { type: 'stage_start', stage: 'index_style', index: 1 }
      yield { type: 'done', as_of: '2026-11-27', status: 'completed' }
    }
    streamMocks.runStream.mockImplementation(() => fakeDefaultStream())
    const onDone = vi.fn()

    await startRecapPipelineRun(undefined, '', onDone)

    expect(streamMocks.runStream).toHaveBeenCalledWith(undefined, '', expect.any(AbortSignal))
    expect(onDone).toHaveBeenCalledWith('2026-11-27', 'completed')
  })

  it('keeps finalStatus null and restores seed stage when rerun fails before stage_slice without persisted status', async () => {
    const seedArchive: RecapPipelineArchive = {
      as_of: '2026-10-08',
      status: 'completed',
      updated_at: '2026-10-08T16:30:00+08:00',
      evening_report_available: true,
      degraded_without_evening_report: false,
      stages: {
        index_style: {
          status: 'done',
          elapsed_ms: 700,
          data_slice: { version: 'old' },
          upstream_tags: [],
          injected_memories_snapshot: [],
          output: {
            stage: 'index_style',
            verdict_tag: '旧归档结论完好',
            summary_80c: '旧归档结论应保持完整展示',
            key_points: ['旧要点'],
            cited_memory_ids: [],
          },
          stale_upstream: false,
          error: null,
        },
      },
    }
    async function* fakeUnpersistedFailStream(): AsyncGenerator<RecapPipelineStreamEvent> {
      yield { type: 'error', message: '服务内部错误，请稍后重试' }
      yield { type: 'done' }
    }
    streamMocks.rerunStream.mockImplementation(() => fakeUnpersistedFailStream())
    const onDone = vi.fn()

    await startRecapPipelineRerun('2026-10-08', 'index_style', {
      seedArchive,
      onDone,
    })

    const finalState = getRecapPipelineState().runsByDate['2026-10-08']!
    expect(finalState.phase).toBe('error')
    expect(finalState.finalStatus).toBeNull()
    expect(finalState.error).toBe('服务内部错误，请稍后重试')
    expect(finalState.currentStage).toBeNull()
    expect(finalState.baselineArchiveFingerprint).toBe(getArchiveFingerprint(seedArchive))
    expect(finalState.stages.index_style.status).toBe('done')
    expect(finalState.stages.index_style.hasFreshSlice).toBe(false)
    expect(finalState.stages.index_style.output?.verdict_tag).toBe('旧归档结论完好')
    expect(onDone).toHaveBeenCalledWith('2026-10-08', null)
  })

  it('marks running stage error with null output if unpersisted failure happens after a fresh stage_slice', async () => {
    const seedArchive: RecapPipelineArchive = {
      as_of: '2026-10-08',
      status: 'completed',
      updated_at: '2026-10-08T16:30:00+08:00',
      evening_report_available: true,
      degraded_without_evening_report: false,
      stages: {
        index_style: {
          status: 'done',
          elapsed_ms: 700,
          data_slice: { version: 'old' },
          upstream_tags: [],
          injected_memories_snapshot: [],
          output: {
            stage: 'index_style',
            verdict_tag: '旧结论不得混显',
            summary_80c: '旧结论',
            key_points: ['旧要点'],
            cited_memory_ids: [],
          },
          stale_upstream: false,
          error: null,
        },
      },
    }
    async function* fakeAfterSliceFailStream(): AsyncGenerator<RecapPipelineStreamEvent> {
      yield { type: 'stage_start', stage: 'index_style', index: 1 }
      yield {
        type: 'stage_slice',
        stage: 'index_style',
        data_slice: { version: 'new-slice' },
        upstream_tags: [],
        injected_memories_snapshot: [],
      }
      yield { type: 'error', message: '服务内部错误，请稍后重试' }
      yield { type: 'done' }
    }
    streamMocks.rerunStream.mockImplementation(() => fakeAfterSliceFailStream())
    const onDone = vi.fn()

    await startRecapPipelineRerun('2026-10-08', 'index_style', {
      seedArchive,
      onDone,
    })

    const finalState = getRecapPipelineState().runsByDate['2026-10-08']!
    expect(finalState.phase).toBe('error')
    expect(finalState.finalStatus).toBeNull()
    expect(finalState.baselineArchiveFingerprint).toBe(getArchiveFingerprint(seedArchive))
    expect(finalState.stages.index_style.status).toBe('error')
    expect(finalState.stages.index_style.hasFreshSlice).toBe(true)
    expect(finalState.stages.index_style.output).toBeNull()
    expect(finalState.stages.index_style.data_slice).toEqual({ version: 'new-slice' })
    expect(onDone).toHaveBeenCalledWith('2026-10-08', null)
  })

  it('records baselineArchiveFingerprint and hasFreshSlice=false when 409 conflict rejects before streaming', async () => {
    const seedArchive: RecapPipelineArchive = {
      as_of: '2026-10-08',
      status: 'completed',
      updated_at: '2026-10-08T16:30:00+08:00',
      evening_report_available: true,
      degraded_without_evening_report: false,
      stages: {
        index_style: {
          status: 'done',
          elapsed_ms: 700,
          data_slice: { version: 'old' },
          upstream_tags: [],
          injected_memories_snapshot: [],
          output: {
            stage: 'index_style',
            verdict_tag: '旧归档结论完好',
            summary_80c: '旧结论',
            key_points: ['旧要点'],
            cited_memory_ids: [],
          },
          stale_upstream: false,
          error: null,
        },
      },
    }
    streamMocks.rerunStream.mockImplementation(async function* () {
      throw new Error('409: 该日期正在运行四步研判，请稍后重试')
    })

    await startRecapPipelineRerun('2026-10-08', 'index_style', { seedArchive })

    const finalState = getRecapPipelineState().runsByDate['2026-10-08']!
    expect(finalState.phase).toBe('error')
    expect(finalState.finalStatus).toBeNull()
    expect(finalState.error).toContain('409')
    expect(finalState.baselineArchiveFingerprint).toBe(getArchiveFingerprint(seedArchive))
    expect(finalState.baselineKnown).toBe(true)
    expect(finalState.baselineStageFingerprints.index_style).toBe(getStageFingerprint(seedArchive.stages.index_style))
    expect(finalState.stages.index_style.status).toBe('done')
    expect(finalState.stages.index_style.hasFreshSlice).toBe(false)
  })

  it('distinguishes unknown baseline from confirmed not_run baseline and records per-stage fingerprints', async () => {
    async function* fakeInterruptedStream(): AsyncGenerator<RecapPipelineStreamEvent> {
      yield { type: 'stage_start', stage: 'index_style', index: 1 }
      yield {
        type: 'stage_slice',
        stage: 'index_style',
        data_slice: { fresh: true },
        upstream_tags: [],
        injected_memories_snapshot: [],
      }
    }
    streamMocks.runStream.mockImplementation(() => fakeInterruptedStream())

    // 未传入已确认基准 -> baselineKnown 为 false
    await startRecapPipelineRun('2026-10-08', '')
    const unknownState = getRecapPipelineState().runsByDate['2026-10-08']!
    expect(unknownState.baselineKnown).toBe(false)
    expect(unknownState.baselineArchiveFingerprint).toBeNull()
    expect(unknownState.baselineStageFingerprints).toEqual({
      index_style: null,
      abnormal_ecology: null,
      branch_verdict: null,
      core_expectation: null,
    })
    expect(unknownState.stages.index_style.hasFreshSlice).toBe(true)
    expect(unknownState.stages.index_style.output).toBeNull()

    // 明确传入已确认的 not_run 基准 -> baselineKnown 为 true 并保留查询基准元数据
    const notRunPayload = { status: 'not_run', date: '2026-10-09' }
    await startRecapPipelineRun('2026-10-09', '', undefined, {
      baselineKnown: true,
      baselineArchive: null,
      baselineArchiveData: notRunPayload,
      baselineArchiveUpdatedAt: 123456,
    })
    const knownEmptyState = getRecapPipelineState().runsByDate['2026-10-09']!
    expect(knownEmptyState.baselineKnown).toBe(true)
    expect(knownEmptyState.baselineArchiveFingerprint).toBeNull()
    expect(knownEmptyState.baselineArchiveData).toBe(notRunPayload)
    expect(knownEmptyState.baselineArchiveUpdatedAt).toBe(123456)
  })

  it('ignores stale_upstream-only changes in getStageFingerprint while detecting real stage execution changes', () => {
    const baseStage = {
      status: 'done' as const,
      elapsed_ms: 820,
      data_slice: { regime: 'bypass_preferred' },
      upstream_tags: [{ stage: 'index_style' as const, verdict_tag: '良性震荡轮动', summary_80c: '旧上游' }],
      injected_memories_snapshot: [],
      output: {
        stage: 'abnormal_ecology' as const,
        verdict_tag: '绕异动抱团占优',
        summary_80c: '原结论',
        key_points: ['原要点'],
        cited_memory_ids: [],
      },
      stale_upstream: false,
      error: null,
    }
    expect(getStageFingerprint({ ...baseStage, stale_upstream: true })).toBe(getStageFingerprint(baseStage))
    expect(
      getStageFingerprint({
        ...baseStage,
        output: { ...baseStage.output, verdict_tag: '新执行结论' },
      }),
    ).not.toBe(getStageFingerprint(baseStage))
  })

  it('keeps streamClosed=false between done event and stream EOF, then flips to true and records sync baseline', async () => {
    let releaseEof!: () => void
    const eofGate = new Promise<void>(resolve => { releaseEof = resolve })
    async function* fakePendingEofStream(): AsyncGenerator<RecapPipelineStreamEvent> {
      yield { type: 'stage_start', stage: 'index_style', index: 1 }
      yield { type: 'error', stage: 'index_style', code: 'STAGE_SCHEMA_INVALID', message: '校验失败' }
      yield { type: 'done', as_of: '2026-10-08', status: 'partial' }
      await eofGate
    }
    streamMocks.runStream.mockImplementation(() => fakePendingEofStream())

    const onDone = vi.fn(() => {
      markRecapPipelineSyncBaseline('2026-10-08', 3)
    })
    const runPromise = startRecapPipelineRun('2026-10-08', '', onDone, { baselineKnown: true })
    await new Promise(r => setTimeout(r, 0))

    const midState = getRecapPipelineState().runsByDate['2026-10-08']!
    expect(midState.phase).toBe('error')
    expect(midState.finalStatus).toBe('partial')
    expect(midState.streamClosed).toBe(false)
    expect(midState.terminalArchiveUpdateCount).toBeNull()
    expect(onDone).not.toHaveBeenCalled()

    releaseEof()
    await runPromise

    const doneState = getRecapPipelineState().runsByDate['2026-10-08']!
    expect(doneState.streamClosed).toBe(true)
    expect(doneState.terminalArchiveUpdateCount).toBe(3)
    expect(onDone).toHaveBeenCalledWith('2026-10-08', 'partial')
  })
})
