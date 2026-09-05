import React, { useState, useEffect } from 'react'
import DiscoverRoles from './components/DiscoverRoles'
import TailorResume from './components/TailorResume'
import StrategyBriefs from './components/StrategyBriefs'
import ExtractJD from './components/ExtractJD'
import Applications from './components/Applications'
import GoogleLogin from './components/GoogleLogin'
import './App.css'

// --- WP7 deep-link routing -------------------------------------------------
//
// There is no router library in this app. Two URLs are meaningful:
//   /discover/role/{id}   -- open the Discover tab with that role's detail
//                            modal open (the model hands the user this URL
//                            via `open_in_app`).
//   /tailor/run/{run_id}  -- open the Tailor tab pointed at that pipeline run
//                            (from `tailor_start`).
// Everything else is left alone -- this app owns exactly these two paths,
// never the whole location.
//
// Kept as small, pure, dependency-free functions so their behaviour can be
// exercised without a browser (see the report for what was and wasn't
// verified this way).

const DEEP_LINK_STORAGE_KEY = 'resumeAgent.pendingDeepLink'

export function parseDeepLink(pathname) {
  if (typeof pathname !== 'string') return null
  const roleMatch = pathname.match(/^\/discover\/role\/([^/]+)\/?$/)
  if (roleMatch) {
    const roleId = Number(roleMatch[1])
    if (!Number.isFinite(roleId)) return null
    return { type: 'role', roleId }
  }
  const runMatch = pathname.match(/^\/tailor\/run\/([^/]+)\/?$/)
  if (runMatch) {
    let runId
    try {
      runId = decodeURIComponent(runMatch[1])
    } catch {
      runId = runMatch[1]
    }
    if (!runId) return null
    return { type: 'tailor_run', runId }
  }
  return null
}

export function pathForDeepLink(link) {
  if (!link) return '/'
  if (link.type === 'role' && (link.roleId || link.roleId === 0)) return `/discover/role/${link.roleId}`
  if (link.type === 'tailor_run' && link.runId) return `/tailor/run/${encodeURIComponent(link.runId)}`
  return '/'
}

// Google sign-in is a full top-level redirect away to the backend and back
// (see GoogleLogin.handleLogin / api/routers/auth.py's callback), which lands
// back on the frontend's root path with no memory of where the user started.
// sessionStorage is the one thing that survives that round trip in the same
// tab, so a deep link opened while signed out still resolves to the right
// place once sign-in completes, instead of dumping the user on the default
// tab. Guarded because sessionStorage can throw (private browsing, disabled
// storage) and losing the destination is a much smaller failure than a crash.
function readPendingDeepLink() {
  const fromUrl = parseDeepLink(window.location.pathname)
  if (fromUrl) {
    try {
      sessionStorage.setItem(DEEP_LINK_STORAGE_KEY, JSON.stringify(fromUrl))
    } catch {
      // ignore -- worst case, a sign-in round trip loses the destination
    }
    return fromUrl
  }
  try {
    const stored = sessionStorage.getItem(DEEP_LINK_STORAGE_KEY)
    return stored ? JSON.parse(stored) : null
  } catch {
    return null
  }
}

function clearPendingDeepLink() {
  try {
    sessionStorage.removeItem(DEEP_LINK_STORAGE_KEY)
  } catch {
    // ignore
  }
}

