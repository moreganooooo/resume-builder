"""Tests for scripts/websearch_ddg.py and the sweep loop's backend choice.

Network is always mocked. The behavior that matters most here is that a
failing search backend costs one sweep its results rather than aborting
the whole scan.
"""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"
    ),
)

import websearch_ddg  # noqa: E402

ROWS = [
    {
        "href": "https://boards.greenhouse.io/acme/jobs/1",
        "title": "Lifecycle Marketing Manager",
        "body": "Own the email program.",
    },
    {"href": "", "title": "No URL", "body": "dropped"},
    {"href": "https://x.com/2", "title": "", "body": "dropped"},
    {"href": "/go/v1/AZj2Pzi", "title": "Relative stub", "body": "dropped"},
]
STUBS_ONLY = [{"href": "/go/v1/AZj2Pzi", "title": "Stub", "body": ""}]


def fake_ddgs(rows, by_backend=None):
    """Stands in for the ddgs module, whose DDGS().text() yields rows.

    by_backend maps a backend string to rows or an exception; anything not
    listed returns `rows`.
    """
    by_backend = by_backend or {}

    def text(query, max_results, backend="auto"):
        outcome = by_backend.get(backend, rows)
        if isinstance(outcome, Exception):
            raise outcome
        return iter(outcome)

    instance = MagicMock()
    instance.text.side_effect = text
    module = MagicMock()
    module.DDGS.return_value = instance
    return module


class TestSearch(unittest.TestCase):
    """Opts out of the no-network guard PER TEST.

    Set at module import this leaked into every other test module in the
    same process and sent their sweep loops at the real backend.
    """

    def setUp(self):
        # Blank RESUME_SEARCH_URL so a value from the real profile .env
        # can't send these ddgs tests to a live server.
        patcher = patch.dict(
            os.environ,
            {websearch_ddg._TEST_NETWORK_ENV: "1", websearch_ddg.SEARCH_URL_ENV: ""},
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_maps_ddgs_fields_to_the_brave_shape(self):
        # websearch.mjs reads `description`; ddgs calls it `body`.
        with patch.dict("sys.modules", {"ddgs": fake_ddgs(ROWS)}):
            results = websearch_ddg.search("marketing")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], "https://boards.greenhouse.io/acme/jobs/1")
        self.assertEqual(results[0]["title"], "Lifecycle Marketing Manager")
        self.assertEqual(results[0]["description"], "Own the email program.")

    def test_rows_missing_a_url_or_title_are_dropped(self):
        with patch.dict("sys.modules", {"ddgs": fake_ddgs(ROWS)}):
            self.assertEqual(len(websearch_ddg.search("marketing")), 1)

    def test_relative_redirect_stubs_are_dropped(self):
        with patch.dict("sys.modules", {"ddgs": fake_ddgs(ROWS)}):
            urls = [r["url"] for r in websearch_ddg.search("marketing")]
        self.assertNotIn("/go/v1/AZj2Pzi", urls)

    def test_stops_after_the_first_usable_draw(self):
        module = fake_ddgs(ROWS)
        with patch.dict("sys.modules", {"ddgs": module}):
            websearch_ddg.search("marketing")
        self.assertEqual(module.DDGS.return_value.text.call_count, 1)

    def test_retries_when_the_first_draw_gives_only_stubs_or_raises(self):
        for first in (STUBS_ONLY, RuntimeError("No results found.")):
            with self.subTest(first=first):
                outcomes = iter([first, ROWS])

                def text(query, max_results, backend="auto"):
                    outcome = next(outcomes)
                    if isinstance(outcome, Exception):
                        raise outcome
                    return iter(outcome)

                module = MagicMock()
                module.DDGS.return_value.text.side_effect = text
                with patch.dict("sys.modules", {"ddgs": module}):
                    results = websearch_ddg.search("marketing")
                self.assertEqual(len(results), 1)

    def test_stubs_from_every_backend_return_empty_without_error(self):
        with patch.dict("sys.modules", {"ddgs": fake_ddgs(STUBS_ONLY)}):
            self.assertEqual(websearch_ddg.search("marketing"), [])

    def test_empty_query_short_circuits(self):
        self.assertEqual(websearch_ddg.search(""), [])
        self.assertEqual(websearch_ddg.search("   "), [])

    def test_backend_failure_returns_empty_not_raise(self):
        # A rate-limited or offline backend must cost this sweep its
        # results, never abort the scan run around it.
        module = fake_ddgs([], {"auto": RuntimeError("rate limited")})
        with (
            patch.dict("sys.modules", {"ddgs": module}),
            self.assertLogs(level="ERROR"),
        ):
            self.assertEqual(websearch_ddg.search("marketing"), [])

    def test_missing_library_returns_empty(self):
        # assertLogs captures the expected "not installed" error so it
        # doesn't print into `resume doctor`'s readout as if it were real.
        with (
            patch.dict("sys.modules", {"ddgs": None}),
            self.assertLogs(level="ERROR") as logs,
        ):
            self.assertEqual(websearch_ddg.search("marketing"), [])
        self.assertIn("ddgs is not installed", logs.output[0])


