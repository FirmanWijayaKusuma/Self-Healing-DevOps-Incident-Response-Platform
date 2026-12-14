import { renderHook, screen } from '@testing-library/react'
import { HttpResponse, http } from 'msw'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { AiUsageSummary } from '../api/types'
import { useVisibleInterval } from '../useVisibleInterval'
import { renderApp } from './render'
import { API, VIEWER_TOKEN, server } from './server'

function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  document.dispatchEvent(new Event('visibilitychange'))
}

describe('auto-refresh timer', () => {
  afterEach(() => {
    vi.useRealTimers()
    setVisibility('visible')
  })

  it('ticks every interval while visible and stops while the tab is hidden', () => {
    vi.useFakeTimers()
    setVisibility('visible')
    const callback = vi.fn()
    const { unmount } = renderHook(() => {
      useVisibleInterval(callback, 15_000)
    })

    vi.advanceTimersByTime(15_000)
    expect(callback).toHaveBeenCalledTimes(1)

    setVisibility('hidden')
    vi.advanceTimersByTime(60_000)
    expect(callback).toHaveBeenCalledTimes(1)

    setVisibility('visible') // one immediate refresh, then the timer again
    expect(callback).toHaveBeenCalledTimes(2)
    vi.advanceTimersByTime(15_000)
    expect(callback).toHaveBeenCalledTimes(3)

    unmount()
    vi.advanceTimersByTime(60_000)
    expect(callback).toHaveBeenCalledTimes(3)
  })
})

describe('AI cost page', () => {
  it('asks for the chosen window and shows the totals', async () => {
    const windows: number[] = []
    const summary: AiUsageSummary = {
      from: '2026-12-13T10:00:00Z',
      to: '2026-12-14T10:00:00Z',
      totalRequests: 12,
      requestsByOutcome: { SUCCESS: 10, INVALID_OUTPUT: 1, HTTP_ERROR: 1, TIMEOUT: 0 },
      tokens: { prompt: 1000, cachedPrompt: 200, completion: 300, total: 1300 },
      latencyMs: { avg: 812.4, p95: 1500 },
      estimatedCostUsd: 0.00123,
      requestsWithCostEstimate: 10,
      byModel: [
        {
          provider: 'deepseek',
          model: 'deepseek/deepseek-flash',
          requests: 12,
          requestsByOutcome: { SUCCESS: 10 },
          tokens: { prompt: 1000, cachedPrompt: 200, completion: 300, total: 1300 },
          latencyMs: { avg: 812.4, p95: 1500 },
          estimatedCostUsd: 0.00123,
        },
      ],
    }
    server.use(
      http.get(`${API}/ai-usage/summary`, ({ request }) => {
        const url = new URL(request.url)
        const from = Date.parse(url.searchParams.get('from') ?? '')
        const to = Date.parse(url.searchParams.get('to') ?? '')
        windows.push((to - from) / 3_600_000)
        return HttpResponse.json(summary)
      }),
    )
    const { user } = renderApp({ token: VIEWER_TOKEN, path: '/ai-usage' })

    expect(await screen.findAllByText('$0.00123')).toHaveLength(2)
    expect(screen.getAllByText('1,300')).not.toHaveLength(0)
    expect(screen.getByText('deepseek/deepseek-flash')).toBeInTheDocument()

    await user.click(screen.getByLabelText('Last 7 days'))
    await screen.findAllByText('$0.00123')
    await user.click(screen.getByLabelText('Last 31 days'))
    await screen.findAllByText('$0.00123')

    expect(windows).toEqual([24, 168, 744])
  })

  it('says when prices are not configured', async () => {
    server.use(
      http.get(`${API}/ai-usage/summary`, () =>
        HttpResponse.json({
          from: '2026-12-13T10:00:00Z',
          to: '2026-12-14T10:00:00Z',
          totalRequests: 0,
          requestsByOutcome: { SUCCESS: 0 },
          tokens: { prompt: 0, cachedPrompt: 0, completion: 0, total: 0 },
          latencyMs: { avg: null, p95: null },
          estimatedCostUsd: null,
          requestsWithCostEstimate: 0,
          byModel: [],
        } satisfies AiUsageSummary),
      ),
    )
    renderApp({ token: VIEWER_TOKEN, path: '/ai-usage' })

    expect(await screen.findByText('not configured')).toBeInTheDocument()
    expect(screen.getByText('No AI requests in this time range.')).toBeInTheDocument()
  })
})

describe('routing', () => {
  it('shows a not-found page for an unknown path', async () => {
    renderApp({ token: VIEWER_TOKEN, path: '/nope' })
    expect(await screen.findByRole('heading', { name: 'Page not found' })).toBeInTheDocument()
  })
})
