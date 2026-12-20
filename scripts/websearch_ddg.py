"""
websearch_ddg.py -- DuckDuckGo backend for the `scan_method: websearch`
sweeps, replacing Brave's now-metered free tier.

Why the search runs in Python while the FILTERING stays in
board-scanners/providers/websearch.mjs: that module already holds a lot
of hard-won logic -- blocked-domain lists, job-URL recognition,
direct-vs-listicle title checks, company extraction from a URL, provider
promotion via _recognition.mjs -- and duplicating any of it in a second
language is how the two drift apart. So Python does the part Node cannot
do reliably, and hands the raw results back for the existing filter to
judge.

Node cannot do it reliably: DuckDuckGo's HTML endpoint answers a plain
fetch with HTTP 202 and an empty challenge page after the first request
or two (measured 2026-08-21 -- one query returned 47 links, every
subsequent one returned 0, with and without pacing). The `ddgs` library
performs the token handshake those endpoints expect, and returned 10
results for each of three consecutive queries in 2.5-7s.

Brave still wins when BRAVE_API_KEY is set: it is a real search API with
structured results, and an existing key should not be thrown away. This
is the no-key path, which is now the default one.
"""

import json
import logging
import os
import sys
import urllib.parse
import urllib.request

# Sweeps run sequentially through scan_ats.py's own loop, so this is a
# per-call cap rather than a global budget.
DEFAULT_MAX_RESULTS = 20

# ddgs tries its enabled engines in a random order (ddgs 9.15: brave,
# duckduckgo, mojeek, startpage, yahoo, wikipedia, grokipedia; its google,
# yandex and bing engines ship disabled), and some draws hand back relative
# "/go/v1/..." redirect stubs instead of real URLs, which websearch.mjs's
# `new URL()` dropped without a word: a sweep that "found 20 links" yielded
# nothing. So stubs are filtered here, and a query with nothing usable gets
# one more draw. Measured 2026-12-16 on 14 live queries (10 sweeps, 4
# company-site lookups): one draw found usable links for 7 and 9 of them on
# two runs; the two runs together covered 12.
DRAWS = 2

# Optional self-hosted metasearch backend. Set in the profile's .env to a
# search endpoint that speaks SearXNG's JSON format, e.g.
#   RESUME_SEARCH_URL=http://127.0.0.1:4444/api/search   (degoog, with its
#                                                         SearXNG API on)
#   RESUME_SEARCH_URL=http://127.0.0.1:8888/search       (SearXNG/SimpleXNG)
# It is tried first; ddgs remains the fallback whenever it is down, errors,
# or returns nothing usable, so a stopped server never empties a scan.
# If the server requires a key for its search API (degoog's "API key for
# search" setting), put that key in RESUME_SEARCH_KEY; it is sent as a
# Bearer token. Without it such a server answers 401 and every query
# silently falls back to ddgs.
SEARCH_URL_ENV = "RESUME_SEARCH_URL"
SEARCH_KEY_ENV = "RESUME_SEARCH_KEY"
# 60s, not 30 (2026-12-19): with degoog's DuckDuckGo, Ecosia and Startpage
# engines going through the Camoufox (Firefox) transport, an uncached query
# took about 45s, so a 30s limit fell back to ddgs on nearly every new
# query. Repeat queries come back from degoog's cache in under a second.
SEARCH_URL_TIMEOUT = 60


# Opt-in escape hatch for tests that deliberately exercise this function
# with a mocked backend.
_TEST_NETWORK_ENV = "RESUME_ALLOW_TEST_NETWORK"


def _blocked_under_tests() -> bool:
    """True when a test run would otherwise make a REAL search request.

    Same failure this repo already hit when database candidates were
    added to liveness: existing tests traversed the new code path and
    started doing live network I/O nobody asked for. Here, every
    scan_ats test that exercises the sweep loop reaches this function,
    so without the guard the suite fires real DuckDuckGo queries and
    fails when they are rate-limited.

    Tests that mean to call this set RESUME_ALLOW_TEST_NETWORK=1 and
    patch the backend.
    """
    return "unittest" in sys.modules and not os.environ.get(_TEST_NETWORK_ENV)


def search(query: str, max_results: int = DEFAULT_MAX_RESULTS) -> list:
    """Returns [{"url", "title", "description"}, ...] for one query.

    Shaped to match the fields websearch.mjs reads off a Brave result, so
    the JS side needs no per-backend branching beyond "were results
    handed to me".

    Never raises: a search backend that is rate-limited or offline should
    cost this sweep its results, not abort the whole scan.
    """
    if not query or not query.strip():
        return []
    if _blocked_under_tests():
        return []
    search_url = os.environ.get(SEARCH_URL_ENV, "").strip()
    if search_url:
        results = _search_searxng(search_url, query, max_results)
        if results:
            return results
    return _search_ddgs(query, max_results)


def _search_searxng(search_url: str, query: str, max_results: int) -> list:
    """One query against a SearXNG-format JSON endpoint. Never raises."""
    if not search_url.startswith(("http://", "https://")):
        logging.warning(
            f"websearch: {SEARCH_URL_ENV} must be an http(s) URL; using ddgs"
        )
        return []
    url = f"{search_url}?{urllib.parse.urlencode({'q': query, 'format': 'json'})}"
    try:
        headers = {"Accept": "application/json"}
        key = os.environ.get(SEARCH_KEY_ENV, "").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(  # nosec B310 -- scheme checked above
            request, timeout=SEARCH_URL_TIMEOUT
        ) as response:
            payload = json.load(response)
    except Exception as e:
        logging.warning(
            f"websearch: {search_url} failed for {query!r} -- {e}; using ddgs"
        )
        return []
    rows = [
        {"href": row.get("url"), "title": row.get("title"), "body": row.get("content")}
        for row in payload.get("results") or []
        if isinstance(row, dict)
    ]
    results = _usable(rows)[:max_results]
    if not results:
        down = payload.get("unresponsive_engines") or []
        logging.warning(
            f"websearch: {search_url} had no results for {query!r}"
            + (f" (unresponsive: {down})" if down else "")
            + "; using ddgs"
        )
    return results


def _search_ddgs(query: str, max_results: int) -> list:
    try:
        from ddgs import DDGS
    except ImportError:
        logging.error(
            "websearch_ddg: ddgs is not installed "
            "(pip install -r requirements.txt); skipping sweep."
        )
        return []

    failure = None
    for _ in range(DRAWS):
        try:
            rows = list(DDGS().text(query, max_results=max_results, backend="auto"))
        except Exception as e:  # ddgs raises even for "No results found."
            failure = e
            continue
        results = _usable(rows)
        if results:
            return results
    if failure is not None:
        logging.error(f"websearch_ddg: search failed for {query!r} -- {failure}")
    return []


def _usable(rows: list) -> list:
    """ddgs rows mapped to the Brave shape, keeping only absolute URLs."""
    results = []
    for row in rows:
        url = (row.get("href") or "").strip()
        title = (row.get("title") or "").strip()
        if not url.startswith(("http://", "https://")) or not title:
            continue
        results.append(
            {
                "url": url,
                "title": title,
                # ddgs calls the snippet "body"; websearch.mjs reads
                # `description`, matching Brave's field name.
                "description": (row.get("body") or "").strip(),
            }
        )
    return results
