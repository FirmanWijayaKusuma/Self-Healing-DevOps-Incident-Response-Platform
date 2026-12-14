import { screen, waitFor } from '@testing-library/react'
import { HttpResponse, http } from 'msw'
import { describe, expect, it, vi } from 'vitest'
import { getToken } from '../auth/tokenStore'
import { renderApp, signIn } from './render'
import { API, VIEWER_TOKEN, listItem, problem, requestUrls, server } from './server'

describe('login', () => {
  it('signs in with a valid token, keeping it in sessionStorage only', async () => {
    const consoleCalls = (['log', 'info', 'warn', 'error', 'debug'] as const).map((method) =>
      vi.spyOn(console, method).mockImplementation(() => undefined),
    )
    const { user, container } = renderApp()

    const field = screen.getByLabelText('API token')
    expect(field).toHaveAttribute('type', 'password')
    await signIn(user, VIEWER_TOKEN)

    expect(await screen.findByRole('heading', { name: 'Incidents' })).toBeInTheDocument()
    expect(screen.getByText('vera')).toBeInTheDocument()
    expect(getToken()).toBe(VIEWER_TOKEN)

    // Never in localStorage, the URL, a request URL, the DOM or the console.
    expect(window.localStorage.length).toBe(0)
    expect(window.location.href).not.toContain(VIEWER_TOKEN)
    expect(requestUrls.length).toBeGreaterThan(0)
    for (const url of requestUrls) {
      expect(url).not.toContain(VIEWER_TOKEN)
    }
    expect(container.innerHTML).not.toContain(VIEWER_TOKEN)
    for (const spy of consoleCalls) {
      for (const call of spy.mock.calls) {
        expect(JSON.stringify(call)).not.toContain(VIEWER_TOKEN)
      }
    }
  })

  it('refuses an invalid token and stores nothing', async () => {
    const { user } = renderApp()

    await signIn(user, 'ipt_this-token-does-not-exist-00000000000000000')

    expect(await screen.findByRole('alert')).toHaveTextContent('This token is not valid')
    expect(getToken()).toBeNull()
    expect(window.localStorage.length).toBe(0)
    expect(screen.getByLabelText('API token')).toBeInTheDocument()
  })

  it('asks for a token when the field is empty', async () => {
    const { user } = renderApp()
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Enter your API token')
    expect(requestUrls).toHaveLength(0)
  })

  it('restores a session from sessionStorage, and logout removes the token', async () => {
    const { user } = renderApp({ token: VIEWER_TOKEN })

    expect(await screen.findByRole('heading', { name: 'Incidents' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Sign out' }))

    expect(getToken()).toBeNull()
    expect(screen.getByLabelText('API token')).toBeInTheDocument()
    expect(screen.getByText('You are signed out.')).toBeInTheDocument()
  })

  it('goes back to the login page and drops the token on any 401', async () => {
    server.use(
      http.get(`${API}/incidents`, ({ request }) => {
        const url = new URL(request.url)
        return url.searchParams.has('cursor')
          ? problem(401, 'Unauthorized', 'A valid API token is required')
          : HttpResponse.json({ items: [listItem()], nextCursor: 'cursor-1' })
      }),
    )
    const { user } = renderApp({ token: VIEWER_TOKEN })

    await user.click(await screen.findByRole('button', { name: 'Load more' }))

    expect(await screen.findByLabelText('API token')).toBeInTheDocument()
    expect(screen.getByText(/Your session ended/)).toBeInTheDocument()
    await waitFor(() => {
      expect(getToken()).toBeNull()
    })
  })

  it('drops a stored token that is no longer valid', async () => {
    renderApp({ token: 'ipt_revoked-token-0000000000000000000000000000' })

    expect(await screen.findByLabelText('API token')).toBeInTheDocument()
    expect(screen.getByText(/Your session ended/)).toBeInTheDocument()
    expect(getToken()).toBeNull()
  })
})
