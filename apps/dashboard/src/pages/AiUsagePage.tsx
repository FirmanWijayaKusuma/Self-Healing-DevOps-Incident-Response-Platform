import { useEffect, useState } from 'react'
import { api, describeError } from '../api/client'
import type { AiUsageSummary, UsageLatency } from '../api/types'
import { ErrorMessage, Loading, Time } from '../components/ui'

const WINDOWS = [
  { id: '24h', label: 'Last 24 hours', hours: 24 },
  { id: '7d', label: 'Last 7 days', hours: 7 * 24 },
  { id: '31d', label: 'Last 31 days', hours: 31 * 24 },
] as const

type WindowId = (typeof WINDOWS)[number]['id']

const integer = new Intl.NumberFormat('en-US')
const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 6 })

function cost(value: number | null): string {
  return value === null ? 'not configured' : usd.format(value)
}

function latency(value: UsageLatency): string {
  if (value.avg === null) return '–'
  return `avg ${integer.format(Math.round(value.avg))} ms · p95 ${value.p95 === null ? '–' : integer.format(Math.round(value.p95))} ms`
}

export function AiUsagePage() {
  const [windowId, setWindowId] = useState<WindowId>('24h')
  const [summary, setSummary] = useState<AiUsageSummary | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let active = true
    const hours = WINDOWS.find((option) => option.id === windowId)?.hours ?? 24
    const to = new Date()
    const from = new Date(to.getTime() - hours * 3_600_000)
    api
      .aiUsage(from.toISOString(), to.toISOString())
      .then((loaded) => {
        if (!active) return
        setSummary(loaded)
        setError(null)
      })
      .catch((reason: unknown) => {
        if (active) setError(describeError(reason))
      })
    return () => {
      active = false
    }
  }, [windowId])

  return (
    <section aria-labelledby="usage-heading">
      <h1 id="usage-heading">AI cost and usage</h1>
      <fieldset className="segmented">
        <legend>Time range</legend>
        {WINDOWS.map((option) => (
          <label key={option.id}>
            <input
              type="radio"
              name="usage-window"
              value={option.id}
              checked={windowId === option.id}
              onChange={() => {
                setSummary(null)
                setWindowId(option.id)
              }}
            />
            {option.label}
          </label>
        ))}
      </fieldset>

      <ErrorMessage message={error} />
      {!summary && !error && <Loading label="Loading usage…" />}
      {summary && (
        <>
          <p className="muted">
            <Time value={summary.from} /> – <Time value={summary.to} />
          </p>
          <dl className="stats">
            <div>
              <dt>Estimated cost</dt>
              <dd>{cost(summary.estimatedCostUsd)}</dd>
              <dd className="muted">
                {integer.format(summary.requestsWithCostEstimate)} of {integer.format(summary.totalRequests)} requests
                priced
              </dd>
            </div>
            <div>
              <dt>Requests</dt>
              <dd>{integer.format(summary.totalRequests)}</dd>
              <dd className="muted">
                {Object.entries(summary.requestsByOutcome)
                  .map(([outcome, count]) => `${outcome} ${integer.format(count)}`)
                  .join(' · ')}
              </dd>
            </div>
            <div>
              <dt>Tokens</dt>
              <dd>{integer.format(summary.tokens.total)}</dd>
              <dd className="muted">
                prompt {integer.format(summary.tokens.prompt)} (cached {integer.format(summary.tokens.cachedPrompt)})
                · completion {integer.format(summary.tokens.completion)}
              </dd>
            </div>
            <div>
              <dt>Latency</dt>
              <dd>{latency(summary.latencyMs)}</dd>
            </div>
          </dl>

          <h2>By model</h2>
          {summary.byModel.length === 0 ? (
            <p className="muted">No AI requests in this time range.</p>
          ) : (
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th scope="col">Provider / model</th>
                    <th scope="col">Requests</th>
                    <th scope="col">Tokens</th>
                    <th scope="col">Latency</th>
                    <th scope="col">Estimated cost</th>
                  </tr>
                </thead>
                <tbody>
                  {summary.byModel.map((model) => (
                    <tr key={`${model.provider}/${model.model}`}>
                      <td>
                        {model.provider} / <code>{model.model}</code>
                      </td>
                      <td>{integer.format(model.requests)}</td>
                      <td>{integer.format(model.tokens.total)}</td>
                      <td>{latency(model.latencyMs)}</td>
                      <td>{cost(model.estimatedCostUsd)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </section>
  )
}
