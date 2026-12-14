// The API token is kept in sessionStorage only: it is gone when the tab closes, it is never put in a URL, in
// localStorage, in a cookie or in a log message.

const KEY = 'incident-dashboard.api-token'

export function getToken(): string | null {
  return window.sessionStorage.getItem(KEY)
}

export function setToken(token: string): void {
  window.sessionStorage.setItem(KEY, token)
}

export function clearToken(): void {
  window.sessionStorage.removeItem(KEY)
}
