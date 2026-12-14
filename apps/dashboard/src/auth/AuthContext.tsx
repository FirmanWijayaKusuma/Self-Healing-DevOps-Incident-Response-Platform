import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { ApiError, api, describeError, onUnauthorized } from '../api/client'
import type { Me } from '../api/types'
import { clearToken, getToken, setToken } from './tokenStore'

type SessionState =
  | { status: 'checking' }
  | { status: 'signed-out'; notice: string | null }
  | { status: 'signed-in'; me: Me }

interface AuthValue {
  session: SessionState
  /** Checks the token with GET /api/v1/me and stores it only if it is valid. Resolves to an error message. */
  login: (token: string) => Promise<string | null>
  logout: () => void
}

const AuthContext = createContext<AuthValue | null>(null)

export const SESSION_EXPIRED = 'Your session ended: the token is invalid, expired or revoked. Sign in again.'

export function AuthProvider({ children }: { children: ReactNode }) {
  const [session, setSession] = useState<SessionState>(() =>
    getToken() ? { status: 'checking' } : { status: 'signed-out', notice: null },
  )

  // Any 401 anywhere: drop the token and go back to the login page.
  useEffect(
    () =>
      onUnauthorized(() => {
        clearToken()
        setSession({ status: 'signed-out', notice: SESSION_EXPIRED })
      }),
    [],
  )

  // A token from earlier in this tab (sessionStorage): check it once.
  useEffect(() => {
    if (session.status !== 'checking') {
      return
    }
    let active = true
    api
      .me()
      .then((me) => {
        if (active) setSession({ status: 'signed-in', me })
      })
      .catch((error: unknown) => {
        if (!active) return
        clearToken()
        setSession({
          status: 'signed-out',
          notice: error instanceof ApiError && error.status === 401 ? SESSION_EXPIRED : describeError(error),
        })
      })
    return () => {
      active = false
    }
  }, [session.status])

  const login = useCallback(async (candidate: string): Promise<string | null> => {
    const token = candidate.trim()
    if (!token) {
      return 'Enter your API token.'
    }
    try {
      const me = await api.me(token)
      setToken(token)
      setSession({ status: 'signed-in', me })
      return null
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        return 'This token is not valid. Check it, or create a new one with create-token.'
      }
      return describeError(error)
    }
  }, [])

  const logout = useCallback(() => {
    clearToken()
    setSession({ status: 'signed-out', notice: 'You are signed out.' })
  }, [])

  const value = useMemo(() => ({ session, login, logout }), [session, login, logout])
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth(): AuthValue {
  const value = useContext(AuthContext)
  if (!value) {
    throw new Error('useAuth must be used inside <AuthProvider>')
  }
  return value
}

/** The signed-in user; only for components rendered behind the login. */
export function useMe(): Me {
  const { session } = useAuth()
  if (session.status !== 'signed-in') {
    throw new Error('useMe needs a signed-in session')
  }
  return session.me
}

export function canDecide(me: Me): boolean {
  return me.role === 'APPROVER' || me.role === 'ADMIN'
}
