import { AuthProvider, useAuth } from './auth/AuthContext'
import { Loading } from './components/ui'
import { AiUsagePage } from './pages/AiUsagePage'
import { IncidentDetailPage } from './pages/IncidentDetailPage'
import { IncidentListPage } from './pages/IncidentListPage'
import { LoginPage } from './pages/LoginPage'
import { Link, useRoute, type Route } from './router'

function Page({ route }: { route: Route }) {
  switch (route.page) {
    case 'incidents':
      return <IncidentListPage />
    case 'incident':
      return <IncidentDetailPage key={route.id} id={route.id} />
    case 'ai-usage':
      return <AiUsagePage />
    case 'not-found':
      return (
        <section>
          <h1>Page not found</h1>
          <p>
            <Link to="/">Back to the incidents</Link>
          </p>
        </section>
      )
  }
}

function Shell() {
  const { session, logout } = useAuth()
  const route = useRoute()

  if (session.status === 'checking') {
    return (
      <main className="login" id="main">
        <Loading label="Checking your session…" />
      </main>
    )
  }
  if (session.status === 'signed-out') {
    return <LoginPage notice={session.notice} />
  }
  return (
    <>
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <header className="topbar">
        <nav aria-label="Main">
          <Link to="/" className="brand">
            Incident Dashboard
          </Link>
          <Link to="/">Incidents</Link>
          <Link to="/ai-usage">AI cost</Link>
        </nav>
        <div className="user">
          <span>
            {session.me.username} <span className="muted">({session.me.role})</span>
          </span>
          <button type="button" className="secondary" onClick={logout}>
            Sign out
          </button>
        </div>
      </header>
      <main id="main" tabIndex={-1}>
        <Page route={route} />
      </main>
    </>
  )
}

export function App() {
  return (
    <AuthProvider>
      <Shell />
    </AuthProvider>
  )
}
