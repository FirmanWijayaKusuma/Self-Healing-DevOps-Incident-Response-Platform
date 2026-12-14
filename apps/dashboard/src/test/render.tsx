import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { App } from '../App'
import { setToken } from '../auth/tokenStore'

/** Renders the whole app at {@code path}, optionally already signed in with {@code token}. */
export function renderApp({ token, path = '/' }: { token?: string; path?: string } = {}) {
  window.history.replaceState(null, '', path)
  if (token) {
    setToken(token)
  }
  const user = userEvent.setup()
  const view = render(<App />)
  return { user, ...view }
}

export async function signIn(user: ReturnType<typeof userEvent.setup>, token: string) {
  await user.type(screen.getByLabelText('API token'), token)
  await user.click(screen.getByRole('button', { name: 'Sign in' }))
}
