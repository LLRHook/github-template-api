"""Offline regression tests for LLRHook/github-template-api.

Exercises all portfolio endpoints with synthetic repositories and mocked HTTP
sessions (no live GitHub calls, no real accounts or tokens, no sleeps).
"""

import base64
import json
import unittest
from urllib.parse import parse_qs, urlparse
import requests

import app as app_module


def make_repo(
    repo_id,
    name,
    language="Python",
    stars=10,
    forks=1,
    fork=False,
    description="Synthetic description",
    created_at="2024-01-01T00:00:00Z",
    updated_at="2026-01-10T00:00:00Z",
    pushed_at="2026-01-10T00:00:00Z",
    topics=None,
    homepage=None,
    archived=False,
    private=False,
):
    return {
        "id": repo_id,
        "name": name,
        "full_name": f"synthetic-dev/{name}",
        "description": description,
        "html_url": f"https://github.com/synthetic-dev/{name}",
        "clone_url": f"https://github.com/synthetic-dev/{name}.git",
        "language": language,
        "stargazers_count": stars,
        "forks_count": forks,
        "created_at": created_at,
        "updated_at": updated_at,
        "pushed_at": pushed_at,
        "topics": topics if topics is not None else ["api", "python"],
        "private": private,
        "homepage": homepage,
        "archived": archived,
        "fork": fork,
    }


def make_sample_repos():
    return [
        make_repo(
            1,
            "alpha-api",
            language="Python",
            stars=15,
            fork=False,
            created_at="2024-01-01T00:00:00Z",
            updated_at="2026-01-10T00:00:00Z",
            pushed_at="2026-01-09T00:00:00Z",
            topics=["t1", "t2", "t3", "t4", "t5", "t6"],
        ),
        make_repo(
            2,
            "beta-web",
            language="JavaScript",
            stars=50,
            fork=False,
            description=None,
            created_at="2025-05-01T00:00:00Z",
            updated_at="2026-01-05T00:00:00Z",
            pushed_at="2026-01-11T00:00:00Z",
            topics=["web"],
        ),
        make_repo(
            3,
            "gamma-fork",
            language="Python",
            stars=999,
            fork=True,
            created_at="2023-01-01T00:00:00Z",
            updated_at="2026-01-12T00:00:00Z",
            pushed_at="2026-01-12T00:00:00Z",
            topics=["forked"],
        ),
        make_repo(
            4,
            "delta-docs",
            language=None,
            stars=5,
            fork=False,
            description="",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-08T00:00:00Z",
            pushed_at=None,
            topics=[],
        ),
        make_repo(
            5,
            "Zeta-CLI",
            language="Python",
            stars=30,
            fork=False,
            created_at="2022-06-01T00:00:00Z",
            updated_at="2026-01-02T00:00:00Z",
            pushed_at="2026-01-01T00:00:00Z",
            topics=["cli"],
        ),
    ]


class FakeResponse:
    def __init__(self, payload, status_code=200, headers=None, links=None):
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}
        self.links = links or {}
        self.text = json.dumps(payload)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"HTTP {self.status_code}", response=self
            )

    def json(self):
        return self._payload


class FakeSession:
    """Offline mock session recording all GET/POST requests and timeout kwargs."""

    def __init__(self, get_handler=None, post_handler=None):
        self.calls = []
        self._get_handler = get_handler
        self._post_handler = post_handler

    def get(self, url, headers=None, params=None, timeout=None, **kwargs):
        self.calls.append(
            {
                "method": "GET",
                "url": url,
                "params": dict(params) if params else None,
                "timeout": timeout,
            }
        )
        if not self._get_handler:
            raise AssertionError(f"Unexpected GET request to {url}")
        return self._get_handler(url, headers=headers, params=params, timeout=timeout)

    def post(self, url, json=None, headers=None, timeout=None, **kwargs):
        self.calls.append(
            {
                "method": "POST",
                "url": url,
                "json": json,
                "timeout": timeout,
            }
        )
        if not self._post_handler:
            raise AssertionError(f"Unexpected POST request to {url}")
        return self._post_handler(url, json=json, headers=headers, timeout=timeout)


