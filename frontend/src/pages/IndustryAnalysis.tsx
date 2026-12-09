import type { AnalysisFieldConfig } from '@/components/analysis-shared'
import { DimensionRotationPage, type DimensionRotationConfig } from '@/components/DimensionRotationPage'
import { storage } from '@/lib/storage'

const INDUSTRY_CONFIG: DimensionRotationConfig = {
  kind: 'industry',
  title: '行业分析',
  unitLabel: '行业',
  keywords: ['industry', '行业', 'sector', '申万', '中信'],
  candidateFields: ['industry', '行业', 'sector', '申万', '中信', '行业名称', 'industry_name', 'sector_name'],
  loadConfig: () => storage.industryAnalysisConfig.get({}) as AnalysisFieldConfig,
  saveConfig: c => storage.industryAnalysisConfig.set(c),
  supportsHierarchy: true,
  showHeatmap: true,
  accentScheme: 'amber',
  rpsButtonTitle: '行业涨幅轮动矩阵',
  emptyNoDataTitle: '暂无行业数据',
  emptyNoDataHint: '后台尚未采集行业分类数据',
  loadingText: '正在计算行业强度...',
  unmatchedTitle: '未匹配到行业数据',
  unmatchedDefaultHint: '请检查扩展数据是否包含行业/板块相关字段',
  heroLeadingLabel: '最强行业',
  heroBreadthLabel: '涨跌行业',
  railTitle: '行业矩阵',
  searchPlaceholder: '搜索行业',
  leaderStageTitle: '本行业三龙头',
}

export function IndustryAnalysis() {
  return <DimensionRotationPage config={INDUSTRY_CONFIG} />
}
