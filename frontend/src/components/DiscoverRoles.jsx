import React, { useEffect, useMemo, useState } from 'react'
import RoleDetailModal from './RoleDetailModal'
import './DiscoverRoles.css'

const ARCHETYPE_OPTIONS = [
  { value: 'software_engineering', label: 'Software / Product Engineering' },
  { value: 'platform_infrastructure', label: 'Platform / Infrastructure / SRE' },
  { value: 'data_ml_ai', label: 'Data / ML / AI Engineering' },
  { value: 'applied_ai_llmops', label: 'Applied AI / LLMOps / Agentic Systems' },
  { value: 'product_technical_product', label: 'Product / Technical Product' },
  { value: 'solutions_customer_engineering', label: 'Solutions / Customer / Sales Engineering' },
]

const INBOX_FILTERS = ['active', 'shortlisted', 'dismissed', 'all']
const MAX_VISIBLE_PILLS = 6
const DISMISS_REASONS = [
  'wrong role family',
  'wrong seniority',
  'wrong location or remote',
  'too frontend-heavy',
  'too managerial',
  'too customer-facing',
  'wrong domain',
  'tech mismatch',
  'company type not right',
  'duplicate or stale',
]

function archetypeLabel(value) {
  return ARCHETYPE_OPTIONS.find((option) => option.value === value)?.label || value || 'Unknown'
}

function titleCase(value) {
  const text = String(value || '').trim()
  return text ? text[0].toUpperCase() + text.slice(1) : ''
}

function pluralize(count, singular, plural) {
  return `${count} ${count === 1 ? singular : plural}`
}

// Only surface facts the posting actually carries; blank fields used to render
// as a run of "Unknown" / "unavailable" placeholders that read as broken data.
function metaItems(role) {
  const archetype = role.archetype ? archetypeLabel(role.archetype) : ''
  return [role.location, titleCase(role.remote_mode), role.posted_label, archetype, role.compensation, role.source_domain]
    .map((value) => String(value || '').trim())
    .filter((value) => value && value.toLowerCase() !== 'unknown' && !value.toLowerCase().endsWith('unavailable'))
}

function fitTone(score) {
  if (score === null || score === undefined) return 'unknown'
  if (score >= 7) return 'high'
  if (score >= 5) return 'medium'
  return 'low'
}

function DiscoverShell({ children }) {
  return (
    <div className="discover-page">
      <div className="discover-hero">
        <div className="discover-hero-copy">
          <h2>Discover Roles</h2>
          <p>Search broadly, review quickly, and only run strategy evaluation on roles you choose.</p>
        </div>
      </div>
      {children}
    </div>
  )
}

function EmptyState({ icon, title, children }) {
  return (
    <div className="discover-empty-card">
      <span className="discover-empty-icon" aria-hidden="true">
        {icon}
      </span>
      <strong>{title}</strong>
      <p>{children}</p>
    </div>
  )
}

function ResultsSkeleton() {
  return (
    <div className="discover-results-grid" aria-hidden="true">
      {[0, 1, 2, 3].map((key) => (
        <div key={key} className="discover-skeleton-card">
          <div className="discover-skeleton-line w-40" />
          <div className="discover-skeleton-line w-90" />
          <div className="discover-skeleton-line w-70" />
          <div className="discover-skeleton-line w-90" />
        </div>
      ))}
    </div>
  )
}

