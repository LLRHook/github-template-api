"""Synthetic HTTP and controllable clocks. At most two simultaneous callers."""

from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from threading import Event
import unittest
from unittest.mock import patch

import requests

import app
from test_portfolio_api import FakeResponse, FakeSession, make_repo, make_sample_repos


REPOS = "/api/repositories"
FEATURED = "/api/featured"
PINNED = "/api/pinned"
FORCE = "?force_refresh=true"
OWNER_URL = "https://api.github.com/users/synthetic-dev/repos"
LINK_URL = "https://api.github.com/user/4242/repos"  # GitHub links by account number


def page(rows, next_page):
    return FakeResponse(rows, links={"next": {"url": f"{LINK_URL}?page={next_page}"}})


def pins(total=0):
    return FakeResponse({"data": {"user": {"pinnedItems": {"totalCount": total, "edges": []}}}})


def observe_join(joined):
    # Release the mock response only once the other client has joined the refresh.
    class ObservedFlight(Future):
        def result(self, timeout=None):
            joined.set()
            return super().result(timeout)

    return patch("snapshot.Future", ObservedFlight)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.start = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.client = app.app.test_client()
        self.session = FakeSession(get_handler=lambda *a, **k: FakeResponse(make_sample_repos()),
                                   post_handler=lambda *a, **k: pins())

        def cache():
            return app.TTLCache(60, lambda: self.now, stale_seconds=15, refresh_seconds=8,
                                wall_clock=lambda: self.start + timedelta(seconds=self.now))

        self.service = app.GitHubService("fictional", "synthetic-dev", timeout=6,
                                        session=self.session, refresh_seconds=8,
                                        clock=lambda: self.now)
        isolated = patch.multiple(app, github_service=self.service, repo_cache=cache(),
                                  pinned_cache=cache())
        isolated.start()
        self.addCleanup(isolated.stop)

    def read(self, path, status=200):
        response = self.client.get(path)
        self.assertEqual(response.status_code, status, response.get_json())
        body = response.get_json()
        if body.get("partial") or body.get("stale"):
            self.assertTrue(response.cache_control.no_store)
        return body

    def test_forced_burst_is_bounded_across_views_and_window_rolls_over(self):
        first = self.read(REPOS)
        self.assertEqual(first["last_updated"], self.start.isoformat())
        self.assertFalse(first["partial"] or first["stale"] or first["cached"])
        self.now = 1
        for path in (FEATURED, REPOS):
            self.assertFalse(self.read(path + FORCE)["cached"])
        self.now = 30
        for path in (FEATURED, REPOS) * 5:
            hit = self.read(path + FORCE)
            self.assertTrue(hit["cached"])
            self.assertFalse(hit["stale"])
        self.assertEqual(len(self.session.calls), 3)
        self.now = 31
        self.assertFalse(self.read(REPOS + FORCE)["cached"])
        self.assertEqual(len(self.session.calls), 4)

    def test_expiry_failed_page_two_grace_boundary_and_recovery(self):
        old = self.read(FEATURED)["last_updated"]

        def outage(url, params, **kwargs):
            if params["page"] == 1:
                return page([make_repo(10, "incomplete", stars=5000)], 2)
            raise requests.Timeout("fictional failure")

        self.session._get_handler = outage
        self.now = 60
        stale = self.read(REPOS + "?languages=python&include_forks=true&sort=full_name&direction=asc")
        self.assertEqual([r["name"] for r in stale["repositories"]],
                         ["alpha-api", "gamma-fork", "Zeta-CLI"])
        self.assertTrue(stale["stale"] and stale["cached"])
        self.assertFalse(stale["partial"])
        self.assertEqual(stale["last_updated"], old)
        self.assertFalse(app.repo_cache.is_valid())
        for path in (FEATURED, FEATURED + FORCE):
            hit = self.read(path)
            self.assertEqual(hit["featured_repositories"][0]["name"], "beta-web")
            self.assertEqual(hit["last_updated"], old)
            self.assertTrue(hit["stale"])
        self.assertEqual(len(self.session.calls), 3)
        self.now = 74
        self.assertTrue(self.read(REPOS)["stale"])
        self.assertEqual(len(self.session.calls), 5)
        self.now = 75
        self.read(FEATURED, 504)  # retry delay must not extend stale lifetime
        self.assertEqual(len(self.session.calls), 5)
        self.now = 84
        self.session._get_handler = lambda *a, **k: FakeResponse([make_repo(9, "recovered")])
        new = self.read(REPOS)
        self.assertFalse(new["stale"] or new["cached"] or new["partial"])
        self.assertEqual(new["repositories"][0]["name"], "recovered")
        self.assertNotEqual(new["last_updated"], old)
        self.assertEqual(self.read(FEATURED)["last_updated"], new["last_updated"])
        self.assertEqual(len(self.session.calls), 6)

    def test_pinned_failure_is_independent_and_empty_is_a_valid_snapshot(self):
        old = self.read(PINNED)
        self.session._post_handler = lambda *a, **k: pins(total=1)
        self.now = 60
        stale = self.read(PINNED + FORCE)
        self.assertTrue(stale["stale"] and stale["cached"])
        self.assertEqual(stale["pinned_repositories"], [])
        self.assertEqual(stale["last_updated"], old["last_updated"])
        self.assertFalse(self.read(REPOS)["stale"])
        self.now = 75
        self.read(PINNED, 502)
        self.assertEqual([c["method"] for c in self.session.calls], ["POST", "POST", "GET", "POST"])

    def test_cold_page_cap_or_loop_is_explicit_and_never_published(self):
        for mode in ("link", "no link", "loop"):
            with self.subTest(mode=mode):
                app.clear_caches()
                self.service.max_pages = 1
                self.service.per_page = 1
                rows = [make_repo(1, "first")]
                response = (FakeResponse(rows) if mode == "no link"
                            else page(rows, 1 if mode == "loop" else 2))
                self.session._get_handler = lambda *a, **k: response
                body = self.read(REPOS)
                self.assertTrue(body["partial"])
                self.assertFalse(body["cached"] or body["stale"])
                self.assertIsNone(body["last_updated"])
                self.assertFalse(app.repo_cache.is_valid())
                self.read(FEATURED, 502)
        self.assertEqual(len(self.session.calls), 3)

    def test_failed_force_never_replaces_a_complete_snapshot(self):
        old = self.read(REPOS)
        self.now = 2
        self.service.max_pages = 1
        self.session._get_handler = lambda *a, **k: page([make_repo(80, "truncated")], 2)
        stale = self.read(REPOS + FORCE)
        self.assertEqual(stale["repositories"], old["repositories"])
        self.assertEqual(stale["last_updated"], old["last_updated"])
        self.assertTrue(stale["cached"] and stale["stale"])
        self.assertFalse(stale["partial"])
        self.assertTrue(self.read(FEATURED)["stale"])
        self.assertEqual(len(self.session.calls), 2)

    def test_owner_scope_and_malformed_pages_fail_closed(self):
        row = make_repo(2, "outside")
        pages = [
            FakeResponse([dict(row, full_name="different/outside")]),
            FakeResponse([dict(row, owner={"login": "different"})]),
            FakeResponse([dict(row, language={})]),
            FakeResponse([dict(row, private=None)]),
            FakeResponse([{"id": 5}]),
            FakeResponse([row], status_code=206),
            FakeResponse([row], status_code=302),
            FakeResponse([row], headers={"Link": "unparseable"}),
            page([row], 3),
        ]
        for url in ("https://elsewhere.invalid/repos?page=2",
                    "https://api.github.com/users/different/repos?page=2",
                    "https://api.github.com/user/4242/starred?page=2",
                    "https://api.github.com/user/synthetic-dev/repos?page=2",
                    OWNER_URL + "?page=2&type=all", OWNER_URL + "?page=2&page=3"):
            pages.append(FakeResponse([row], links={"next": {"url": url}}))
        for response in pages:
            with self.subTest(response=response):
                app.clear_caches()
                self.session._get_handler = lambda *a, **k: response
                self.read(REPOS, 502)
                self.assertFalse(app.repo_cache.is_valid())
        self.assertEqual(len(self.session.calls), len(pages))
        self.assertTrue(all(c["url"] == OWNER_URL and c["params"]["type"] == "owner"
                            for c in self.session.calls))

    def test_follows_the_link_header_github_really_sends(self):
        # Header text as returned for /users/NAME/repos, with only the ID changed.
        # A real Response parses it, so this covers requests' own link parsing too.
        query = "type=owner&sort=updated&direction=desc&per_page=100&page="
        rels = {
            1: (("next", 2), ("last", 3)),
            2: (("prev", 1), ("next", 3), ("last", 3), ("first", 1)),
            3: (("prev", 2), ("first", 1)),
        }

        def github(url, params, **kwargs):
            number = params["page"]
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps([make_repo(number, f"repo-{number}")]).encode()
            response.headers["Link"] = ", ".join(
                f'<{LINK_URL}?{query}{target}>; rel="{rel}"' for rel, target in rels[number])
            return response

        self.session._get_handler = github
        body = self.read(REPOS)
        self.assertEqual(body["count"], 3)
        self.assertFalse(body["partial"])
        self.assertEqual([c["params"]["page"] for c in self.session.calls], [1, 2, 3])
        self.assertTrue(all(c["url"] == OWNER_URL for c in self.session.calls))

    def test_budget_shrinks_and_late_completion_cannot_publish(self):
        def delayed(url, params, **kwargs):
            self.now += 5
            if params["page"] == 1:
                return page([make_repo(1, "first")], 2)
            return FakeResponse([make_repo(2, "late")])

        self.session._get_handler = delayed
        self.read(REPOS, 504)
        self.assertEqual([c["timeout"] for c in self.session.calls], [6, 3])
        self.assertIsNone(app.repo_cache.last_updated)
        self.read(REPOS + FORCE, 504)
        self.assertEqual(len(self.session.calls), 2)

    def test_coalesced_cold_forced_and_failed_rollover(self):
        joined = Event()

        def blocked(url, **kwargs):
            if not joined.wait(3):
                raise AssertionError("Second client never joined")
            if self.now == 61:
                raise requests.ConnectionError("fictional outage")
            return FakeResponse(make_sample_repos())

        self.session._get_handler = blocked
        with observe_join(joined), ThreadPoolExecutor(max_workers=1) as pool:
            for when, query in ((0, ""), (1, FORCE), (61, "")):
                self.now = when
                joined.clear()
                other = pool.submit(app.app.test_client().get, FEATURED + query)
                repos = self.read(REPOS + (query or "?languages=Python"))
                featured = other.result(timeout=4).get_json()
                self.assertTrue(joined.is_set())
                self.assertEqual(repos["count"], 4 if query else 2)
                self.assertEqual(featured["featured_repositories"][0]["name"], "beta-web")
                self.assertEqual(featured["last_updated"], repos["last_updated"])
                self.assertEqual([repos["stale"], featured["stale"]], [when == 61] * 2)
                self.assertEqual(repos["cached"] + featured["cached"], 2 if when == 61 else 1)
        self.assertEqual(len(self.session.calls), 3)

    def test_waiter_deadline_does_not_start_another_fetch(self):
        started, release = Event(), Event()

        def blocked(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(3))
            return FakeResponse(make_sample_repos())

        self.session._get_handler = blocked
        with ThreadPoolExecutor(max_workers=1) as pool:
            leader = pool.submit(app.app.test_client().get, REPOS)
            try:
                self.assertTrue(started.wait(3))
                self.now = 8
                self.read(FEATURED + FORCE, 504)
            finally:
                release.set()
            self.assertEqual(leader.result(timeout=4).status_code, 504)
        self.assertEqual(len(self.session.calls), 1)
        self.assertFalse(app.repo_cache.is_valid())

    def test_cold_failure_shared_by_both_callers_then_retries(self):
        joined = Event()

        def unavailable(*args, **kwargs):
            self.assertTrue(joined.wait(3))
            return FakeResponse({}, status_code=503)

        self.session._get_handler = unavailable
        with observe_join(joined), ThreadPoolExecutor(max_workers=1) as pool:
            other = pool.submit(app.app.test_client().get, FEATURED + FORCE)
            self.read(REPOS, 502)
            self.assertEqual(other.result(timeout=4).status_code, 502)
        self.assertTrue(joined.is_set())
        self.assertEqual(len(self.session.calls), 1)
        self.assertIsNone(app.repo_cache.last_updated)
        self.now = 10
        self.session._get_handler = lambda *a, **k: FakeResponse([])
        self.assertEqual(self.read(REPOS)["count"], 0)
        self.assertEqual(len(self.session.calls), 2)

    def test_zero_grace_disables_expired_fallback(self):
        app.repo_cache = app.TTLCache(60, lambda: self.now, stale_seconds=0)
        self.read(REPOS)
        self.now = 60
        self.session._get_handler = lambda *a, **k: FakeResponse([], status_code=503)
        self.read(REPOS, 502)
        self.read(FEATURED, 502)
        self.assertEqual(len(self.session.calls), 2)

    def test_owner_rollover_during_refresh_discards_old_work(self):
        started, release = Event(), Event()
        self.read(REPOS)

        def blocked(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(3))
            return FakeResponse(make_sample_repos())

        self.session._get_handler = blocked
        with ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(app.app.test_client().get, REPOS + FORCE)
            try:
                self.assertTrue(started.wait(3))
                other = FakeSession(get_handler=lambda *a, **k: FakeResponse([]))
                app.github_service = app.GitHubService("fictional", "other-synthetic", session=other)
                new = self.read(FEATURED)
                self.assertFalse(new["cached"] or new["stale"])
                self.assertEqual(new["count"], 0)
            finally:
                release.set()
            self.assertEqual(old.result(timeout=4).status_code, 502)
        self.assertEqual(self.read(REPOS)["repositories"], [])
        self.assertEqual(len(other.calls), 1)
