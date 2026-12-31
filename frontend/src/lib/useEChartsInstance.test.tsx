// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useEChartsInstance } from './useEChartsInstance'

const mocks = vi.hoisted(() => {
  const zrHandlers: Record<string, (e: any) => void> = {}
  const zr = {
    on: vi.fn((event: string, cb: (e: any) => void) => { zrHandlers[event] = cb }),
    off: vi.fn((event: string) => { delete zrHandlers[event] }),
  }
  const chart = {
    resize: vi.fn(),
    dispose: vi.fn(),
    containPixel: vi.fn(() => true),
    convertFromPixel: vi.fn(() => [0, 12.34]),
    getZr: () => zr,
  }
  let roCb: (() => void) | null = null
  const roDisconnect = vi.fn()
  return {
    zrHandlers, zr, chart, roDisconnect,
    setRoCb: (cb: () => void) => { roCb = cb },
    triggerResize: () => roCb?.(),
  }
})

vi.mock('echarts/core', () => ({ use: vi.fn(), init: () => mocks.chart }))

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class {
    constructor(cb: () => void) { mocks.setRoCb(cb) }
    observe() {}
    disconnect() { mocks.roDisconnect() }
  })
  mocks.chart.resize.mockClear()
  mocks.chart.dispose.mockClear()
  mocks.chart.containPixel.mockReset().mockReturnValue(true)
  mocks.chart.convertFromPixel.mockReset().mockReturnValue([0, 12.34])
  mocks.zr.on.mockClear()
  mocks.zr.off.mockClear()
  mocks.roDisconnect.mockClear()
})

afterEach(() => { vi.unstubAllGlobals() })

it('manages init, ResizeObserver, grid-0 double-click price conversion, and full cleanup', async () => {
  const onDoubleClick = vi.fn()
  const customCleanup = vi.fn()
  const onInit = vi.fn(() => customCleanup)

  function Host() {
    const { containerRef } = useEChartsInstance({
      onInit,
      onPriceDoubleClick: onDoubleClick,
      getCurrentPrice: () => 11.5,
    })
    return <div ref={containerRef} />
  }

  const root = createRoot(document.createElement('div'))
  await act(async () => root.render(<Host />))
  expect(onInit).toHaveBeenCalledWith(mocks.chart)

  mocks.triggerResize()
  expect(mocks.chart.resize).toHaveBeenCalledTimes(1)

  mocks.zrHandlers.dblclick?.({ offsetX: 100, offsetY: 50 })
  expect(onDoubleClick).toHaveBeenCalledWith(12.34, 11.5)

  mocks.chart.containPixel.mockReturnValueOnce(false)
  mocks.zrHandlers.dblclick?.({ offsetX: 5, offsetY: 5 })
  expect(onDoubleClick).toHaveBeenCalledTimes(1)

  await act(async () => root.unmount())
  expect(customCleanup).toHaveBeenCalledTimes(1)
  expect(mocks.zr.off).toHaveBeenCalledWith('dblclick', expect.any(Function))
  expect(mocks.roDisconnect).toHaveBeenCalledTimes(1)
  expect(mocks.chart.dispose).toHaveBeenCalledTimes(1)
})
