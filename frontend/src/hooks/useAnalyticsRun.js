import { useCallback, useEffect, useRef, useState } from 'react'
import { getRunStatus, startRun } from '../api/analytics.js'

const POLL_MS = 1500

/**
 * Lifecycle of one analysis run, shared by the Analytics and Protik pages:
 * start -> (poll) -> COMPLETED | FAILED.
 *
 * The button locks on the click itself, not on the server's answer: in
 * sync mode the POST only returns when the whole analysis is finished.
 *
 * onCompleted() always runs in its latest version, so a run that ends after
 * the owner switched period reloads the period now on screen.
 */
export default function useAnalyticsRun({ onCompleted, onError, busyMessage }) {
  const [run, setRun] = useState(null) // null | { id, status, reason }
  const timerRef = useRef(null)
  const aliveRef = useRef(true)
  const busyRef = useRef(false)
  const latest = useRef({})
  latest.current = { onCompleted, onError, busyMessage }

  useEffect(() => {
    aliveRef.current = true
    return () => {
      aliveRef.current = false
      clearTimeout(timerRef.current)
    }
  }, [])

  const settle = useCallback((next) => {
    busyRef.current = false
    setRun(next)
    if (next?.status === 'COMPLETED') latest.current.onCompleted?.()
  }, [])

  const poll = useCallback((id) => {
    // Re-armed only after each answer, so slow answers never pile up.
    timerRef.current = setTimeout(async () => {
      try {
        const s = await getRunStatus(id)
        if (!aliveRef.current) return
        const next = { id, status: s.status, reason: s.failure_reason }
        if (s.status === 'COMPLETED' || s.status === 'FAILED') {
          settle(next)
          return
        }
        setRun(next)
      } catch (e) {
        if (!aliveRef.current) return
        if (e.status === 404) {
          settle({ id, status: 'FAILED', reason: 'Run not found' })
          return
        }
        // Transient network error: keep polling.
      }
      poll(id)
    }, POLL_MS)
  }, [settle])

  const start = useCallback(async (period) => {
    if (busyRef.current) return
    busyRef.current = true
    setRun({ id: null, status: 'RUNNING' })
    try {
      const res = await startRun(period)
      if (!aliveRef.current) return
      if (res.status === 'COMPLETED') {
        settle({ id: res.run_id, status: 'COMPLETED' })
      } else {
        setRun({ id: res.run_id, status: res.status || 'QUEUED' })
        poll(res.run_id)
      }
    } catch (e) {
      if (!aliveRef.current) return
      settle(null)
      latest.current.onError?.(e.status === 409 ? latest.current.busyMessage : e.message)
    }
  }, [poll, settle])

  const dismiss = useCallback(() => setRun(null), [])
  const running = run?.status === 'QUEUED' || run?.status === 'RUNNING'
  return { run, running, start, dismiss }
}
