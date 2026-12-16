import { Link, useInRouterContext } from 'react-router-dom'
import { useAiFeature } from '@/lib/useAiCredits'
import type { AiFeature } from '@/lib/api'
import { cn } from '@/lib/cn'

function ConfigLink({ onClick }: { onClick?: () => void }) {
  const inRouter = useInRouterContext()
  const cls = 'ml-1.5 font-medium text-accent underline underline-offset-2 hover:text-accent/80'
  return inRouter
    ? <Link to="/settings?tab=ai" onClick={onClick} className={cls}>去配置</Link>
    : <a href="/settings?tab=ai" onClick={onClick} className={cls}>去配置</a>
}

export function AiCreditHint({
  feature,
  className,
  onNavigateConfig,
}: {
  feature: AiFeature
  className?: string
  onNavigateConfig?: () => void
}) {
  const quota = useAiFeature(feature)
  if (quota.available) return null
  const showConfigLink = Boolean(quota.data && !quota.available && (quota.needsKeyConfig || quota.data.requires_personal_key))
  return (
    <div className={cn('text-[10px] leading-relaxed text-muted', className)} role="status">
      {quota.data ? (
        <span className="text-warning">
          {quota.reason}
          {showConfigLink && <ConfigLink onClick={onNavigateConfig} />}
        </span>
      ) : quota.reason}
      {quota.isError && <button type="button" onClick={() => void quota.refetch()} className="ml-1 text-accent hover:underline">重试</button>}
    </div>
  )
}