function App() {
  const [activeTab, setActiveTab] = useState('tailor')
  const [isAuthenticated, setIsAuthenticated] = useState(false)
  const [discoverAvailable, setDiscoverAvailable] = useState(false)
  const [statusChecked, setStatusChecked] = useState(false)
  const [tailorDiscoverSeed, setTailorDiscoverSeed] = useState(null)
  const [tailorLoadBriefId, setTailorLoadBriefId] = useState(null)
  const [applicationsSearchSeed, setApplicationsSearchSeed] = useState('')
  const [strategiesSearchSeed, setStrategiesSearchSeed] = useState('')

  // Deep-link state. `pendingDeepLink` is what the URL (or a sign-in round
  // trip) asked for and hasn't been applied yet; `discoverInitialRoleId` and
  // `tailorRunStatus` are what's actually been handed to the tabs. Kept
  // separate from `discoverDetailRoleId` (below), which mirrors what
  // DiscoverRoles has *actually* got open, so the address bar always reflects
  // the screen rather than the request that produced it.
  const [pendingDeepLink, setPendingDeepLink] = useState(() => readPendingDeepLink())
  const [deepLinkNotice, setDeepLinkNotice] = useState(null)
  const [discoverInitialRoleId, setDiscoverInitialRoleId] = useState(null)
  const [discoverDetailRoleId, setDiscoverDetailRoleId] = useState(null)
  const [tailorRunStatus, setTailorRunStatus] = useState(null)

  const handleAuthChange = (authenticated) => {
    setIsAuthenticated(authenticated)
  }

  // Check auth status on mount
  useEffect(() => {
    const checkAuth = async () => {
      try {
        const [authResponse, discoverResponse] = await Promise.all([
          fetch('/api/auth/google/status', {
            credentials: 'include'
          }),
          fetch('/api/discover/status', {
            credentials: 'include'
          }).catch(() => null)
        ])
        const data = await authResponse.json()
        setIsAuthenticated(data.authenticated)

        if (discoverResponse && discoverResponse.ok) {
          const discoverData = await discoverResponse.json()
          const available = Boolean(discoverData.enabled && discoverData.configured)
          setDiscoverAvailable(available)
          if (!available) {
            setActiveTab((currentTab) => (currentTab === 'discover' ? 'tailor' : currentTab))
          }
        } else {
          setDiscoverAvailable(false)
        }
      } catch (error) {
        console.error('Error checking auth status:', error)
        setDiscoverAvailable(false)
      } finally {
        setStatusChecked(true)
      }
    }
    checkAuth()
  }, [])

  // Apply a pending deep link once we actually know whether the user is
  // signed in and whether Discover is reachable -- applying it earlier would
  // either bounce off the "sign in required" screen for a link that would
  // have resolved fine, or momentarily land on the wrong tab before the
  // `!available -> tailor` fallback (existing effect above) reverts it.
  //
  // A link that can't resolve is surfaced in `deepLinkNotice`, not just left
  // silent: an unauthenticated user simply waits here (the link stays
  // pending; sign-in re-runs this effect), but a role link with Discover
  // actually unavailable, or a tailor run that isn't this user's, gets a
  // message instead of quietly landing on the default tab.
  useEffect(() => {
    if (!pendingDeepLink || !statusChecked) return
    if (!isAuthenticated) return

    if (pendingDeepLink.type === 'role') {
      if (!discoverAvailable) {
        setDeepLinkNotice({
          message: 'This link opens a role in Discover, but Discover is not available on this account.',
        })
      } else {
        setActiveTab('discover')
        setDiscoverInitialRoleId(pendingDeepLink.roleId)
      }
      clearPendingDeepLink()
      setPendingDeepLink(null)
      return
    }

    if (pendingDeepLink.type === 'tailor_run') {
      // Only *request* the status here; the fetch itself lives in its own
      // effect below, keyed on the run id rather than on this one-shot
      // "apply the pending link" trigger. Doing the fetch inline here was
      // tried first and had a real bug: clearing `pendingDeepLink` in this
      // same effect invocation changes this effect's own dependency, so
      // React would tear down (cancel) the in-flight request on the very
      // next render, before it ever resolved.
      setActiveTab('tailor')
      setTailorRunStatus({ runId: pendingDeepLink.runId, loading: true })
      clearPendingDeepLink()
      setPendingDeepLink(null)
      return
    }

    // Unrecognised shape (e.g. corrupted sessionStorage) -- drop it rather
    // than looping on something that will never resolve.
    clearPendingDeepLink()
    setPendingDeepLink(null)
  }, [pendingDeepLink, statusChecked, isAuthenticated, discoverAvailable])

  // Fetches the run status whenever something has asked for one (the deep
  // link effect above sets `loading: true`; nothing else does). Keyed on the
  // run id and the loading flag, not on the whole `tailorRunStatus` object,
  // so the fetch resolving (which replaces that object) doesn't itself
  // retrigger a fetch.
  useEffect(() => {
    if (!tailorRunStatus?.loading || !tailorRunStatus.runId) return
    const { runId } = tailorRunStatus
    let cancelled = false
    fetch(`/api/discover/tailor-runs/${encodeURIComponent(runId)}`, { credentials: 'include' })
      .then(async (response) => {
        const payload = await response.json().catch(() => ({}))
        if (cancelled) return
        if (!response.ok) {
          setTailorRunStatus({ runId, error: payload.detail || 'This tailor run could not be found.' })
        } else {
          setTailorRunStatus({ runId, ...payload })
        }
      })
      .catch(() => {
        if (!cancelled) setTailorRunStatus({ runId, error: 'Could not reach the server for this tailor run.' })
      })
    return () => {
      cancelled = true
    }
  }, [tailorRunStatus?.loading, tailorRunStatus?.runId])

  // The address bar is the one thing this effect owns: it reflects what's
  // actually on screen (current tab, plus whichever role/run that tab is
  // showing), not the request that put it there. So closing the role modal,
  // or switching tabs by hand, updates the URL exactly as opening one from a
  // deep link does -- a reload or a copied link always goes back to the same
  // place. Only ever touches the two paths this app owns (see the header
  // comment); replaceState (not push) because none of this is meant to grow
  // browser history entries -- there is no back/forward story here.
  useEffect(() => {
    const ownedPath = /^\/(discover\/role|tailor\/run)\//.test(window.location.pathname)
    let nextPath = null
    if (activeTab === 'discover' && discoverDetailRoleId !== null && discoverDetailRoleId !== undefined) {
      nextPath = pathForDeepLink({ type: 'role', roleId: discoverDetailRoleId })
    } else if (activeTab === 'tailor' && tailorRunStatus?.runId) {
      nextPath = pathForDeepLink({ type: 'tailor_run', runId: tailorRunStatus.runId })
    } else if (ownedPath) {
      nextPath = '/'
    }
    if (nextPath && nextPath !== window.location.pathname) {
      window.history.replaceState(null, '', nextPath)
    }
  }, [activeTab, discoverDetailRoleId, tailorRunStatus])

  const goToTab = (tab) => {
    // Manually switching tabs abandons whatever deep-link view the previous
    // tab was showing -- otherwise returning to Tailor later would silently
    // resurrect a stale run-status banner from three tabs ago.
    if (tab !== 'tailor') setTailorRunStatus(null)
    if (tab !== 'discover') setDiscoverDetailRoleId(null)
    setDeepLinkNotice(null)
    setActiveTab(tab)
  }

  return (
    <div className="app">
      <header className="app-header">
        <div className="header-content">
          <div className="header-title">
            <h1>📄 Resume Agent</h1>
            <p>AI-powered resume tailoring and job application assistant</p>
          </div>
          <div className="header-auth">
            <GoogleLogin onAuthChange={handleAuthChange} />
          </div>
        </div>
      </header>

      <nav className="tabs">
        {discoverAvailable && (
          <button
            className={activeTab === 'discover' ? 'active' : ''}
            onClick={() => goToTab('discover')}
          >
            🔎 Discover
          </button>
        )}
        <button
          className={activeTab === 'tailor' ? 'active' : ''}
          onClick={() => goToTab('tailor')}
        >
          ✂️ Tailor Resume
        </button>
        <button
          className={activeTab === 'strategies' ? 'active' : ''}
          onClick={() => goToTab('strategies')}
        >
          🧭 Strategies
        </button>
        <button
          className={activeTab === 'extract' ? 'active' : ''}
          onClick={() => goToTab('extract')}
        >
          📄 Extract Job Description
        </button>
        <button
          className={activeTab === 'applications' ? 'active' : ''}
          onClick={() => goToTab('applications')}
        >
          📊 Applications
        </button>
      </nav>

      {deepLinkNotice && (
        <div className="discover-alert" role="alert">
          <span>{deepLinkNotice.message}</span>
          <button
            type="button"
            className="discover-alert-dismiss"
            onClick={() => setDeepLinkNotice(null)}
            aria-label="Dismiss"
          >
            ×
          </button>
        </div>
      )}

      <main className="main-content">
        {activeTab === 'tailor' && tailorRunStatus && (
          <div className="discover-alert" role="status">
            <span>
              {tailorRunStatus.loading && `Loading tailor run ${tailorRunStatus.runId}...`}
              {!tailorRunStatus.loading && tailorRunStatus.error && (
                <>Tailor run {tailorRunStatus.runId}: {tailorRunStatus.error}</>
              )}
              {!tailorRunStatus.loading && !tailorRunStatus.error && (
                <>
                  Tailor run {tailorRunStatus.runId} -- status: {tailorRunStatus.status}
                  {tailorRunStatus.current_step && `, step: ${tailorRunStatus.current_step}`}
                  {tailorRunStatus.awaiting_completion && ' (waiting on the session)'}
                </>
              )}
            </span>
            <button
              type="button"
              className="discover-alert-dismiss"
              onClick={() => setTailorRunStatus(null)}
              aria-label="Dismiss"
            >
              ×
            </button>
          </div>
        )}
        {discoverAvailable && activeTab === 'discover' && (
          <DiscoverRoles
            isAuthenticated={isAuthenticated}
            initialRoleId={discoverInitialRoleId}
            onConsumedInitialRole={() => setDiscoverInitialRoleId(null)}
            onDetailRoleChange={setDiscoverDetailRoleId}
            onOpenInTailor={(seed) => {
              setTailorDiscoverSeed(seed)
              goToTab('tailor')
            }}
          />
        )}
        {activeTab === 'tailor' && (
          <TailorResume
            loadBriefId={tailorLoadBriefId}
            onConsumedLoadBrief={() => setTailorLoadBriefId(null)}
            discoverSeed={tailorDiscoverSeed}
            onConsumedDiscoverSeed={() => setTailorDiscoverSeed(null)}
            onBrowseStrategies={(query) => {
              setStrategiesSearchSeed(query || '')
              goToTab('strategies')
            }}
            onViewApplications={(query) => {
              setApplicationsSearchSeed(query || '')
              goToTab('applications')
            }}
          />
        )}
        {activeTab === 'strategies' && (
          <StrategyBriefs
            initialSearchQuery={strategiesSearchSeed}
            onConsumedInitialSearch={() => setStrategiesSearchSeed('')}
            onOpenInTailor={(briefId) => {
              setTailorLoadBriefId(briefId)
              goToTab('tailor')
            }}
            onViewApplications={(query) => {
              setApplicationsSearchSeed(query || '')
              goToTab('applications')
            }}
          />
        )}
        {activeTab === 'extract' && <ExtractJD />}
        {activeTab === 'applications' && (
          <Applications
            initialSearchQuery={applicationsSearchSeed}
            onConsumedInitialSearch={() => setApplicationsSearchSeed('')}
            onOpenStrategyInTailor={(briefId) => {
              setTailorLoadBriefId(briefId)
              goToTab('tailor')
            }}
            onBrowseStrategies={(query) => {
              setStrategiesSearchSeed(query || '')
              goToTab('strategies')
            }}
          />
        )}
      </main>
    </div>
  )
}

export default App
