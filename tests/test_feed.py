"""Exercise the public feed through Flask with a deterministic HTTP session."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

import requests

import app
from test_portfolio_api import FakeResponse, FakeSession, make_repo


FEED = "/api/portfolio"


class PublicPortfolioTests(TestCase):
    def setUp(self):
        self.now = 0
        self.start = datetime(2030, 1, 2, tzinfo=timezone.utc)
        self.rows = [
            make_repo(1, 'first', stars=4, language=None),
            make_repo(2, 'second', stars=6, description='Rock & roll <one>'),
            make_repo(3, 'third', stars=6, description='  Latest  '),
            make_repo(4, 'archived', stars=8, archived=True),
            make_repo(5, 'forked', stars=99, fork=True),
            make_repo(6, 'private', private=True),
            make_repo(7, 'no-copy', description='  '),
            make_repo(8, 'Synthetic-Dev', stars=200),
        ]
        self.http = FakeSession(get_handler=lambda *a, **k: FakeResponse(self.rows))
        self.service = app.GitHubService(None, 'synthetic-dev', session=self.http)
        self.cache = app.TTLCache(20, lambda: self.now, stale_seconds=25,
                                  wall_clock=lambda: self.start + timedelta(seconds=self.now))
        self.client = app.app.test_client()
        env = patch.multiple(app, github_service=self.service, repo_cache=self.cache)
        env.start()
        self.addCleanup(env.stop)

    def test_public_rest_does_not_require_a_token_or_request_graphql(self):
        self.assertNotIn('Authorization', self.service.headers)
        self.assertEqual(self.client.get('/api/pinned').status_code, 503)
        self.assertFalse(self.http.calls)
        self.assertEqual(self.client.get(FEED).status_code, 200)
        for path in ('/api/featured', '/api/repositories'):
            self.assertTrue(self.client.get(path).json['cached'])
        self.assertEqual(len(self.http.calls), 1)

    def test_omits_unavailable_projects_and_keeps_only_card_fields(self):
        data = self.client.get(FEED).json
        self.assertEqual([row['name'] for row in data['projects']], ['third', 'second', 'first'])
        self.assertEqual(data['count'], 3)
        self.assertFalse(data['stale'])
        self.assertEqual(data['projects'][0], {
            'name': 'third', 'description': 'Latest', 'stars': 6,
            'language': 'Python', 'url': 'https://github.com/synthetic-dev/third',
        })

    def test_explicit_choices_keep_order_across_parameters_case_and_duplicates(self):
        data = self.client.get(FEED + '?select=FIRST,Third&select=first,second&limit=2').json
        self.assertEqual([p['name'] for p in data['projects']], ['first', 'third'])
        self.assertEqual(self.client.get(FEED + '?limit=0').json['projects'], [])
        for hidden in ('missing', 'private', 'forked', 'archived', 'no-copy', 'synthetic-dev'):
            response = self.client.get(FEED + '?select=first,' + hidden)
            self.assertEqual(response.status_code, 422)
            self.assertTrue(response.cache_control.no_store)
        self.assertEqual(len(self.http.calls), 1)

    def test_invalid_choices_stop_before_refresh(self):
        many = ','.join('name-' + str(index) for index in range(13))
        for query in ('select=.', 'select=first,,second', 'select=first/other', 'select=' + many,
                      'limit=-1', 'limit=13', 'limit=text', 'select=', 'format=xml'):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(FEED + '?' + query).status_code, 400)
        self.assertFalse(self.http.calls)

    def test_portable_copy_shows_escaped_content_and_absolute_source_links(self):
        response = self.client.get(FEED + '?format=html&select=second,first')
        self.assertEqual(response.mimetype, 'text/html')
        html = response.get_data(as_text=True)
        self.assertIn('Rock &amp; roll &lt;one&gt;', html)
        self.assertIn('href="https://github.com/synthetic-dev/second"', html)
        self.assertIn('Unspecified', html)
        self.assertNotIn('<script', html)
        self.assertNotIn('<img', html)
        self.assertNotIn('clone_url', html)
        self.assertLess(html.index('/second"'), html.index('/first"'))

    def test_fresh_revalidation_is_bodyless_and_distinguishes_representation_and_choice(self):
        first = self.client.get(FEED)
        self.assertTrue(first.cache_control.no_cache)
        headers = {'If-None-Match': first.headers['ETag']}
        unchanged = self.client.get(FEED, headers=headers)
        self.assertEqual((unchanged.status_code, unchanged.data), (304, b''))
        html = self.client.get(FEED + '?format=html', headers=headers)
        self.assertEqual(html.status_code, 200)
        self.assertNotEqual(html.headers['ETag'], first.headers['ETag'])
        limited = self.client.get(FEED + '?select=third', headers=headers)
        self.assertEqual(limited.status_code, 200)
        self.assertEqual(len(self.http.calls), 1)

    def test_stale_warning_and_partial_failure_are_never_cached(self):
        first = self.client.get(FEED)
        self.now = 21
        self.http._get_handler = lambda *a, **k: FakeResponse([], 503)
        stale = self.client.get(FEED, headers={'If-None-Match': first.headers['ETag']})
        self.assertEqual(stale.status_code, 200)
        self.assertTrue(stale.json['stale'])
        self.assertEqual(stale.json['last_updated'], first.json['last_updated'])
        self.assertNotIn('ETag', stale.headers)
        self.assertTrue(stale.cache_control.no_store)
        self.assertIn(b'last complete list', self.client.get(FEED + '?format=html').data)
        self.cache.clear()
        self.service.per_page = self.service.max_pages = 1
        self.http._get_handler = lambda *a, **k: FakeResponse(self.rows[:1])
        partial = self.client.get(FEED)
        self.assertEqual(partial.status_code, 502)
        self.assertTrue(partial.cache_control.no_store)
        self.assertNotIn('projects', partial.json)

    def test_replaced_snapshot_rebuilds_the_ranking_and_name_index(self):
        self.assertEqual(self.client.get(FEED).json['projects'][0]['name'], 'third')
        self.assertEqual(self.client.get(FEED + '?select=first').status_code, 200)
        self.rows = [make_repo(11, 'fresh')]
        self.now = 22
        self.assertEqual(self.client.get(FEED).json['projects'][0]['name'], 'fresh')
        self.assertEqual(self.client.get(FEED + '?select=first').status_code, 422)
        self.assertEqual(self.client.get('/api/featured').json['count'], 1)
        self.assertEqual(len(self.http.calls), 2)

    def test_cold_timeout_returns_a_noncacheable_error(self):
        def timeout(*args, **kwargs):
            raise requests.Timeout()
        self.http._get_handler = timeout
        response = self.client.get(FEED)
        self.assertEqual(response.status_code, 504)
        self.assertTrue(response.cache_control.no_store)

    def test_empty_is_distinct_from_unavailable(self):
        self.rows = []
        self.assertEqual(self.client.get(FEED).json['projects'], [])
        self.assertIn(b'No projects', self.client.get(FEED + '?format=html').data)
        with patch.object(app, 'github_service', None):
            self.assertEqual(self.client.get(FEED).status_code, 503)

    def test_order_can_be_reused_across_limits_languages_and_threads(self):
        self.client.get(FEED)
        def call(index):
            path = ('/api/repositories?languages=Python&limit=1' if index % 2 else
                    '/api/repositories?languages=Python&limit=3')
            with app.app.test_client() as client:
                return client.get(path).json['count']
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(call, range(12))), [3, 1] * 6)
        self.assertEqual(len(self.http.calls), 1)
        # A new language filter must not allocate another ranking.
        self.client.get('/api/repositories?languages=Go')
        published = self.cache.read(lambda: [], owner=(self.service, self.service.username))
        self.assertEqual(len(published._views), 2)

    def test_copies_only_requested_records_and_keeps_date_ties_stable(self):
        rows = [app._normalize_repo(make_repo(i, f'item-{i}', topics=['example'],
                pushed_at=None if i % 2 else '2025-01-01T00:00:00Z')) for i in range(10)]
        ranking = app.Snapshot(rows, self.start)
        with patch.object(app, '_to_public_repo', wraps=app._to_public_repo) as project:
            subset = app.filter_and_sort_repositories(ranking, sort='pushed', limit=3)
            self.assertEqual(project.call_count, 3)
        self.assertEqual([row['id'] for row in subset], [8, 6, 4])
        subset[0]['topics'].append('new')
        self.assertEqual(rows[8]['topics'], ['example'])
        asc = app.filter_and_sort_repositories(ranking, sort='pushed', direction='asc', limit=10**100)
        self.assertEqual([row['id'] for row in asc], [0, 2, 4, 6, 8, 1, 3, 5, 7, 9])
