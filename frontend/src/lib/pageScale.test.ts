// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { applyPageScale, getPageScale, ZOOM_DEFAULT } from './pageScale'

beforeEach(() => {
  document.body.innerHTML = '<div id="root"></div>'
  applyPageScale(ZOOM_DEFAULT)
})

afterEach(() => {
  applyPageScale(ZOOM_DEFAULT)
  vi.restoreAllMocks()
})

it('caches activeScale in module state so getPageScale avoids getComputedStyle', () => {
  const spy = vi.spyOn(window, 'getComputedStyle')
  expect(getPageScale()).toBe(1)
  expect(applyPageScale(1.25)).toBe(1.25)
  expect(getPageScale()).toBe(1.25)
  expect(applyPageScale(0.5)).toBe(0.8)
  expect(getPageScale()).toBe(0.8)
  expect(spy).not.toHaveBeenCalled()
})