def make_paginated_repo_handler(repos, use_link_headers=True):
    """Return a FakeSession GET handler serving repos in pages."""

    def handler(url, headers=None, params=None, timeout=None):
        if params:
            page = int(params.get("page", 1))
            per_page = int(params.get("per_page", 100))
        else:
            qs = parse_qs(urlparse(url).query)
            page = int(qs.get("page", [1])[0])
            per_page = int(qs.get("per_page", [100])[0])

        start = (page - 1) * per_page
        end = start + per_page
        chunk = repos[start:end]

        resp_headers = {}
        links = {}
        if use_link_headers:
            if end < len(repos):
                next_url = (
                    f"https://api.github.com/users/synthetic-dev/repos"
                    f"?type=owner&per_page={per_page}&page={page + 1}"
                )
                links["next"] = {"url": next_url, "rel": "next"}
                resp_headers["Link"] = f'<{next_url}>; rel="next"'
            elif len(repos) > per_page and page > 1:
                prev_url = (
                    f"https://api.github.com/users/synthetic-dev/repos"
                    f"?type=owner&per_page={per_page}&page={page - 1}"
                )
                links["prev"] = {"url": prev_url, "rel": "prev"}
                resp_headers["Link"] = f'<{prev_url}>; rel="prev"'

        return FakeResponse(chunk, 200, headers=resp_headers, links=links)

    return handler