export default function DiscoverRoles({
  isAuthenticated,
  onOpenInTailor,
  initialRoleId,
  onConsumedInitialRole,
  onDetailRoleChange,
}) {
  const [status, setStatus] = useState({ enabled: false, configured: false, provider: 'none', reason: null })
  const [loadingStatus, setLoadingStatus] = useState(true)
  const [loadingInbox, setLoadingInbox] = useState(false)
  const [analytics, setAnalytics] = useState(null)
  const [error, setError] = useState('')
  const [roles, setRoles] = useState([])
  const [inboxFilter, setInboxFilter] = useState('active')
  const [inboxSearch, setInboxSearch] = useState('')
  const [pendingRoleId, setPendingRoleId] = useState(null)
  const [inboxSort, setInboxSort] = useState('default')
  const [evaluatedOnly, setEvaluatedOnly] = useState(false)
  const [detailRoleId, setDetailRoleId] = useState(null)
  const [dismissingRoleId, setDismissingRoleId] = useState(null)
  const [dismissReasons, setDismissReasons] = useState([])
  const [dismissComment, setDismissComment] = useState('')

  const filterIsActive = useMemo(
    () => inboxFilter !== 'active' || inboxSearch.trim().length > 0 || evaluatedOnly || inboxSort !== 'default',
    [inboxFilter, inboxSearch, evaluatedOnly, inboxSort]
  )

  useEffect(() => {
    let cancelled = false
    const loadStatus = async () => {
      setLoadingStatus(true)
      try {
        const response = await fetch('/api/discover/status', { credentials: 'include' })
        const data = await response.json()
        if (!cancelled) setStatus(data)
      } catch (err) {
        if (!cancelled)
          setStatus({ enabled: false, configured: false, provider: 'none', reason: 'Failed to load discovery status.' })
      } finally {
        if (!cancelled) setLoadingStatus(false)
      }
    }
    loadStatus()
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    if (!isAuthenticated || !status.configured) return
    loadInbox(inboxFilter, inboxSearch)
  }, [isAuthenticated, status.configured]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!isAuthenticated || !status.configured) return
    let cancelled = false
    const loadDiscoveryMeta = async () => {
      try {
        const analyticsRes = await fetch('/api/discover/analytics', { credentials: 'include' })
        const analyticsPayload = await analyticsRes.json().catch(() => ({}))
        if (cancelled) return
        setAnalytics(analyticsPayload || null)
      } catch (err) {
        if (!cancelled) setError('Failed to load discovery analytics')
      }
    }
    loadDiscoveryMeta()
    return () => {
      cancelled = true
    }
  }, [isAuthenticated, status.configured])

  // Deep-link support (WP7): `/discover/role/{id}` hands this component a
  // role id from the URL instead of a click. Applied once discovery is known
  // to be reachable and the user is signed in -- before either is true this
  // simply waits (it re-runs whenever those flip), so a link opened while
  // signed out still lands on the right role once sign-in completes, rather
  // than being silently dropped. `onConsumedInitialRole` clears the seed in
  // the parent so a later render with the same prop value (e.g. the parent
  // re-rendering for an unrelated reason) does not reopen a modal the user
  // has since closed.
  useEffect(() => {
    if (initialRoleId === null || initialRoleId === undefined) return
    if (!isAuthenticated || !status.configured) return
    setDetailRoleId(initialRoleId)
    if (typeof onConsumedInitialRole === 'function') onConsumedInitialRole()
  }, [initialRoleId, isAuthenticated, status.configured]) // eslint-disable-line react-hooks/exhaustive-deps

  // Mirror which role's detail modal is open (or that none is) up to the
  // parent so the address bar can reflect it -- opened by click or by deep
  // link, closed either way. The App-level router is the only thing that
  // touches `window.location`; this component stays unaware of the URL.
  useEffect(() => {
    if (typeof onDetailRoleChange === 'function') onDetailRoleChange(detailRoleId)
  }, [detailRoleId]) // eslint-disable-line react-hooks/exhaustive-deps

  const loadInbox = async (
    state = inboxFilter,
    search = inboxSearch,
    sort = inboxSort,
    onlyEvaluated = evaluatedOnly
  ) => {
    setLoadingInbox(true)
    try {
      const params = new URLSearchParams({
        inbox_state: state,
        limit: '100', // API caps at 100; the catalog now yields well over 50
      })
      if (search.trim()) params.set('search', search.trim())
      if (sort !== 'default') params.set('sort', sort)
      if (onlyEvaluated) params.set('evaluated_only', 'true')
      const response = await fetch(`/api/discover/roles?${params.toString()}`, { credentials: 'include' })
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}))
        throw new Error(payload.detail || 'Failed to load discover inbox')
      }
      const payload = await response.json()
      setRoles(payload.roles || [])
      setError('')
    } catch (err) {
      setError(err.message)
    } finally {
      setLoadingInbox(false)
    }
  }

  const refreshInbox = async (state = inboxFilter, search = inboxSearch) => {
    await loadInbox(state, search, inboxSort, evaluatedOnly)
  }

  const refreshDiscoveryMeta = async () => {
    const analyticsRes = await fetch('/api/discover/analytics', { credentials: 'include' })
    const analyticsPayload = await analyticsRes.json().catch(() => ({}))
    setAnalytics(analyticsPayload || null)
  }

  // Card actions run from onClick handlers, so failures have to land in the
  // error banner rather than an unhandled rejection in the console.
  const runRoleAction = async (roleId, action) => {
    if (pendingRoleId) return
    setPendingRoleId(roleId)
    setError('')
    try {
      await action()
    } catch (err) {
      setError(err.message)
    } finally {
      setPendingRoleId(null)
    }
  }

  const postRoleAction = async (roleId, path, body, failureMessage) => {
    const response = await fetch(`/api/discover/roles/${roleId}/${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'include',
      body: JSON.stringify(body || {}),
    })
    const payload = await response.json().catch(() => ({}))
    if (!response.ok) {
      throw new Error(payload.detail || failureMessage)
    }
    return payload
  }

  const handleShortlist = (roleId) =>
    runRoleAction(roleId, async () => {
      await postRoleAction(roleId, 'shortlist', {}, 'Failed to shortlist role')
      await refreshInbox()
      await refreshDiscoveryMeta()
    })

  const handleDismiss = (roleId) =>
    runRoleAction(roleId, async () => {
      await postRoleAction(
        roleId,
        'dismiss',
        { reasons: dismissReasons, comment: dismissComment || null },
        'Failed to save feedback',
      )
      setDismissingRoleId(null)
      setDismissReasons([])
      setDismissComment('')
      await refreshInbox()
      await refreshDiscoveryMeta()
    })

  const handleRestore = (roleId) =>
    runRoleAction(roleId, async () => {
      await postRoleAction(roleId, 'restore', {}, 'Failed to restore role')
      await refreshInbox()
      await refreshDiscoveryMeta()
    })

  const handleOpenInTailor = (roleId) =>
    runRoleAction(roleId, async () => {
      const payload = await postRoleAction(roleId, 'open-in-tailor', {}, 'Failed to open role in Tailor')
      setDetailRoleId(null)
      if (typeof onOpenInTailor === 'function') {
        onOpenInTailor(payload.discover_seed)
      }
    })

  const resetInboxFilters = async () => {
    setInboxFilter('active')
    setInboxSearch('')
    setInboxSort('default')
    setEvaluatedOnly(false)
    await loadInbox('active', '', 'default', false)
  }

  const safely = (action) => async (...args) => {
    try {
      await action(...args)
    } catch (err) {
      setError(err.message)
    }
  }

  if (!isAuthenticated) {
    return (
      <DiscoverShell>
        <EmptyState icon="🔐" title="Sign in required">
          Discover requires an authenticated local user. Sign in with Google to review your role inbox.
        </EmptyState>
      </DiscoverShell>
    )
  }

  if (loadingStatus) {
    return (
      <DiscoverShell>
        <div className="discover-panel">
          <div className="discover-skeleton-line w-40" />
          <div className="discover-skeleton-line w-70" />
        </div>
      </DiscoverShell>
    )
  }

  if (!status.configured) {
    return (
      <DiscoverShell>
        <EmptyState icon="🧭" title="Discover is unavailable">
          {status.reason || 'Discover search is not configured on this instance.'}
        </EmptyState>
      </DiscoverShell>
    )
  }

  return (
    <div className="discover-page">
      <div className="discover-hero">
        <div className="discover-hero-copy">
          <h2>Discover Roles</h2>
          <p>Search broadly, review quickly, and only run strategy evaluation on roles you choose.</p>
        </div>
        <div className="discover-hero-badges">
          <span className="discover-status-badge">
            <span className="discover-status-dot" aria-hidden="true" />
            {status.provider && status.provider !== 'none' ? `${status.provider} connected` : 'Discovery ready'}
          </span>
        </div>
      </div>

      {error && (
        <div className="discover-alert" role="alert">
          <span>{error}</span>
          <button type="button" className="discover-alert-dismiss" onClick={() => setError('')} aria-label="Dismiss error">
            ×
          </button>
        </div>
      )}

      <div className="discover-content-grid">
        <div className="discover-main-column">
          <div className="discover-toolbar">
            <div className="discover-filter-tabs" role="group" aria-label="Inbox filter">
              {INBOX_FILTERS.map((value) => (
                <button
                  key={value}
                  type="button"
                  aria-pressed={inboxFilter === value}
                  className={inboxFilter === value ? 'discover-filter-tab active' : 'discover-filter-tab'}
                  onClick={async () => {
                    setInboxFilter(value)
                    await loadInbox(value, inboxSearch)
                  }}
                >
                  {titleCase(value)}
                </button>
              ))}
            </div>
            <div className="discover-toolbar-controls">
              <label className="discover-sort-control">
                <span>Sort</span>
                <select
                  value={inboxSort}
                  onChange={async (event) => {
                    const value = event.target.value
                    setInboxSort(value)
                    await loadInbox(inboxFilter, inboxSearch, value, evaluatedOnly)
                  }}
                >
                  <option value="default">Best match</option>
                  <option value="fit">Fit score</option>
                </select>
              </label>
              <label className="discover-checkbox-label">
                <input
                  type="checkbox"
                  checked={evaluatedOnly}
                  onChange={async (event) => {
                    const checked = event.target.checked
                    setEvaluatedOnly(checked)
                    await loadInbox(inboxFilter, inboxSearch, inboxSort, checked)
                  }}
                />
                Evaluated only
              </label>
            </div>
            <div className="discover-search-field">
              <span className="discover-search-icon" aria-hidden="true">
                🔍
              </span>
              <input
                className="discover-search-input"
                type="search"
                value={inboxSearch}
                aria-label="Search the role inbox"
                onChange={(event) => setInboxSearch(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') loadInbox(inboxFilter, inboxSearch)
                }}
                placeholder="Search inbox…"
              />
              {inboxSearch && (
                <button
                  type="button"
                  className="discover-search-clear"
                  aria-label="Clear inbox search"
                  onClick={() => {
                    setInboxSearch('')
                    loadInbox(inboxFilter, '')
                  }}
                >
                  ×
                </button>
              )}
            </div>
          </div>

          {filterIsActive && !loadingInbox && (
            <div className="discover-filter-banner">
              <span>
                Showing <strong>{titleCase(inboxFilter)}</strong>
                {inboxSearch.trim() ? ` matching “${inboxSearch.trim()}”` : ''} — {pluralize(roles.length, 'role', 'roles')}.
              </span>
              <button type="button" className="discover-secondary-button discover-button-sm" onClick={resetInboxFilters}>
                Reset view
              </button>
            </div>
          )}

          {loadingInbox ? (
            <ResultsSkeleton />
          ) : roles.length === 0 ? (
            <EmptyState icon="📭" title="No roles in this view yet">
              Ask your assistant to run a discovery search, or switch filters to see roles you have already triaged.
            </EmptyState>
          ) : (
            <div className="discover-results-grid">
              {roles.map((role) => {
                const matched = role.matched_filters || []
                const blockers = role.possible_blockers || []
                const pills = [
                  ...matched.map((item) => ({ key: `match-${item}`, label: item, kind: 'match' })),
                  ...blockers.map((item) => ({ key: `block-${item}`, label: item, kind: 'blocker' })),
                ]
                const visiblePills = pills.slice(0, MAX_VISIBLE_PILLS)
                const hiddenPillCount = pills.length - visiblePills.length
                const isShortlisted = role.inbox_state === 'shortlisted'
                const isDismissed = role.inbox_state === 'dismissed'
                const isPending = pendingRoleId === role.id

                return (
                  <article key={role.id} className={isDismissed ? 'discover-role-card is-dismissed' : 'discover-role-card'}>
                    <div className="discover-role-header">
                      <div className="discover-role-heading">
                        <div className="discover-role-company">{role.company || 'Unknown company'}</div>
                        <button
                          type="button"
                          className="discover-role-title discover-role-title-button"
                          onClick={() => setDetailRoleId(role.id)}
                        >
                          {role.job_title}
                        </button>
                      </div>
                      <div className="discover-role-header-right">
                        {role.fit_score !== null && role.fit_score !== undefined && (
                          <span className={`discover-fit-badge tone-${fitTone(role.fit_score)}`}>
                            Fit {role.fit_score}/10
                          </span>
                        )}
                        {isShortlisted && <span className="discover-state-badge shortlisted">Shortlisted</span>}
                        {isDismissed && <span className="discover-state-badge dismissed">Dismissed</span>}
                      </div>
                    </div>

                    <div className="discover-role-meta">
                      {/* Index-keyed: a role can legitimately repeat a value here
                          (location "Remote" alongside remote_mode "Remote"). */}
                      {metaItems(role).map((item, index) => (
                        <span key={`${role.id}-meta-${index}-${item}`} className="discover-meta-item">
                          {item}
                        </span>
                      ))}
                      {Number(role.extraction_confidence || 0) < 0.6 && (
                        <span className="discover-confidence-badge">Low confidence</span>
                      )}
                    </div>

                    <p className="discover-role-summary">{role.short_tldr || 'No summary available yet.'}</p>

                    {pills.length > 0 && (
                      <div className="discover-pill-groups">
                        {visiblePills.map((pill) => (
                          <span key={`${role.id}-${pill.key}`} className={`discover-pill ${pill.kind}`}>
                            {pill.label}
                          </span>
                        ))}
                        {hiddenPillCount > 0 && <span className="discover-pill more">+{hiddenPillCount} more</span>}
                      </div>
                    )}

                    <div className="discover-card-actions">
                      <div className="discover-action-group">
                        <button
                          type="button"
                          className="discover-primary-button discover-button-sm"
                          disabled={isPending}
                          onClick={() => setDetailRoleId(role.id)}
                        >
                          View job
                        </button>
                        <button
                          type="button"
                          className="discover-secondary-button discover-button-sm"
                          disabled={isPending}
                          onClick={() => handleOpenInTailor(role.id)}
                        >
                          Open in Tailor
                        </button>
                        <a
                          href={role.apply_url || role.canonical_url}
                          target="_blank"
                          rel="noreferrer"
                          className="discover-link-button discover-button-sm"
                        >
                          Posting ↗
                        </a>
                      </div>
                      <div className="discover-action-group">
                        {isShortlisted ? (
                          <button
                            type="button"
                            className="discover-secondary-button discover-button-sm is-active"
                            disabled={isPending}
                            onClick={() => handleRestore(role.id)}
                          >
                            ★ Shortlisted
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="discover-secondary-button discover-button-sm"
                            disabled={isPending}
                            onClick={() => handleShortlist(role.id)}
                          >
                            ☆ Shortlist
                          </button>
                        )}
                        {isDismissed ? (
                          <button
                            type="button"
                            className="discover-secondary-button discover-button-sm"
                            disabled={isPending}
                            onClick={() => handleRestore(role.id)}
                          >
                            Restore
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="discover-secondary-button discover-button-sm"
                            disabled={isPending}
                            aria-expanded={dismissingRoleId === role.id}
                            onClick={() => {
                              setDismissingRoleId(dismissingRoleId === role.id ? null : role.id)
                              setDismissReasons([])
                              setDismissComment('')
                            }}
                          >
                            Not relevant
                          </button>
                        )}
                      </div>
                    </div>

                    {dismissingRoleId === role.id && (
                      <div className="discover-dismiss-form">
                        <span className="discover-label">Why is this not a fit?</span>
                        <div className="discover-chip-row">
                          {DISMISS_REASONS.map((reason) => {
                            const selected = dismissReasons.includes(reason)
                            return (
                              <button
                                key={reason}
                                type="button"
                                aria-pressed={selected}
                                className={selected ? 'discover-chip active' : 'discover-chip'}
                                onClick={() => {
                                  setDismissReasons((prev) =>
                                    prev.includes(reason) ? prev.filter((item) => item !== reason) : [...prev, reason],
                                  )
                                }}
                              >
                                {reason}
                              </button>
                            )
                          })}
                        </div>
                        <textarea
                          className="discover-textarea"
                          value={dismissComment}
                          onChange={(event) => setDismissComment(event.target.value)}
                          placeholder="Optional comment"
                        />
                        <div className="discover-dismiss-actions">
                          <button
                            type="button"
                            className="discover-primary-button discover-button-sm"
                            disabled={isPending}
                            onClick={() => handleDismiss(role.id)}
                          >
                            Save feedback
                          </button>
                          <button
                            type="button"
                            className="discover-secondary-button discover-button-sm"
                            onClick={() => setDismissingRoleId(null)}
                          >
                            Cancel
                          </button>
                        </div>
                      </div>
                    )}
                  </article>
                )
              })}
            </div>
          )}
        </div>

        <aside className="discover-rail">
          <section className="discover-panel">
            <div className="discover-panel-head">
              <div>
                <h3 className="discover-panel-title">Discovery analytics</h3>
                <p className="discover-panel-subtitle">How discovered roles move through your funnel.</p>
              </div>
            </div>

            {analytics ? (
              <div className="discover-analytics-grid">
                <div className="discover-analytics-stat">
                  <span>{analytics.funnel?.discovered_roles || 0}</span>
                  <small>Discovered</small>
                </div>
                <div className="discover-analytics-stat">
                  <span>{analytics.funnel?.shortlisted_roles || 0}</span>
                  <small>Shortlisted</small>
                </div>
                <div className="discover-analytics-stat">
                  <span>{analytics.funnel?.opened_in_tailor_roles || 0}</span>
                  <small>In Tailor</small>
                </div>
                <div className="discover-analytics-stat">
                  <span>{analytics.funnel?.strategy_linked_roles || 0}</span>
                  <small>Strategies</small>
                </div>
                <div className="discover-analytics-stat">
                  <span>{analytics.funnel?.application_linked_roles || 0}</span>
                  <small>Applications</small>
                </div>
                <div className="discover-analytics-stat">
                  <span>{analytics.restore_rate_percent || 0}%</span>
                  <small>Restore rate</small>
                </div>
              </div>
            ) : (
              <p className="discover-muted-copy">No analytics yet.</p>
            )}

            {analytics?.reason_counts?.length > 0 && (
              <div className="discover-analytics-list">
                <span className="discover-label">Top dismiss reasons</span>
                {analytics.reason_counts.slice(0, 5).map((item) => (
                  <div key={item.reason} className="discover-analytics-row">
                    <span>{item.reason}</span>
                    <span>{item.count}</span>
                  </div>
                ))}
              </div>
            )}
          </section>
        </aside>
      </div>

      {detailRoleId !== null && (
        <RoleDetailModal
          roleId={detailRoleId}
          archetypeLabel={archetypeLabel}
          onClose={() => setDetailRoleId(null)}
          onShortlist={handleShortlist}
          onDismiss={handleDismiss}
          onRestore={handleRestore}
          onOpenInTailor={handleOpenInTailor}
          onRoleChanged={async () => {
            await refreshInbox()
            await refreshDiscoveryMeta()
          }}
        />
      )}
    </div>
  )
}
