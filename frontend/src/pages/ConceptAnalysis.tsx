import type { AnalysisFieldConfig } from '@/components/analysis-shared'
import { DimensionRotationPage, type DimensionRotationConfig } from '@/components/DimensionRotationPage'
import { storage } from '@/lib/storage'

const CONCEPT_CONFIG: DimensionRotationConfig = {
  kind: 'concept',
  title: '概念分析',
  unitLabel: '概念',
  keywords: ['concept', '概念', 'theme', '题材', '板块'],
  candidateFields: ['concept', '概念', 'theme', '题材', '板块', 'concept_name', '概念名称'],
  loadConfig: () => storage.conceptAnalysisConfig.get({}) as AnalysisFieldConfig,
  saveConfig: c => storage.conceptAnalysisConfig.set(c),
  accentScheme: 'blue',
  rpsButtonTitle: '概念涨幅轮动矩阵',
  emptyNoDataTitle: '暂无概念数据',
  emptyNoDataHint: '后台尚未采集概念分类数据',
  loadingText: '正在计算概念强度...',
  unmatchedTitle: '未匹配到概念数据',
  unmatchedDefaultHint: '请检查扩展数据是否包含概念/题材相关字段',
  heroLeadingLabel: '最强主线',
  heroBreadthLabel: '涨跌板块',
  railTitle: '概念矩阵',
  searchPlaceholder: '搜索概念',
  leaderStageTitle: '本概念三龙头',
}

export function ConceptAnalysis() {
  return <DimensionRotationPage config={CONCEPT_CONFIG} />
}
