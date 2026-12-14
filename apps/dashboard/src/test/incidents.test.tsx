import { screen, within } from '@testing-library/react'
import { HttpResponse, http } from 'msw'
import { describe, expect, it } from 'vitest'
import { renderApp } from './render'
import { API, VIEWER_TOKEN, investigation, incident, listItem, server } from './server'

const HTML_TITLE = '<img src=x onerror="window.hacked=1"><b>bold</b>'

describe('incident list', () => {
  it('shows incidents with a badge for pending proposals', async () => {
    renderApp({ token: VIEWER_TOKEN })

    const row = (await screen.findByRole('link', { name: '5xx spike on checkout' })).closest('tr')
    if (!row) throw new Error('no row')
    expect(within(row).getByText('HIGH')).toBeInTheDocument()
    expect(within(row).getByLabelText('2 pending proposals')).toHaveTextContent('2')
    expect(within(row).getByText('COMPLETED')).toBeInTheDocument()
  })

  it('"Load more" requests the next page with nextCursor and appends it', async () => {
    const seen: (string | null)[] = []
    server.use(
      http.get(`${API}/incidents`, ({ request }) => {
        const cursor = new URL(request.url).searchParams.get('cursor')
        seen.push(cursor)
        if (cursor === null) {
          return HttpResponse.json({ items: [listItem({ id: 'aaaaaaaa-0000-4000-8000-000000000001', title: 'first' })], nextCursor: 'opaque-cursor-1' })
        }
        return HttpResponse.json({ items: [listItem({ id: 'aaaaaaaa-0000-4000-8000-000000000002', title: 'second' })], nextCursor: null })
      }),
    )
    const { user } = renderApp({ token: VIEWER_TOKEN })

    expect(await screen.findByRole('link', { name: 'first' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Load more' }))

    expect(await screen.findByRole('link', { name: 'second' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'first' })).toBeInTheDocument()
    expect(seen).toEqual([null, 'opaque-cursor-1'])
    expect(screen.queryByRole('button', { name: 'Load more' })).not.toBeInTheDocument()
  })

  it('sends the filters to the API', async () => {
    const queries: string[] = []
    server.use(
      http.get(`${API}/incidents`, ({ request }) => {
        queries.push(new URL(request.url).search)
        return HttpResponse.json({ items: [], nextCursor: null })
      }),
    )
    const { user } = renderApp({ token: VIEWER_TOKEN })
    expect(await screen.findByText('No incidents match these filters.')).toBeInTheDocument()

    await user.selectOptions(screen.getByLabelText('Severity'), 'CRITICAL')
    await user.selectOptions(screen.getByLabelText('Investigation'), 'PENDING')

    await screen.findByText('No incidents match these filters.')
    expect(queries.at(-1)).toContain('severity=CRITICAL')
    expect(queries.at(-1)).toContain('investigationStatus=PENDING')
  })

  it('renders HTML from the API as plain text', async () => {
    server.use(
      http.get(`${API}/incidents`, () =>
        HttpResponse.json({ items: [listItem({ title: HTML_TITLE, serviceName: '<script>x</script>' })], nextCursor: null }),
      ),
    )
    const { container } = renderApp({ token: VIEWER_TOKEN })

    expect(await screen.findByText(HTML_TITLE)).toBeInTheDocument()
    expect(screen.getByText('<script>x</script>')).toBeInTheDocument()
    expect(container.querySelector('img')).toBeNull()
    expect(container.querySelector('b')).toBeNull()
    expect(container.querySelector('script')).toBeNull()
  })
})

describe('incident detail', () => {
  it('renders AI and alert text as plain text', async () => {
    server.use(
      http.get(`${API}/incidents/:id`, () => HttpResponse.json(incident({ title: HTML_TITLE }))),
      http.get(`${API}/incidents/:id/investigation`, () =>
        HttpResponse.json(
          investigation({
            summary: '<a href="javascript:alert(1)">click</a>',
            rootCause: '<iframe src="https://evil.example"></iframe>',
            recommendedActions: ['<img src=x onerror=alert(1)>'],
          }),
        ),
      ),
    )
    const { container } = renderApp({ token: VIEWER_TOKEN, path: '/incidents/11111111-1111-4111-8111-111111111111' })

    expect(await screen.findByRole('heading', { level: 1, name: HTML_TITLE })).toBeInTheDocument()
    expect(screen.getByText('<a href="javascript:alert(1)">click</a>')).toBeInTheDocument()
    expect(screen.getByText('<iframe src="https://evil.example"></iframe>')).toBeInTheDocument()
    expect(screen.getByText('<img src=x onerror=alert(1)>')).toBeInTheDocument()
    expect(container.querySelector('img, iframe, a[href^="javascript"], b')).toBeNull()
  })

  it('shows investigation, proposals and the audit log', async () => {
    renderApp({ token: VIEWER_TOKEN, path: '/incidents/11111111-1111-4111-8111-111111111111' })

    expect(await screen.findByText('Checkout returns 5xx since the last deploy.')).toBeInTheDocument()
    expect(screen.getByText('82 %')).toBeInTheDocument()
    expect(screen.getByText('Roll back the release')).toBeInTheDocument()
    expect(screen.getByText('litellm:deepseek/deepseek-flash')).toBeInTheDocument()
    expect(screen.getByLabelText('Proposal SCALE_UP')).toHaveTextContent('MEDIUM risk')
    expect(screen.getByLabelText('Proposal ROLLBACK_DEPLOYMENT')).toHaveTextContent('HIGH risk')
    expect(screen.getByText('ai-agent-worker', { exact: false })).toBeInTheDocument()
  })

  it('shows the alert episode of an incident from Alertmanager', async () => {
    server.use(
      http.get(`${API}/incidents/:id`, () =>
        HttpResponse.json(
          incident({
            source: 'alertmanager',
            alert: {
              status: 'RESOLVED',
              alertname: 'CheckoutDemoHighErrorRate',
              fingerprint: 'a1b2c3d4e5f60718',
              startsAt: '2026-12-14T10:00:00Z',
              lastSeenAt: '2026-12-14T10:06:00Z',
              resolvedAt: '2026-12-14T10:07:00Z',
            },
          }),
        ),
      ),
    )
    renderApp({ token: VIEWER_TOKEN, path: '/incidents/11111111-1111-4111-8111-111111111111' })

    const alert = await screen.findByLabelText('Alert')
    expect(alert).toHaveTextContent('Alert CheckoutDemoHighErrorRate: RESOLVED')
    expect(alert).toHaveTextContent('resolved')
  })

  it('shows no alert line for incidents from other sources', async () => {
    renderApp({ token: VIEWER_TOKEN, path: '/incidents/11111111-1111-4111-8111-111111111111' })

    expect(await screen.findByText('Checkout returns 5xx since the last deploy.')).toBeInTheDocument()
    expect(screen.queryByLabelText('Alert')).not.toBeInTheDocument()
  })

  it('says when no investigation is stored yet', async () => {
    server.use(
      http.get(`${API}/incidents/:id/investigation`, () =>
        HttpResponse.json(
          { title: 'Investigation not found', status: 404, detail: 'none' },
          { status: 404, headers: { 'Content-Type': 'application/problem+json' } },
        ),
      ),
    )
    renderApp({ token: VIEWER_TOKEN, path: '/incidents/11111111-1111-4111-8111-111111111111' })

    expect(await screen.findByText(/No investigation stored yet/)).toBeInTheDocument()
  })
})
