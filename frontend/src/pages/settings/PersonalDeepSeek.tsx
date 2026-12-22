import { useEffect, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import {
  Check, Eye, EyeOff, KeyRound, Loader2, Plug, Save, Shield, Trash2, Wifi, WifiOff,
} from 'lucide-react'
import { api, type SettingsState } from '@/lib/api'
import { useCurrentUser } from '@/lib/auth'
import { QK } from '@/lib/queryKeys'
import { useSettings } from '@/lib/useSharedQueries'

export const DEFAULT_DEEPSEEK_MODELS = [
  'deepseek-chat',
  'deepseek-reasoner',
  'deepseek-v4-flash',
  'deepseek-v4-pro',
] as const

export const DEEPSEEK_MODEL_HINTS: Record<string, string> = {
  'deepseek-chat': '通用对话',
  'deepseek-reasoner': '深度推理',
  'deepseek-v4-flash': '快速轻量',
  'deepseek-v4-pro': '专业增强',
}

const INPUT_CLS =
  'w-full h-9 px-2.5 rounded-lg bg-base border-0 ring-1 ring-border/30 text-xs font-mono text-foreground placeholder:text-muted/30 focus:outline-none focus:ring-2 focus:ring-accent/30 transition-shadow'

export function PersonalDeepSeekPanel() {
  const qc = useQueryClient()
  const user = useCurrentUser()
  const { data: s } = useSettings()

  const models = s?.deepseek_models?.length ? s.deepseek_models : [...DEFAULT_DEEPSEEK_MODELS]
  const configured = Boolean(s?.ai_configured ?? s?.has_ai_key)

  const [model, setModel] = useState<string>(DEFAULT_DEEPSEEK_MODELS[0])
  const [apiKey, setApiKey] = useState('')
  const [showKey, setShowKey] = useState(false)
  const [saved, setSaved] = useState(false)
  const [errorMsg, setErrorMsg] = useState('')
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; msg: string } | null>(null)

  useEffect(() => {
    if (!s) return
    const list = s.deepseek_models?.length ? s.deepseek_models : [...DEFAULT_DEEPSEEK_MODELS]
    const current = s.ai_model && list.includes(s.ai_model) ? s.ai_model : list[0]
    setModel(current)
  }, [s])

  const syncCaches = (res: { ai_model: string; has_ai_key: boolean; ai_configured: boolean }) => {
    qc.setQueryData<SettingsState>(QK.settings, prev => prev ? {
      ...prev,
      ai_provider: 'openai_compat',
      ai_base_url: 'https://api.deepseek.com',
      ai_model: res.ai_model,
      has_ai_key: res.has_ai_key,
      ai_configured: res.ai_configured,
      ai_key_scope: 'personal',
    } : prev)
    void qc.invalidateQueries({ queryKey: QK.settings })
    if (user?.id) void qc.invalidateQueries({ queryKey: QK.aiCredits(user.id) })
    window.dispatchEvent(new Event('ai-config-changed'))
  }

  const save = useMutation({
    mutationFn: () => {
      const trimmedKey = apiKey.trim()
      return api.savePersonalAiSettings({
        model,
        ...(trimmedKey ? { api_key: trimmedKey } : {}),
      })
    },
    onMutate: () => { setErrorMsg(''); setTestResult(null) },
    onSuccess: (res) => {
      setApiKey('')
      setShowKey(false)
      setSaved(true)
      syncCaches(res)
      setTimeout(() => setSaved(false), 2000)
    },
    onError: (err) => {
      setErrorMsg(err instanceof Error ? err.message : '保存失败')
    },
  })

  const clearKey = useMutation({
    mutationFn: () => api.clearPersonalAiKey(),
    onMutate: () => { setErrorMsg(''); setTestResult(null) },
    onSuccess: (res) => {
      setApiKey('')
      setShowKey(false)
      syncCaches(res)
    },
    onError: (err) => {
      setErrorMsg(err instanceof Error ? err.message : '清除失败')
    },
  })

  const trimmedKey = apiKey.trim()
  const canSave = configured || trimmedKey.length > 0

  const handleTest = async () => {
    setTesting(true)
    setTestResult(null)
    setErrorMsg('')
    try {
      if (trimmedKey || model !== s?.ai_model) {
        const res = await api.savePersonalAiSettings({
          model,
          ...(trimmedKey ? { api_key: trimmedKey } : {}),
        })
        setApiKey('')
        setShowKey(false)
        syncCaches(res)
      }
      const r = await api.strategyAiTest()
      setTestResult({ ok: r.ok, msg: r.ok ? `连通成功 · ${r.model ?? model}` : (r.error ?? '测试失败') })
    } catch (e: unknown) {
      setTestResult({ ok: false, msg: e instanceof Error ? e.message : '测试失败' })
    } finally {
      setTesting(false)
    }
  }

  return (
    <div className="space-y-5 max-w-2xl">
      <section className="rounded-card border border-border bg-surface p-5">
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-2.5">
            <Plug className="h-4 w-4 text-secondary" />
            <h2 className="text-sm font-medium text-foreground">连接状态</h2>
          </div>
          {(configured || trimmedKey.length > 0) && (
            <button
              type="button"
              onClick={handleTest}
              disabled={testing || save.isPending || clearKey.isPending}
              className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-btn bg-elevated hover:bg-elevated/80 text-xs text-secondary transition-colors duration-150 ease-smooth disabled:opacity-50"
            >
              {testing ? <Loader2 className="h-3 w-3 animate-spin" /> : <Wifi className="h-3 w-3" />}
              {testing ? '测试中' : '测试'}
            </button>
          )}
        </div>
        <div className="flex items-center gap-3">
          <div className={`w-9 h-9 rounded-lg flex items-center justify-center shrink-0 ${configured ? 'bg-emerald-400/10 text-emerald-400' : 'bg-amber-400/10 text-amber-400'}`}>
            {configured ? <Wifi className="h-4.5 w-4.5" /> : <WifiOff className="h-4.5 w-4.5" />}
          </div>
          <div className="min-w-0">
            <div className="text-sm font-medium text-foreground">
              {configured ? 'DeepSeek 已配置' : 'DeepSeek API Key 未配置'}
            </div>
            <div className="text-xs text-muted mt-0.5 truncate">
              {configured
                ? `${s?.ai_model || model} · 已配置个人 API Key`
                : '配置你的 DeepSeek API Key 后即可使用 AI 助手、个股分析、财务分析和轮动分析。'}
            </div>
          </div>
        </div>
        {testResult && (
          <div className={`mt-3 rounded-btn border px-3 py-2 text-xs flex items-center gap-2 ${testResult.ok ? 'border-emerald-400/20 bg-emerald-400/[0.04] text-emerald-400' : 'border-danger/20 bg-danger/[0.04] text-danger'}`}>
            <div className={`w-1.5 h-1.5 rounded-full shrink-0 ${testResult.ok ? 'bg-emerald-400' : 'bg-danger'}`} />
            {testResult.msg}
          </div>
        )}
      </section>

      <section className="rounded-card border border-border bg-surface p-5">
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-2.5">
            <KeyRound className="h-4 w-4 text-secondary" />
            <h2 className="text-sm font-medium text-foreground">DeepSeek 个人配置</h2>
          </div>
          <span className="rounded-full border border-border/40 bg-base/50 px-2 py-0.5 font-mono text-[10px] text-muted">
            api.deepseek.com
          </span>
        </div>

        <div className="space-y-4">
          <div className="space-y-1.5">
            <label htmlFor="personal-deepseek-model" className="block text-[10px] text-muted/50 uppercase tracking-wider">
              DeepSeek 模型
            </label>
            <select
              id="personal-deepseek-model"
              aria-label="DeepSeek 模型"
              value={model}
              onChange={e => setModel(e.target.value)}
              className={INPUT_CLS}
            >
              {models.map(id => (
                <option key={id} value={id}>
                  {DEEPSEEK_MODEL_HINTS[id] ? `${id}（${DEEPSEEK_MODEL_HINTS[id]}）` : id}
                </option>
              ))}
            </select>
            <div className="text-[10px] text-muted">选择调用 DeepSeek 官方接口时使用的模型。</div>
          </div>

          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <label htmlFor="personal-deepseek-key" className="block text-[10px] text-muted/50 uppercase tracking-wider">
                DeepSeek API Key
              </label>
              <span className={`text-[10px] font-medium ${configured ? 'text-emerald-400' : 'text-amber-400'}`} role="status">
                {configured ? '已配置' : '未配置'}
              </span>
            </div>
            <div className="flex gap-2">
              <div className="relative flex-1">
                <input
                  id="personal-deepseek-key"
                  aria-label="DeepSeek API Key"
                  type={showKey ? 'text' : 'password'}
                  autoComplete="off"
                  value={apiKey}
                  onChange={e => setApiKey(e.target.value)}
                  placeholder={configured ? '已配置（留空保持不变，输入新 Key 将覆盖）' : 'sk-...'}
                  className={`${INPUT_CLS} pr-9`}
                />
                <button
                  type="button"
                  onClick={() => setShowKey(v => !v)}
                  aria-label={showKey ? '隐藏 API Key' : '显示 API Key'}
                  className="absolute right-2 top-1/2 -translate-y-1/2 text-muted hover:text-foreground transition-colors"
                >
                  {showKey ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                </button>
              </div>
              {configured && (
                <button
                  type="button"
                  onClick={() => clearKey.mutate()}
                  disabled={clearKey.isPending || save.isPending}
                  className="h-9 px-3 rounded-lg border border-danger/30 text-xs text-danger hover:bg-danger/10 disabled:opacity-40 transition-colors inline-flex items-center gap-1.5 shrink-0"
                >
                  {clearKey.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Trash2 className="h-3.5 w-3.5" />}
                  清除 Key
                </button>
              )}
            </div>
            <div className="text-[10px] text-muted">
              在{' '}
              <a href="https://platform.deepseek.com/api_keys" target="_blank" rel="noreferrer" className="text-accent hover:underline">
                platform.deepseek.com
              </a>
              {' '}申请你的 API Key。未配置时将无法使用任何 AI 功能。
            </div>
          </div>

          {errorMsg && (
            <div role="alert" className="rounded-btn border border-danger/20 bg-danger/[0.04] px-3 py-2 text-xs text-danger">
              {errorMsg}
            </div>
          )}
        </div>
      </section>

      <div className="rounded-card border border-amber-400/20 bg-amber-400/[0.04] px-4 py-3 flex items-start gap-3">
        <Shield className="h-4 w-4 text-amber-400/70 mt-0.5 shrink-0" />
        <div className="text-[11px] text-amber-400/70 leading-relaxed">
          你的 DeepSeek API Key 仅保存在当前账号的隔离存储中，仅用于你本人发起的 AI 请求，不会与其他账号共享，网页也不会回显已保存的密钥内容。
        </div>
      </div>

      <div className="flex gap-2">
        <button
          type="button"
          onClick={() => save.mutate()}
          disabled={save.isPending || !canSave}
          className="flex-1 h-10 rounded-xl bg-accent text-white text-sm font-semibold flex items-center justify-center gap-2 hover:bg-accent/90 disabled:opacity-40 transition-all"
        >
          {save.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : saved ? <Check className="h-4 w-4" /> : <Save className="h-4 w-4" />}
          {save.isPending ? '保存中...' : saved ? '已保存' : '保存配置'}
        </button>
      </div>
    </div>
  )
}
