import { useEffect } from 'react'
import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { api, type AiFeature } from './api'
import { useCurrentUser } from './auth'
import { subscribeAiCredits } from './aiGeneration'
import { QK } from './queryKeys'

// 同一账号的所有入口共享查询与一条事件订阅，避免多张卡片重复刷新。
const subscriptions = new WeakMap<QueryClient, Map<string, { count: number; stop: () => void }>>()

function subscribe(client: QueryClient, userId: string) {
  let users = subscriptions.get(client)
  if (!users) { users = new Map(); subscriptions.set(client, users) }
  let entry = users.get(userId)
  if (!entry) {
    const key = QK.aiCredits(userId)
    entry = { count: 0, stop: subscribeAiCredits(event => {
      if (event.type === 'snapshot') client.setQueryData(key, event.credits)
      else void client.invalidateQueries({ queryKey: key })
    }) }
    users.set(userId, entry)
  }
  entry.count++
  return () => {
    if (--entry.count === 0) { entry.stop(); users.delete(userId) }
  }
}

export function useAiCredits(enabled = true) {
  const user = useCurrentUser()
  const client = useQueryClient()
  const userId = user?.id ?? ''
  useEffect(() => userId ? subscribe(client, userId) : undefined, [client, userId])
  return useQuery({
    queryKey: QK.aiCredits(userId),
    queryFn: ({ signal }) => api.aiCredits(signal),
    enabled: Boolean(userId) && enabled,
    staleTime: 15_000,
    refetchOnWindowFocus: true,
    retry: false,
  })
}

export function useAiFeature(feature: AiFeature, enabled = true) {
  const query = useAiCredits(enabled)
  const credits = query.data
  const access = credits?.features[feature]
  const usingPersonalKey = Boolean(credits?.using_personal_key)
  const needsKeyConfig = Boolean(credits && credits.key_configured === false)
  const available = Boolean(access?.available) && !query.isError
  const reason = query.isError ? 'AI 配置状态读取失败，请刷新重试' : access?.reason || (!credits ? '正在读取 AI 配置状态' : !available ? '当前 AI 功能不可用' : null)
  return { ...query, available, reason, usingPersonalKey, needsKeyConfig }
}
