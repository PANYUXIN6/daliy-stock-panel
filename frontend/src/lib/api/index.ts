import { aiEndpoints } from './endpoints/ai'
import { authEndpoints } from './endpoints/auth'
import { dataEndpoints } from './endpoints/data'
import { eveningEndpoints } from './endpoints/evening'
import { marketEndpoints } from './endpoints/market'
import { paperEndpoints } from './endpoints/paper'
import { settingsEndpoints } from './endpoints/settings'
import { strategyEndpoints } from './endpoints/strategy'

export type { AiCredits, AiFeature } from '../aiGeneration'
export { ApiError, friendlyStreamError } from './client'
export { streamNdjson, type StreamNdjsonOptions } from './stream'
export * from './types/index'
export {
  REGIME_STATE_LABELS,
  REGIME_STATE_COLORS,
  MARKET_PHASE_LABELS,
  MARKET_PHASE_COLORS,
  MARKET_PHASE_ORDER,
} from '../display-constants'

export const api = {
  ...eveningEndpoints,
  ...authEndpoints,
  ...settingsEndpoints,
  ...marketEndpoints,
  ...dataEndpoints,
  ...aiEndpoints,
  ...strategyEndpoints,
  ...paperEndpoints,
}
