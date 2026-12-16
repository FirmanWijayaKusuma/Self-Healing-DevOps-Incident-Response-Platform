import type { InvestigationEvidence, MetricSummary } from '../api/types'
import { Time } from '../components/ui'

const LABELS: Record<string, string> = {
  request_rate: 'Request rate',
  error_ratio: 'Error ratio',
  p95_latency: 'p95 latency',
}

const number = new Intl.NumberFormat('en-GB', { maximumSignificantDigits: 4 })

function formatted(value: number | null, unit: string): string {
  if (value === null) return '–'
  if (unit === 'ratio') return `${number.format(value * 100)} %`
  return `${number.format(value)} ${unit === 'seconds' ? 's' : unit}`
}

function MetricRow({ metric }: { metric: MetricSummary }) {
  return (
    <tr>
      <th scope="row">{LABELS[metric.name] ?? metric.name}</th>
      <td>{formatted(metric.now, metric.unit)}</td>
      <td>{formatted(metric.min, metric.unit)}</td>
      <td>{formatted(metric.max, metric.unit)}</td>
      <td>{formatted(metric.last, metric.unit)}</td>
    </tr>
  )
}

/** The metric snapshot the AI received with the incident. Its strings come from Prometheus labels: plain text only. */
export function Evidence({ evidence }: { evidence: InvestigationEvidence | null }) {
  return (
    <section aria-labelledby="evidence-heading">
      <h2 id="evidence-heading">Evidence</h2>
      {evidence === null ? (
        <p className="muted">No metrics were sent with this investigation.</p>
      ) : (
        <>
          <p className="muted">
            Prometheus metrics the AI received, <Time value={evidence.window.from} /> to <Time value={evidence.window.to} />
          </p>
          <div className="table-wrap">
            <table aria-label="Metrics">
              <thead>
                <tr>
                  <th scope="col">Metric</th>
                  <th scope="col">Now</th>
                  <th scope="col">Min</th>
                  <th scope="col">Max</th>
                  <th scope="col">Last</th>
                </tr>
              </thead>
              <tbody>
                {evidence.metrics.map((metric) => (
                  <MetricRow key={metric.name} metric={metric} />
                ))}
              </tbody>
            </table>
          </div>
          <h3 id="error-types-heading">Top error types</h3>
          {evidence.topErrorTypes.length === 0 ? (
            <p className="muted">No errors in the last 5 minutes of this window.</p>
          ) : (
            <ol aria-labelledby="error-types-heading">
              {evidence.topErrorTypes.map((error, index) => (
                <li key={index}>
                  <code>{error.errorType}</code> {number.format(error.ratePerSecond)} errors/s
                </li>
              ))}
            </ol>
          )}
        </>
      )}
    </section>
  )
}
