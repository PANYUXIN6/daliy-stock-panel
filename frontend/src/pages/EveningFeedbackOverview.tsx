import { EveningBacktestWorkbench } from '@/components/evening-report/EveningBacktestWorkbench'
import { PageHeader } from '@/components/PageHeader'
import { EveningPersonalNav } from '@/components/evening-report/EveningPersonalNav'

export function EveningFeedbackOverview() {
  return <div className="mx-auto min-w-0 max-w-[1600px] space-y-5 p-4 pb-8 sm:p-6 sm:pb-10 lg:p-8">
    <PageHeader className="px-0 pt-0 pb-4" title="晚报回测" />
    <EveningPersonalNav />
    <EveningBacktestWorkbench />
  </div>
}
