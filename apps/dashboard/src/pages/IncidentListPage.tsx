import { useCallback, useEffect, useRef, useState } from 'react'
import { api, describeError } from '../api/client'
import type { IncidentListItem, InvestigationFilter, Severity } from '../api/types'
import { Badge, ErrorMessage, Loading, SeverityBadge, Time } from '../components/ui'
import { Link } from '../router'
import { useVisibleInterval } from '../useVisibleInterval'

export const PAGE_SIZE = 20
export const REFRESH_MS = 15_000
const MAX_LIMIT = 100

const SEVERITIES: Severity[] = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW']
const INVESTIGATION_FILTERS: InvestigationFilter[] = ['COMPLETED', 'FAILED', 'PENDING']

interface Filters {
  severity?: Severity
  investigationStatus?: InvestigationFilter
}

type LoadState = 'loading' | 'ready' | 'error'

export function IncidentListPage() {
  const [filters, setFilters] = useState<Filters>({})
  const [items, setItems] = useState<IncidentListItem[]>([])
  const [nextCursor, setNextCursor] = useState<string | null>(null)
  const [state, setState] = useState<LoadState>('loading')
  const [error, setError] = useState<string | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const [refreshedAt, setRefreshedAt] = useState<string | null>(null)
  // Every first-page load starts a new generation; responses of an older one (filters changed, refreshed while
  // "load more" was running) are dropped.
  const generation = useRef(0)
  const loadedCount = useRef(0)

  const loadFirstPage = useCallback(
    (limit: number) => {
      const current = ++generation.current
      api
        .listIncidents({ ...filters, limit })
        .then((page) => {
          if (current !== generation.current) return
          setItems(page.items)
          loadedCount.current = page.items.length
          setNextCursor(page.nextCursor)
          setState('ready')
          setError(null)
          setRefreshedAt(new Date().toISOString())
        })
        .catch((reason: unknown) => {
          if (current !== generation.current) return
          setError(describeError(reason))
          setState((previous) => (previous === 'ready' ? 'ready' : 'error'))
        })
    },
    [filters],
  )

  useEffect(() => {
    loadFirstPage(PAGE_SIZE)
  }, [loadFirstPage])

  // Auto-refresh: reload as many items as are shown, so "load more" pages are not lost (at most 100).
  const refresh = useCallback(() => {
    loadFirstPage(Math.min(MAX_LIMIT, Math.max(PAGE_SIZE, loadedCount.current)))
  }, [loadFirstPage])
  useVisibleInterval(refresh, REFRESH_MS)

  const loadMore = () => {
    if (!nextCursor) return
    const current = generation.current
    setLoadingMore(true)
    api
      .listIncidents({ ...filters, limit: PAGE_SIZE, cursor: nextCursor })
      .then((page) => {
        if (current !== generation.current) return
        setItems((previous) => {
          const known = new Set(previous.map((item) => item.id))
          const merged = [...previous, ...page.items.filter((item) => !known.has(item.id))]
          loadedCount.current = merged.length
          return merged
        })
        setNextCursor(page.nextCursor)
        setError(null)
      })
      .catch((reason: unknown) => {
        if (current === generation.current) setError(describeError(reason))
      })
      .finally(() => {
        setLoadingMore(false)
      })
  }

  const changeFilters = (next: Filters) => {
    setFilters(next)
    setItems([])
    setNextCursor(null)
    setState('loading')
  }

  return (
    <section aria-labelledby="incidents-heading">
      <h1 id="incidents-heading">Incidents</h1>
      <form className="filters" onSubmit={(event) => {
        event.preventDefault()
      }}>
        <div>
          <label htmlFor="filter-severity">Severity</label>
          <select
            id="filter-severity"
            value={filters.severity ?? ''}
            onChange={(event) => {
              const next: Filters = { ...filters }
              const value = event.target.value as Severity | ''
              if (value) next.severity = value
              else delete next.severity
              changeFilters(next)
            }}
          >
            <option value="">All</option>
            {SEVERITIES.map((severity) => (
              <option key={severity} value={severity}>
                {severity}
              </option>
            ))}
          </select>
        </div>
        <div>
          <label htmlFor="filter-investigation">Investigation</label>
          <select
            id="filter-investigation"
            value={filters.investigationStatus ?? ''}
            onChange={(event) => {
              const next: Filters = { ...filters }
              const value = event.target.value as InvestigationFilter | ''
              if (value) next.investigationStatus = value
              else delete next.investigationStatus
              changeFilters(next)
            }}
          >
            <option value="">All</option>
            {INVESTIGATION_FILTERS.map((status) => (
              <option key={status} value={status}>
                {status === 'PENDING' ? 'PENDING (none yet)' : status}
              </option>
            ))}
          </select>
        </div>
        <p className="muted refreshed" aria-live="polite">
          {refreshedAt ? (
            <>
              Updated <Time value={refreshedAt} />, refreshes every {REFRESH_MS / 1000} s
            </>
          ) : null}
        </p>
      </form>

      <ErrorMessage message={error} />
      {state === 'loading' && <Loading label="Loading incidents…" />}
      {state === 'ready' && items.length === 0 && <p>No incidents match these filters.</p>}
      {items.length > 0 && (
        <div className="table-wrap">
          <table>
            <caption className="visually-hidden">Incidents, newest first</caption>
            <thead>
              <tr>
                <th scope="col">Created</th>
                <th scope="col">Severity</th>
                <th scope="col">Service</th>
                <th scope="col">Title</th>
                <th scope="col">Investigation</th>
                <th scope="col">Pending proposals</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.id}>
                  <td>
                    <Time value={item.createdAt} />
                  </td>
                  <td>
                    <SeverityBadge severity={item.severity} />
                  </td>
                  <td>{item.serviceName}</td>
                  <td>
                    <Link to={`/incidents/${item.id}`}>{item.title}</Link>
                  </td>
                  <td>
                    {item.investigation ? (
                      <>
                        <Badge tone={item.investigation.status === 'COMPLETED' ? 'green' : 'red'}>
                          {item.investigation.status}
                        </Badge>{' '}
                        {item.investigation.priority ?? ''}
                      </>
                    ) : (
                      <Badge tone="gray">PENDING</Badge>
                    )}
                  </td>
                  <td>
                    {item.pendingProposals > 0 ? (
                      <span aria-label={`${item.pendingProposals} pending proposals`}>
                        <Badge tone="blue">{item.pendingProposals}</Badge>
                      </span>
                    ) : (
                      <span className="muted">0</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {nextCursor && (
        <button type="button" onClick={loadMore} disabled={loadingMore}>
          {loadingMore ? 'Loading…' : 'Load more'}
        </button>
      )}
    </section>
  )
}
