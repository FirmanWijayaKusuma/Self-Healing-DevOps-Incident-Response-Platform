import '@testing-library/jest-dom/vitest'
import { cleanup, configure } from '@testing-library/react'
import { afterAll, afterEach, beforeAll } from 'vitest'
import { requestUrls, server } from './server'

// findBy* and waitFor give up after 1 s by default. The first render of a test file takes longer than that on a busy
// machine (1.3 to 1.4 s measured), which made tests fail at random. A passing test does not get slower.
configure({ asyncUtilTimeout: 5000 })

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  cleanup()
  server.resetHandlers()
  requestUrls.length = 0
  window.sessionStorage.clear()
  window.localStorage.clear()
  window.history.replaceState(null, '', '/')
})

afterAll(() => {
  server.close()
})