def fake_urlopen(payload=None, error=None):
    """Stands in for urllib.request.urlopen returning a JSON body."""
    import io

    def opener(request, timeout):
        if error:
            raise error
        response = io.BytesIO(__import__("json").dumps(payload).encode())
        response.__enter__ = lambda self=response: self
        response.__exit__ = lambda *a: False
        opener.requests.append(request.full_url)
        opener.headers.append(dict(request.header_items()))
        opener.timeouts.append(timeout)
        return response

    opener.requests = []
    opener.headers = []
    opener.timeouts = []
    return opener


class TestSearxngBackend(unittest.TestCase):
    URL = "http://127.0.0.1:4444/api/search"
    PAYLOAD = {
        "results": [
            {
                "url": "https://jobs.ashbyhq.com/acme/1",
                "title": "Lifecycle Lead",
                "content": "Own CRM.",
            },
            {"url": "/relative", "title": "Stub", "content": ""},
        ],
        "unresponsive_engines": [],
    }

    def setUp(self):
        patcher = patch.dict(
            os.environ,
            {
                websearch_ddg._TEST_NETWORK_ENV: "1",
                websearch_ddg.SEARCH_URL_ENV: self.URL,
                websearch_ddg.SEARCH_KEY_ENV: "",
            },
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_uses_the_configured_endpoint_in_the_brave_shape(self):
        opener = fake_urlopen(self.PAYLOAD)
        module = fake_ddgs(ROWS)
        with (
            patch("urllib.request.urlopen", opener),
            patch.dict("sys.modules", {"ddgs": module}),
        ):
            results = websearch_ddg.search("lifecycle marketing")
        self.assertEqual(
            results,
            [
                {
                    "url": "https://jobs.ashbyhq.com/acme/1",
                    "title": "Lifecycle Lead",
                    "description": "Own CRM.",
                }
            ],
        )
        self.assertIn("format=json", opener.requests[0])
        self.assertTrue(
            opener.requests[0].startswith(self.URL + "?q=lifecycle+marketing")
        )
        module.DDGS.assert_not_called()

    def test_waits_long_enough_for_a_browser_transport(self):
        # A browser-backed degoog engine took ~45s on an uncached query;
        # a shorter limit drops every such query to ddgs.
        opener = fake_urlopen(self.PAYLOAD)
        with patch("urllib.request.urlopen", opener):
            websearch_ddg._search_searxng(self.URL, "lifecycle marketing", 5)
        self.assertEqual(opener.timeouts, [60])

    def test_falls_back_to_ddgs_when_down_or_empty(self):
        for opener in (
            fake_urlopen(error=OSError("connection refused")),
            fake_urlopen(
                {"results": [], "unresponsive_engines": [["google", "CAPTCHA"]]}
            ),
        ):
            with self.subTest(opener=opener):
                with (
                    patch("urllib.request.urlopen", opener),
                    patch.dict("sys.modules", {"ddgs": fake_ddgs(ROWS)}),
                    self.assertLogs(level="WARNING"),
                ):
                    results = websearch_ddg.search("marketing")
                self.assertEqual(
                    results[0]["url"], "https://boards.greenhouse.io/acme/jobs/1"
                )

    def test_search_key_is_sent_as_a_bearer_token_only_when_set(self):
        # degoog with "API key for search" on answers 401 without it.
        for key, expected in (("abc123", "Bearer abc123"), ("", None)):
            with self.subTest(key=key):
                opener = fake_urlopen(self.PAYLOAD)
                with (
                    patch.dict(os.environ, {websearch_ddg.SEARCH_KEY_ENV: key}),
                    patch("urllib.request.urlopen", opener),
                    patch.dict("sys.modules", {"ddgs": fake_ddgs(ROWS)}),
                ):
                    websearch_ddg.search("marketing")
                self.assertEqual(opener.headers[0].get("Authorization"), expected)

    def test_non_http_url_is_ignored(self):
        with patch.dict(
            os.environ, {websearch_ddg.SEARCH_URL_ENV: "file:///etc/passwd"}
        ):
            opener = fake_urlopen(self.PAYLOAD)
            with (
                patch("urllib.request.urlopen", opener),
                patch.dict("sys.modules", {"ddgs": fake_ddgs(ROWS)}),
                self.assertLogs(level="WARNING"),
            ):
                results = websearch_ddg.search("marketing")
        self.assertEqual(opener.requests, [])
        self.assertEqual(len(results), 1)

    def test_unset_means_ddgs_only(self):
        with patch.dict(os.environ, {websearch_ddg.SEARCH_URL_ENV: ""}):
            opener = fake_urlopen(self.PAYLOAD)
            with (
                patch("urllib.request.urlopen", opener),
                patch.dict("sys.modules", {"ddgs": fake_ddgs(ROWS)}),
            ):
                websearch_ddg.search("marketing")
        self.assertEqual(opener.requests, [])


class TestSweepBackendChoice(unittest.TestCase):
    """Brave when a key exists, DuckDuckGo otherwise."""

    def setUp(self):
        import scan_ats

        self.scan_ats = scan_ats

    def _run(self, env, ddg_results):
        with (
            patch.dict(os.environ, env, clear=False),
            patch.object(self.scan_ats, "_load_tracked_companies", return_value=[]),
            patch.object(
                self.scan_ats,
                "_load_search_queries",
                return_value=[{"name": "sweep", "query": "marketing", "enabled": True}],
            ),
            patch.object(
                self.scan_ats.websearch_ddg, "search", return_value=ddg_results
            ) as ddg,
            patch.object(
                self.scan_ats.scan_boards, "_run_node_provider", return_value=[]
            ) as node,
        ):
            self.scan_ats.fetch_ats_jobs()
        return ddg, node

    def test_without_brave_key_results_are_supplied_to_node(self):
        results = [{"url": "https://x.com/1", "title": "T", "description": "d"}]
        env = dict(os.environ)
        env.pop("BRAVE_API_KEY", None)
        with patch.dict(os.environ, env, clear=True):
            ddg, node = self._run({}, results)
        ddg.assert_called_once()
        entry = node.call_args[0][1]
        self.assertEqual(entry["_results"], results)

    def test_with_brave_key_the_ddg_backend_is_not_used(self):
        ddg, node = self._run({"BRAVE_API_KEY": "key"}, [])
        ddg.assert_not_called()
        self.assertNotIn("_results", node.call_args[0][1])

    def test_empty_results_still_reach_node(self):
        # Skipping the call would also skip this loop's pacing and error
        # reporting; websearch.mjs maps an empty list to an empty result.
        env = dict(os.environ)
        env.pop("BRAVE_API_KEY", None)
        with patch.dict(os.environ, env, clear=True):
            _, node = self._run({}, [])
        node.assert_called_once()
        self.assertEqual(node.call_args[0][1]["_results"], [])


if __name__ == "__main__":
    unittest.main()
