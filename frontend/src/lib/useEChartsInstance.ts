import { useEffect, useRef, type MutableRefObject, type RefObject } from 'react'
import * as echarts from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import type { ECharts } from 'echarts/core'

echarts.use([CanvasRenderer])

export interface UseEChartsInstanceOptions {
  /** 图表实例创建后回调，用于绑定自定义事件；返回值在卸载时自动执行清理。 */
  onInit?: (chart: ECharts) => (() => void) | void
  /** 双击主图坐标区回调（已校验在 grid 0 内并换算为有效正价位）。 */
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  /** 双击换算价位时提供的基准最新价。 */
  getCurrentPrice?: () => number | null | undefined
}

export interface UseEChartsInstanceResult {
  containerRef: RefObject<HTMLDivElement>
  chartRef: MutableRefObject<ECharts | null>
}

/**
 * 统一封装 ECharts 实例生命周期：
 * - 挂载时创建 canvas 实例并监听 ResizeObserver 自动自适应
 * - 统一处理主图（gridIndex: 0）双击坐标换算与价位回调
 * - 卸载时依次清理业务监听、zrender 双击监听、ResizeObserver 与实例销毁
 */
export function useEChartsInstance(
  options: UseEChartsInstanceOptions = {},
): UseEChartsInstanceResult {
  const containerRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<ECharts | null>(null)

  const onInitRef = useRef(options.onInit)
  onInitRef.current = options.onInit
  const onPriceDoubleClickRef = useRef(options.onPriceDoubleClick)
  onPriceDoubleClickRef.current = options.onPriceDoubleClick
  const getCurrentPriceRef = useRef(options.getCurrentPrice)
  getCurrentPriceRef.current = options.getCurrentPrice

  useEffect(() => {
    const el = containerRef.current
    if (!el) return

    const chart = echarts.init(el, undefined, { renderer: 'canvas' })
    chartRef.current = chart

    const ro = new ResizeObserver(() => {
      chart.resize()
    })
    ro.observe(el)

    const handlePriceDoubleClick = (event: { offsetX: number; offsetY: number }) => {
      const callback = onPriceDoubleClickRef.current
      if (!callback) return
      const pixel: [number, number] = [event.offsetX, event.offsetY]
      if (!chart.containPixel({ gridIndex: 0 }, pixel)) return
      const coordinate = chart.convertFromPixel({ xAxisIndex: 0, yAxisIndex: 0 }, pixel)
      const price = Array.isArray(coordinate) ? Number(coordinate[1]) : NaN
      const currentPrice = getCurrentPriceRef.current?.()
      if (
        Number.isFinite(price)
        && price > 0
        && typeof currentPrice === 'number'
        && Number.isFinite(currentPrice)
        && currentPrice > 0
      ) {
        callback(price, currentPrice)
      }
    }
    chart.getZr()?.on('dblclick', handlePriceDoubleClick)

    const disposeCustom = onInitRef.current?.(chart)

    return () => {
      disposeCustom?.()
      chart.getZr()?.off('dblclick', handlePriceDoubleClick)
      ro.disconnect()
      chart.dispose()
      chartRef.current = null
    }
  }, [])

  return { containerRef, chartRef }
}
