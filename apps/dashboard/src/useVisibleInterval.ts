import { useEffect, useRef } from 'react'

/**
 * Calls {@code callback} every {@code ms} while the tab is visible. The timer stops when the tab is hidden and
 * restarts (with one immediate call) when it becomes visible again.
 */
export function useVisibleInterval(callback: () => void, ms: number): void {
  const latest = useRef(callback)
  useEffect(() => {
    latest.current = callback
  }, [callback])

  useEffect(() => {
    let timer: ReturnType<typeof setInterval> | null = null
    const start = () => {
      if (timer === null) {
        timer = setInterval(() => {
          latest.current()
        }, ms)
      }
    }
    const stop = () => {
      if (timer !== null) {
        clearInterval(timer)
        timer = null
      }
    }
    const onVisibility = () => {
      if (document.visibilityState === 'visible') {
        latest.current()
        start()
      } else {
        stop()
      }
    }
    if (document.visibilityState === 'visible') {
      start()
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      stop()
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [ms])
}
