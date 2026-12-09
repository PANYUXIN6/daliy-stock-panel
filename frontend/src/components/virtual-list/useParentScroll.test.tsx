// @vitest-environment jsdom
import { act, useRef } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { applyPageScale, ZOOM_DEFAULT } from '@/lib/pageScale'
import { useParentScroll } from './useParentScroll'

afterEach(() => {
  applyPageScale(ZOOM_DEFAULT)
  vi.restoreAllMocks()
})

it('scales visual bounding rect offset by getPageScale and skips layout effect on unrelated rerenders', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  document.body.innerHTML = '<div id="root"></div>'
  applyPageScale(1.25)

  const scrollEl = document.createElement('div')
  Object.defineProperty(scrollEl, 'scrollHeight', { value: 1000, configurable: true })
  Object.defineProperty(scrollEl, 'clientHeight', { value: 400, configurable: true })
  Object.defineProperty(scrollEl, 'scrollTop', { value: 50, configurable: true })
  scrollEl.style.overflowY = 'auto'
  scrollEl.getBoundingClientRect = vi.fn(() => ({ top: 100 } as DOMRect))

  const containerEl = document.createElement('div')
  containerEl.getBoundingClientRect = vi.fn(() => ({ top: 225 } as DOMRect))
  scrollEl.appendChild(containerEl)
  document.body.appendChild(scrollEl)

  let latestMargin = -1
  function Probe({ tick }: { tick: number }) {
    const ref = useRef<HTMLDivElement>(containerEl)
    latestMargin = useParentScroll(ref, true).scrollMargin
    return <span>{tick}</span>
  }

  const host = document.createElement('div')
  const root = createRoot(host)
  try {
    await act(async () => root.render(<Probe tick={1} />))
    // (225 - 100) / 1.25 + 50 = 100 + 50 = 150
    expect(latestMargin).toBe(150)
    const callsAfterMount = vi.mocked(containerEl.getBoundingClientRect).mock.calls.length
    await act(async () => root.render(<Probe tick={2} />))
    expect(vi.mocked(containerEl.getBoundingClientRect).mock.calls.length).toBe(callsAfterMount)
  } finally {
    await act(async () => root.unmount())
    scrollEl.remove()
    vi.unstubAllGlobals()
  }
})
