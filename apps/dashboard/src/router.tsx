// A minimal history-API router: three pages do not need a routing library. nginx serves index.html for every
// path (SPA fallback), so deep links work.

import { useEffect, useState, type MouseEvent, type ReactNode } from 'react'

export type Route =
  | { page: 'incidents' }
  | { page: 'incident'; id: string }
  | { page: 'ai-usage' }
  | { page: 'not-found' }

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const NAVIGATE = 'dashboard:navigate'

export function parseRoute(pathname: string): Route {
  if (pathname === '/' || pathname === '/incidents') {
    return { page: 'incidents' }
  }
  if (pathname === '/ai-usage') {
    return { page: 'ai-usage' }
  }
  const match = /^\/incidents\/([^/]+)$/.exec(pathname)
  if (match?.[1] && UUID.test(match[1])) {
    return { page: 'incident', id: match[1].toLowerCase() }
  }
  return { page: 'not-found' }
}

export function navigate(path: string): void {
  window.history.pushState(null, '', path)
  window.dispatchEvent(new Event(NAVIGATE))
}

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseRoute(window.location.pathname))
  useEffect(() => {
    const update = () => {
      setRoute(parseRoute(window.location.pathname))
    }
    window.addEventListener('popstate', update)
    window.addEventListener(NAVIGATE, update)
    return () => {
      window.removeEventListener('popstate', update)
      window.removeEventListener(NAVIGATE, update)
    }
  }, [])
  return route
}

export function Link({ to, children, className }: { to: string; children: ReactNode; className?: string }) {
  const onClick = (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return
    }
    event.preventDefault()
    navigate(to)
  }
  return (
    <a href={to} onClick={onClick} className={className}>
      {children}
    </a>
  )
}