class PortfolioAPITestCase(unittest.TestCase):
    def setUp(self):
        self._orig_service = app_module.github_service
        self._orig_repo_cache = app_module.repo_cache
        self._orig_pinned_cache = app_module.pinned_cache
        self.now = 1000.0
        app_module.repo_cache = app_module.TTLCache(
            ttl_seconds=1800, clock=lambda: self.now
        )
        app_module.pinned_cache = app_module.TTLCache(
            ttl_seconds=1800, clock=lambda: self.now
        )
        self.client = app_module.app.test_client()

    def tearDown(self):
        app_module.github_service = self._orig_service
        app_module.repo_cache = self._orig_repo_cache
        app_module.pinned_cache = self._orig_pinned_cache

    def _install_service(self, session, timeout=7.5, max_pages=20, per_page=100):
        app_module.github_service = app_module.GitHubService(
            token="synthetic-token-not-real",
            username="synthetic-dev",
            timeout=timeout,
            max_pages=max_pages,
            per_page=per_page,
            session=session,
        )

    def test_cache_correctness_across_filters_forks_sorts_and_featured(self):
        repos = make_sample_repos()
        session = FakeSession(get_handler=make_paginated_repo_handler(repos))
        self._install_service(session)

        # 1. Cold filtered query (includes a null-language repo in upstream payload)
        r1 = self.client.get("/api/repositories?languages=Python")
        self.assertEqual(r1.status_code, 200)
        b1 = r1.get_json()
        self.assertFalse(b1["cached"])
        self.assertEqual([r["name"] for r in b1["repositories"]], ["alpha-api", "Zeta-CLI"])
        self.assertEqual(len(session.calls), 1)
        # Ensure internal is_fork metadata does not leak into public response schema
        self.assertEqual(set(b1["repositories"][0].keys()), set(app_module.PUBLIC_REPO_FIELDS))

        # 2. Different language filter (with whitespace/casing) served from same canonical cache
        r2 = self.client.get("/api/repositories?languages= javascript ")
        self.assertEqual(r2.status_code, 200)
        b2 = r2.get_json()
        self.assertTrue(b2["cached"])
        self.assertEqual([r["name"] for r in b2["repositories"]], ["beta-web"])
        self.assertEqual(b2["repositories"][0]["description"], "")
        self.assertEqual(len(session.calls), 1)

        # 3. Multi-language filter via comma and repeated query params
        r3 = self.client.get("/api/repositories?languages=Python, JavaScript")
        self.assertEqual(
            [r["name"] for r in r3.get_json()["repositories"]],
            ["alpha-api", "beta-web", "Zeta-CLI"],
        )
        r3b = self.client.get("/api/repositories?languages=Python&languages=JavaScript")
        self.assertEqual(
            [r["name"] for r in r3b.get_json()["repositories"]],
            ["alpha-api", "beta-web", "Zeta-CLI"],
        )
        self.assertEqual(len(session.calls), 1)

        # 4. include_forks=true includes gamma-fork; include_forks=false excludes it
        r4 = self.client.get("/api/repositories?include_forks=true")
        self.assertTrue(r4.get_json()["cached"])
        self.assertEqual(
            [r["name"] for r in r4.get_json()["repositories"]],
            ["gamma-fork", "alpha-api", "delta-docs", "beta-web", "Zeta-CLI"],
        )
        r4b = self.client.get("/api/repositories?include_forks=false")
        self.assertEqual(
            [r["name"] for r in r4b.get_json()["repositories"]],
            ["alpha-api", "delta-docs", "beta-web", "Zeta-CLI"],
        )
        self.assertEqual(len(session.calls), 1)

        # 5. All sort orders work accurately from cache (including pushed_at=None last)
        r_created = self.client.get("/api/repositories?sort=created")
        self.assertEqual(
            [r["name"] for r in r_created.get_json()["repositories"]],
            ["delta-docs", "beta-web", "alpha-api", "Zeta-CLI"],
        )
        r_pushed = self.client.get("/api/repositories?sort=pushed")
        self.assertEqual(
            [r["name"] for r in r_pushed.get_json()["repositories"]],
            ["beta-web", "alpha-api", "Zeta-CLI", "delta-docs"],
        )
        r_name_desc = self.client.get("/api/repositories?sort=full_name")
        self.assertEqual(
            [r["name"] for r in r_name_desc.get_json()["repositories"]],
            ["Zeta-CLI", "delta-docs", "beta-web", "alpha-api"],
        )
        r_name_asc = self.client.get("/api/repositories?sort=full_name&direction=asc")
        self.assertEqual(
            [r["name"] for r in r_name_asc.get_json()["repositories"]],
            ["alpha-api", "beta-web", "delta-docs", "Zeta-CLI"],
        )
        self.assertEqual(len(session.calls), 1)

        # 6. Empty filter match does not poison cache or trigger upstream requests
        r_empty = self.client.get("/api/repositories?languages=Rust")
        self.assertEqual(r_empty.status_code, 200)
        self.assertTrue(r_empty.get_json()["cached"])
        self.assertEqual(r_empty.get_json()["count"], 0)
        self.assertEqual(r_empty.get_json()["repositories"], [])
        self.assertEqual(len(session.calls), 1)

        # 7. Limit slicing (including limit=0) does not truncate cache
        r_lim2 = self.client.get("/api/repositories?limit=2")
        self.assertEqual(r_lim2.get_json()["count"], 2)
        r_lim0 = self.client.get("/api/repositories?limit=0")
        self.assertEqual(r_lim0.get_json()["count"], 0)
        r_all = self.client.get("/api/repositories")
        self.assertEqual(r_all.get_json()["count"], 4)
        self.assertEqual(len(session.calls), 1)

        # 8. /api/featured shares canonical cache -> 0 extra GitHub requests
        r_feat = self.client.get("/api/featured?limit=3")
        self.assertEqual(r_feat.status_code, 200)
        b_feat = r_feat.get_json()
        self.assertTrue(b_feat["cached"])
        self.assertEqual(b_feat["count"], 3)
        self.assertEqual(
            [(r["name"], r["stars"]) for r in b_feat["featured_repositories"]],
            [("beta-web", 50), ("Zeta-CLI", 30), ("alpha-api", 15)],
        )
        self.assertEqual(
            b_feat["featured_repositories"][0]["description"],
            "No description available",
        )
        # alpha-api had 6 topics; featured truncates to 5
        self.assertEqual(len(b_feat["featured_repositories"][2]["topics"]), 5)
        self.assertEqual(len(session.calls), 1)

    def test_public_views_ignore_private_records(self):
        session = FakeSession(get_handler=make_paginated_repo_handler([
            make_repo(1, "public-project"), make_repo(2, "private-project", stars=999, private=True)
        ]))
        self._install_service(session)
        for endpoint, key in [
            ("/api/repositories", "repositories"),
            ("/api/featured", "featured_repositories"),
        ]:
            response = self.client.get(endpoint)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([r["name"] for r in response.get_json()[key]], ["public-project"])
        self.assertEqual(len(session.calls), 1)

    def test_empty_account_is_cached_without_repeat_upstream_fetches(self):
        session = FakeSession(get_handler=make_paginated_repo_handler([]))
        self._install_service(session)

        cached_flags = []
        for _ in range(5):
            resp = self.client.get("/api/repositories")
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertEqual(body["count"], 0)
            self.assertEqual(body["repositories"], [])
            cached_flags.append(body["cached"])

        # Featured also reuses the cached empty list
        feat_resp = self.client.get("/api/featured")
        self.assertEqual(feat_resp.status_code, 200)
        self.assertTrue(feat_resp.get_json()["cached"])
        self.assertEqual(feat_resp.get_json()["count"], 0)

        self.assertEqual(cached_flags, [False, True, True, True, True])
        self.assertEqual(len(session.calls), 1)

    def test_featured_populates_shared_cache_for_subsequent_calls(self):
        repos = make_sample_repos()
        session = FakeSession(get_handler=make_paginated_repo_handler(repos))
        self._install_service(session)

        r1 = self.client.get("/api/featured?limit=2")
        self.assertEqual(r1.status_code, 200)
        self.assertFalse(r1.get_json()["cached"])
        self.assertEqual(len(session.calls), 1)

        for _ in range(4):
            rn = self.client.get("/api/featured?limit=2")
            self.assertTrue(rn.get_json()["cached"])

        r_repos = self.client.get("/api/repositories")
        self.assertTrue(r_repos.get_json()["cached"])
        self.assertEqual(r_repos.get_json()["count"], 4)
        self.assertEqual(len(session.calls), 1)

    def test_pagination_with_link_headers_reaches_page_3_flagship_and_stops_cleanly(self):
        repos = []
        for i in range(1, 206):
            repos.append(
                make_repo(
                    1000 + i,
                    "legacy-flagship" if i == 205 else f"repo-{i:03d}",
                    language="Python" if i % 2 == 0 or i == 205 else "Go",
                    stars=500 if i == 205 else (i % 50),
                    fork=(i == 204),
                    updated_at=f"2025-01-{(i % 28) + 1:02d}T00:00:00Z",
                )
            )
        session = FakeSession(
            get_handler=make_paginated_repo_handler(repos, use_link_headers=True)
        )
        self._install_service(session, per_page=100)

        r_feat = self.client.get("/api/featured?limit=2")
        self.assertEqual(r_feat.status_code, 200)
        b_feat = r_feat.get_json()
        self.assertEqual(b_feat["featured_repositories"][0]["name"], "legacy-flagship")
        self.assertEqual(b_feat["featured_repositories"][0]["stars"], 500)
        self.assertEqual(len(session.calls), 3)

        # Subsequent full list with forks returns all 205 repos with 0 extra calls
        r_all = self.client.get("/api/repositories?include_forks=true")
        self.assertTrue(r_all.get_json()["cached"])
        self.assertEqual(r_all.get_json()["count"], 205)
        self.assertEqual(len(session.calls), 3)

    def test_pagination_exact_page_boundary_with_link_header_avoids_extra_request(self):
        repos = [make_repo(i, f"repo-{i:03d}") for i in range(1, 201)]
        session = FakeSession(
            get_handler=make_paginated_repo_handler(repos, use_link_headers=True)
        )
        self._install_service(session, per_page=100)

        resp = self.client.get("/api/repositories")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["count"], 200)
        self.assertEqual(len(session.calls), 2)

    def test_pagination_fallback_without_link_headers_and_deduplication(self):
        # 5 repos with per_page=2 -> 3 pages (2, 2, 1), including a duplicate ID across pages
        repos = [
            make_repo(1, "r1"),
            make_repo(2, "r2"),
            make_repo(2, "r2-dup"),
            make_repo(3, "r3"),
            make_repo(4, "r4"),
        ]
        session = FakeSession(
            get_handler=make_paginated_repo_handler(repos, use_link_headers=False)
        )
        self._install_service(session, per_page=2)

        resp = self.client.get("/api/repositories")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["count"], 4)
        self.assertEqual(len(session.calls), 3)

    def test_pagination_bounded_by_max_pages_and_circular_links(self):
        # Distinct pages exceeding max_pages stop at max_pages
        def endless_handler(url, headers=None, params=None, timeout=None):
            if params:
                page = int(params.get("page", 1))
            else:
                page = int(parse_qs(urlparse(url).query).get("page", [1])[0])
            next_url = f"https://api.github.com/users/synthetic-dev/repos?page={page + 1}"
            return FakeResponse(
                [make_repo(page, f"r-{page}")],
                200,
                headers={"Link": f'<{next_url}>; rel="next"'},
                links={"next": {"url": next_url, "rel": "next"}},
            )

        session = FakeSession(get_handler=endless_handler)
        self._install_service(session, max_pages=3, per_page=1)

        resp = self.client.get("/api/repositories")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["count"], 3)
        self.assertEqual(len(session.calls), 3)

        # Circular Link header stops as soon as URL repeats
        app_module.clear_caches()
        loop_url = "https://api.github.com/users/synthetic-dev/repos?page=2"
        circular_session = FakeSession(
            get_handler=lambda url, **kw: FakeResponse(
                [make_repo(1, "r-loop")],
                200,
                headers={"Link": f'<{loop_url}>; rel="next"'},
                links={"next": {"url": loop_url, "rel": "next"}},
            )
        )
        self._install_service(circular_session, max_pages=10, per_page=1)
        r_loop = self.client.get("/api/repositories")
        self.assertEqual(r_loop.status_code, 200)
        self.assertEqual(len(circular_session.calls), 2)

    def test_timeouts_enforced_and_timeout_errors_return_504_without_poisoning_cache(self):
        # Verify timeout kwarg is passed on every upstream endpoint
        readme_b64 = base64.b64encode(b"# Synthetic README\nHello").decode("ascii")

        def ok_get(url, headers=None, params=None, timeout=None):
            if url.endswith("/languages"):
                return FakeResponse({"Python": 4200}, 200)
            if url.endswith("/readme"):
                return FakeResponse(
                    {
                        "path": "README.md",
                        "size": 24,
                        "content": readme_b64,
                        "download_url": "https://raw.githubusercontent.com/synthetic-dev/alpha/main/README.md",
                    },
                    200,
                )
            return FakeResponse(make_sample_repos()[:2], 200)

        def ok_post(url, json=None, headers=None, timeout=None):
            return FakeResponse(
                {"data": {"user": {"pinnedItems": {"totalCount": 0, "edges": []}}}}, 200
            )

        session = FakeSession(get_handler=ok_get, post_handler=ok_post)
        self._install_service(session, timeout=6.5)

        self.assertEqual(self.client.get("/api/repositories").status_code, 200)
        self.assertEqual(self.client.get("/api/repositories/alpha/languages").status_code, 200)
        self.assertEqual(self.client.get("/api/repositories/alpha/readme").status_code, 200)
        self.assertEqual(self.client.get("/api/pinned").status_code, 200)
        self.assertEqual(len(session.calls), 4)
        self.assertTrue(all(c["timeout"] == 6.5 for c in session.calls))

        # Now verify Timeout raises 504 on every endpoint and does not populate cache
        app_module.clear_caches()

        def timeout_get(url, headers=None, params=None, timeout=None):
            raise requests.exceptions.Timeout("simulated timeout")

        def timeout_post(url, json=None, headers=None, timeout=None):
            raise requests.exceptions.Timeout("simulated graphql timeout")

        timeout_session = FakeSession(get_handler=timeout_get, post_handler=timeout_post)
        self._install_service(timeout_session, timeout=3.0)

        for path in [
            "/api/repositories",
            "/api/featured",
            "/api/pinned",
            "/api/repositories/alpha/languages",
            "/api/repositories/alpha/readme",
        ]:
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 504, msg=f"Expected 504 for {path}")
            self.assertIn("error", resp.get_json())

        self.assertFalse(app_module.repo_cache.is_valid())
        self.assertFalse(app_module.pinned_cache.is_valid())

    def test_pinned_caching_empty_and_null_user_safety(self):
        pinned_node = {
            "id": "R_1",
            "name": "pinned-one",
            "nameWithOwner": "synthetic-dev/pinned-one",
            "description": None,
            "url": "https://github.com/synthetic-dev/pinned-one",
            "homepageUrl": "https://example.invalid",
            "stargazerCount": 42,
            "forkCount": 3,
            "isPrivate": False,
            "isFork": False,
            "isArchived": False,
            "createdAt": "2024-01-01T00:00:00Z",
            "updatedAt": "2026-01-10T00:00:00Z",
            "pushedAt": "2026-01-10T00:00:00Z",
            "primaryLanguage": {"name": "Python", "color": "#3572A5"},
            "languages": {"edges": [{"node": {"name": "Python"}, "size": 1000}]},
            "repositoryTopics": {"edges": [{"node": {"topic": {"name": "flask"}}}]},
        }
        session = FakeSession(
            post_handler=lambda url, **kw: FakeResponse(
                {
                    "data": {
                        "user": {
                            "pinnedItems": {
                                "totalCount": 1,
                                "edges": [{"node": pinned_node}],
                            }
                        }
                    }
                },
                200,
            )
        )
        self._install_service(session)

        r1 = self.client.get("/api/pinned")
        self.assertEqual(r1.status_code, 200)
        b1 = r1.get_json()
        self.assertFalse(b1["cached"])
        self.assertEqual(b1["count"], 1)
        self.assertEqual(b1["pinned_repositories"][0]["description"], "No description available")

        for _ in range(4):
            rn = self.client.get("/api/pinned")
            self.assertTrue(rn.get_json()["cached"])
        self.assertEqual(len(session.calls), 1)

        # Force refresh fetches again
        r_ref = self.client.get("/api/pinned?force_refresh=true")
        self.assertFalse(r_ref.get_json()["cached"])
        self.assertEqual(len(session.calls), 2)

        # Empty / null user GraphQL response does not crash and caches []
        app_module.clear_caches()
        null_user_session = FakeSession(
            post_handler=lambda url, **kw: FakeResponse({"data": {"user": None}}, 200)
        )
        self._install_service(null_user_session)
        r_null1 = self.client.get("/api/pinned")
        r_null2 = self.client.get("/api/pinned")
        self.assertEqual(r_null1.status_code, 200)
        self.assertEqual(r_null1.get_json()["count"], 0)
        self.assertFalse(r_null1.get_json()["cached"])
        self.assertTrue(r_null2.get_json()["cached"])
        self.assertEqual(len(null_user_session.calls), 1)

    def test_ttl_expiration_force_refresh_and_query_validation(self):
        repos = make_sample_repos()
        session = FakeSession(get_handler=make_paginated_repo_handler(repos))
        self._install_service(session)

        # Invalid params fail fast with 400 before hitting GitHub
        for bad_path in [
            "/api/repositories?sort=stars",
            "/api/repositories?direction=sideways",
            "/api/repositories?limit=-1",
            "/api/repositories?limit=abc",
            "/api/featured?limit=-2",
            "/api/featured?limit=xyz",
        ]:
            resp = self.client.get(bad_path)
            self.assertEqual(resp.status_code, 400, msg=f"Expected 400 for {bad_path}")
        self.assertEqual(len(session.calls), 0)

        # Populate cache
        r1 = self.client.get("/api/repositories")
        self.assertFalse(r1.get_json()["cached"])
        self.assertEqual(len(session.calls), 1)

        # Before TTL expires -> cache hit
        self.now += 1799.0
        r2 = self.client.get("/api/repositories")
        self.assertTrue(r2.get_json()["cached"])
        self.assertEqual(len(session.calls), 1)

        # After TTL expires -> cache miss & refresh
        self.now += 2.0
        r3 = self.client.get("/api/repositories")
        self.assertFalse(r3.get_json()["cached"])
        self.assertEqual(len(session.calls), 2)

        # force_refresh bypasses valid cache
        r4 = self.client.get("/api/repositories?force_refresh=true")
        self.assertFalse(r4.get_json()["cached"])
        self.assertEqual(len(session.calls), 3)

        # Featured force_refresh also refreshes shared cache
        r5 = self.client.get("/api/featured?force_refresh=true")
        self.assertFalse(r5.get_json()["cached"])
        self.assertEqual(len(session.calls), 4)

    def test_upstream_errors_404_readme_and_direct_service_compatibility(self):
        # ConnectionError -> 502 and cache remains clean
        def conn_err_get(url, **kw):
            raise requests.exceptions.ConnectionError("offline")

        def gql_err_post(url, **kw):
            return FakeResponse({"errors": [{"message": "forbidden"}]}, 200)

        err_session = FakeSession(get_handler=conn_err_get, post_handler=gql_err_post)
        self._install_service(err_session)

        self.assertEqual(self.client.get("/api/repositories").status_code, 502)
        self.assertEqual(self.client.get("/api/featured").status_code, 502)
        self.assertEqual(self.client.get("/api/pinned").status_code, 502)
        self.assertFalse(app_module.repo_cache.is_valid())
        self.assertFalse(app_module.pinned_cache.is_valid())

        # 404 README returns HTTP 404 with readme=None
        not_found_session = FakeSession(
            get_handler=lambda url, **kw: FakeResponse({"message": "Not Found"}, 404)
        )
        self._install_service(not_found_session)
        r_404 = self.client.get("/api/repositories/missing/readme")
        self.assertEqual(r_404.status_code, 404)
        self.assertIsNone(r_404.get_json()["readme"])

        # Direct GitHubService.fetch_repositories preserves filtering/sorting and defensive copy
        repos = make_sample_repos()
        ok_session = FakeSession(get_handler=make_paginated_repo_handler(repos))
        self._install_service(ok_session)
        direct = app_module.github_service.fetch_repositories(
            filter_forks=True, filter_languages=["Python"], sort="full_name", direction="asc"
        )
        self.assertEqual([r["name"] for r in direct], ["alpha-api", "Zeta-CLI"])

        # Defensive copy: mutating cached response does not corrupt subsequent reads
        canonical, used_cache, _ = app_module.get_cached_repositories()
        self.assertFalse(used_cache)
        out1 = app_module.filter_and_sort_repositories(canonical)
        out1[0]["topics"].append("mutated")
        out2 = app_module.filter_and_sort_repositories(canonical)
        self.assertNotIn("mutated", out2[0]["topics"])


if __name__ == "__main__":
    unittest.main()
