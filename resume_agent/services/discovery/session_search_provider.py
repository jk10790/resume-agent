"""A `SearchProvider` whose hits come from the session, never from a search of
its own.

The server has no web search: an MCP server cannot call the host's
`WebSearch`, and Claude Code does not implement MCP sampling that would let the
server borrow the session's model or tools either (see "Decisions already
made" in docs/northstar_implementation_plan.md and §4 of
docs/northstar_agentic_discovery.md). So Tier C search is a division of
labour -- the session searches, using its own tools, and hands this server
whatever URLs it found. `SessionSearchProvider` is the seam that division of
labour plugs into: it implements the existing `SearchProvider` Protocol
(`search_provider.py`) so any code written against that Protocol keeps
working, but `search()` here replays hits the caller already supplied via
`set_hits` / `add_hit` rather than reaching out to the network.

This class is intentionally NOT wired into `DiscoverRolesService`'s provider
selection. `_build_provider` in `discover_roles_service.py` (a file WP4 does
not own) chooses a provider from `settings.discover_provider`; adding a
`session_search` branch there is a decision for whoever owns that selection
logic. Import and use this class directly wherever a caller already has
session-supplied hits and needs something shaped like a `SearchProvider` --
for example a future `company_add` / `discover_web_research` MCP tool that
receives URLs from the session and wants to run them through the same search
seam the firecrawl-backed provider uses.
"""

from __future__ import annotations

from typing import Optional

from .search_provider import SearchHit


class SessionSearchProvider:
    name = "session_search"

    def __init__(self, hits: Optional[list[SearchHit]] = None):
        self._hits: list[SearchHit] = list(hits or [])

    def set_hits(self, hits: list[SearchHit]) -> None:
        """Replace the held hits.

        Called once per session turn with whatever the session's own search
        tool returned for that turn's query -- this class never fetches
        anything itself, it only ever holds what it was given.
        """
        self._hits = list(hits)

    def add_hit(self, hit: SearchHit) -> None:
        self._hits.append(hit)

    def clear(self) -> None:
        self._hits = []

    def search(self, query: str, max_results: int) -> list[SearchHit]:
        """Return up to `max_results` of the held hits.

        No network call happens here, ever -- there is nothing for this class
        to search. `query` is accepted to satisfy the `SearchProvider`
        Protocol and, when hits from more than one session query have
        accumulated, is used only as a substring filter over title/snippet/url
        so a caller can narrow to the batch relevant to its own query. An
        empty query, or one that matches nothing, returns the held hits
        unfiltered rather than an empty list -- the session already did the
        judgment of what to search for; this class should not silently drop
        results because a filter heuristic missed.
        """
        if not query or not query.strip():
            candidates = list(self._hits)
        else:
            needle = query.strip().lower()
            filtered = [
                hit
                for hit in self._hits
                if needle in str(hit.get("title") or "").lower()
                or needle in str(hit.get("snippet") or "").lower()
                or needle in str(hit.get("url") or "").lower()
            ]
            candidates = filtered if filtered else list(self._hits)
        return candidates[: max(0, max_results)]
