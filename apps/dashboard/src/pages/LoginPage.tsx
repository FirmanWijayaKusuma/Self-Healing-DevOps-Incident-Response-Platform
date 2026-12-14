import { useState, type SubmitEvent } from 'react'
import { useAuth } from '../auth/AuthContext'
import { ErrorMessage } from '../components/ui'

export function LoginPage({ notice }: { notice: string | null }) {
  const { login } = useAuth()
  const [token, setTokenInput] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const onSubmit = async (event: SubmitEvent<HTMLFormElement>) => {
    event.preventDefault()
    setBusy(true)
    setError(null)
    const message = await login(token)
    setBusy(false)
    if (message) {
      setError(message)
    }
  }

  return (
    <main className="login" id="main">
      <h1>Incident Dashboard</h1>
      {notice && (
        <p className="notice" role="status">
          {notice}
        </p>
      )}
      {/* method="post" with no action: even without JavaScript the token never ends up in a URL. */}
      <form method="post" onSubmit={(event) => void onSubmit(event)} noValidate>
        <label htmlFor="api-token">API token</label>
        <input
          id="api-token"
          name="api-token"
          type="password"
          autoComplete="off"
          spellCheck={false}
          required
          value={token}
          onChange={(event) => {
            setTokenInput(event.target.value)
          }}
          aria-describedby="api-token-help"
          aria-invalid={error ? true : undefined}
        />
        <p id="api-token-help" className="muted">
          Create one with <code>create-token</code> (see the README). It is kept in this tab only and removed when
          you sign out or close the tab.
        </p>
        <ErrorMessage message={error} />
        <button type="submit" disabled={busy}>
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
      </form>
    </main>
  )
}
