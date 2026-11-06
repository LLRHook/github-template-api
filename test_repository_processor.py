"""Offline parity and native/API integration tests. No credentials or .env reads."""

from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_app import APITestCase, api, github_response, repository
from repository_processor import RepositoryProcessor, RepositoryProcessingError


def legacy_repositories(repos, filter_forks=True, languages=()):
    """Test-only oracle for the original Python successful-response contract."""
    languages = {lang.strip().lower() for lang in languages if lang.strip()}
    result = []
    for repo in repos:
        if filter_forks and repo.get('fork', False):
            continue
        if languages and (repo.get('language') or '').lower() not in languages:
            continue
        result.append({
            'id': repo['id'], 'name': repo['name'], 'full_name': repo['full_name'],
            'description': repo.get('description', ''), 'url': repo['html_url'],
            'clone_url': repo['clone_url'], 'language': repo.get('language'),
            'stars': repo['stargazers_count'], 'forks': repo['forks_count'],
            'created_at': repo['created_at'], 'updated_at': repo['updated_at'],
            'pushed_at': repo['pushed_at'], 'topics': repo.get('topics', []),
            'is_private': repo['private'], 'homepage': repo.get('homepage'),
            'archived': repo.get('archived', False),
        })
    return result


def legacy_featured(repos, limit):
    return [{
        'name': repo['name'],
        'description': repo['description'] or 'No description available',
        'url': repo['url'], 'language': repo['language'], 'stars': repo['stars'],
        'topics': repo['topics'][:5], 'last_updated': repo['updated_at'],
    } for repo in sorted(repos, key=lambda row: (row['stars'], row['updated_at']),
                         reverse=True)[:limit]]


def parity_fixtures():
    rng = random.Random(1729)
    repos = []
    for i in range(120):
        repo = repository(
            f'project-{i}-世界', language=rng.choice(('Python', 'JavaScript', 'C++', 'İ', 'ΟΣ', None, '')),
            fork=rng.choice((True, False)), stars=rng.randrange(8),
        )
        repo['id'] = 2 ** 53 + i
        repo['description'] = rng.choice((None, '', 'Synthetic "description"\n世界\0'))
        repo['updated_at'] = f'2026-10-{rng.randrange(1, 29):02d}T00:00:00Z'
        repo['pushed_at'] = rng.choice((None, repo['updated_at']))
        if i % 3:
            repo.update(
                topics=[f'topic-{j}' for j in range(rng.randrange(9))],
                homepage=rng.choice((None, '', 'https://example.com')),
                archived=bool(i % 2),
            )
        if i % 7 == 0:
            repo.pop('description')
        repos.append(repo)
    return repos


class NativeParityTests(unittest.TestCase):
    def setUp(self):
        self.processor = RepositoryProcessor()

    def test_rest_matches_original_projection_for_16_filter_combinations(self):
        repos = parity_fixtures()
        for forks in (True, False):
            for languages in ([], ['Python'], ['PYTHON', ' python ', ''], ['JavaScript', 'C++'],
                              ['İ'], ['ΟΣ'], ['no-match'], ['\x1cPython\x1f']):
                with self.subTest(filter_forks=forks, languages=languages):
                    actual = self.processor.process(
                        'repositories', repos, filter_forks=forks, languages=languages,
                    )
                    self.assertEqual(actual, legacy_repositories(repos, forks, languages))

    def test_featured_matches_original_ranking_projection_and_limits_for_12_cases(self):
        normalized = legacy_repositories(parity_fixtures())
        for repos in (normalized, list(reversed(normalized))):
            for limit in (0, 1, 6, 120, 121, 10 ** 100):
                with self.subTest(limit=limit, reversed=repos is not normalized):
                    actual = self.processor.process('featured', repos, limit=min(limit, len(repos)))
                    self.assertEqual(actual, legacy_featured(repos, limit))

    def test_native_library_is_reentrant_across_concurrent_batches(self):
        def process(i):
            repo = repository(f'parallel-{i}-世界')
            return self.processor.process('repositories', [repo], filter_forks=True, languages=[])

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(process, range(100)))
        self.assertEqual([result[0]['name'] for result in results],
                         [f'parallel-{i}-世界' for i in range(100)])

    def test_nullable_dates_preserve_original_projection_and_featured_ranking(self):
        for field in ('created_at', 'updated_at', 'pushed_at'):
            fixtures = [dict(repository('first'), **{field: None}),
                        dict(repository('second'), **{field: None})]
            with self.subTest(field=field):
                normalized = self.processor.process(
                    'repositories', fixtures, filter_forks=True, languages=[],
                )
                self.assertEqual(normalized, legacy_repositories(fixtures))
                self.assertEqual(self.processor.process('featured', normalized, limit=2),
                                 legacy_featured(normalized, 2))
        fixtures = [dict(repository('unknown', stars=1), updated_at=None),
                    repository('known', stars=2)]
        normalized = legacy_repositories(fixtures)
        self.assertEqual(self.processor.process('featured', normalized, limit=2),
                         legacy_featured(normalized, 2))

    def test_invalid_native_inputs_are_safe_errors(self):
        cases = (
            dict(operation='unknown', repositories=[]),
            dict(operation='repositories', repositories={}, filter_forks=True, languages=[]),
            dict(operation='repositories', repositories=[None], filter_forks=True, languages=[]),
            dict(operation='featured', repositories=[{}], limit=1),
            dict(operation='featured', repositories=[], limit=-1),
        )
        for case in cases:
            with self.subTest(case=case), self.assertRaisesRegex(
                RepositoryProcessingError, '^Invalid response from GitHub$',
            ):
                self.processor.process(**case)

    def test_missing_library_requires_build_instead_of_using_a_python_fallback(self):
        with tempfile.TemporaryDirectory(prefix='repository-processor-missing-') as directory:
            with self.assertRaisesRegex(RuntimeError, 'scripts/build_processor.py'):
                RepositoryProcessor(Path(directory) / 'missing-library')

    def test_incompatible_abi_is_rejected_before_processing(self):
        with patch('repository_processor.ctypes.CDLL') as loader:
            loader.return_value.repository_processor_abi_version.return_value = 999
            with self.assertRaisesRegex(RuntimeError, 'scripts/build_processor.py'):
                RepositoryProcessor()

    def test_native_response_is_freed_even_if_the_envelope_cannot_be_decoded(self):
        for data in (b'not json', b'{}', b'{"data":{}}', b'{"error":"private detail"}'):
            with self.subTest(data=data):
                buffer = ctypes.create_string_buffer(data)
                with patch.object(self.processor, '_process', return_value=ctypes.addressof(buffer)), \
                        patch.object(self.processor, '_free') as free:
                    with self.assertRaisesRegex(RepositoryProcessingError, '^Invalid response from GitHub$'):
                        self.processor.process('repositories', [])
                    free.assert_called_once_with(ctypes.addressof(buffer))

    def test_application_loads_staged_library_from_a_different_working_directory(self):
        root = Path(__file__).resolve().parent
        code = (
            "from unittest.mock import patch\n"
            "with patch('dotenv.load_dotenv', return_value=False):\n"
            " import app\n"
            " print(app.process_repository_data('repositories', [], filter_forks=True, languages=[]))\n"
        )
        with tempfile.TemporaryDirectory(prefix='repository-processor-import-') as directory:
            env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'WINDIR') if key in os.environ}
            env.update(PYTHONPATH=str(root), GITHUB_TOKEN='test-token', GITHUB_USERNAME='octocat',
                       HOME=directory, USERPROFILE=directory)
            result = subprocess.run([sys.executable, '-c', code], cwd=directory, env=env,
                                    capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '[]')


class NativeAPIIntegrationTests(APITestCase):
    def test_nullable_dates_succeed_on_repository_and_featured_routes(self):
        for field in ('created_at', 'updated_at', 'pushed_at'):
            fixture = dict(repository('nullable'), **{field: None})
            self.get.return_value = github_response([fixture])
            with self.subTest(field=field, route='repositories'):
                response = self.client.get('/api/repositories?force_refresh=true')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()['repositories'], legacy_repositories([fixture]))
            with self.subTest(field=field, route='featured'):
                response = self.client.get('/api/featured')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()['featured_repositories'],
                                 legacy_featured(legacy_repositories([fixture]), 6))

    def test_all_pages_use_one_native_batch_and_keep_the_configured_github_endpoint(self):
        self.get.side_effect = [
            github_response([repository('one')], headers={
                'Link': '<https://untrusted.example/repos?page=999>; rel="next"',
            }),
            github_response([repository('two'), repository('fork', fork=True)]),
        ]
        with patch.object(api.repository_processor, 'process', wraps=api.repository_processor.process) as process:
            response = self.client.get('/api/repositories?languages=PYTHON&limit=1')
            self.assertEqual(response.status_code, 200)
            process.assert_called_once()
            self.assertEqual(process.call_args.args[0], 'repositories')
            self.assertEqual(len(process.call_args.args[1]), 3)
            cached = self.client.get('/api/repositories?languages=python&limit=10').get_json()
            self.assertTrue(cached['cached'])
            self.assertEqual(process.call_count, 1)
        self.assertEqual([repo['name'] for repo in cached['repositories']], ['one', 'two'])
        self.assertEqual([call.args[0] for call in self.get.call_args_list],
                         ['https://api.github.com/users/octocat/repos'] * 2)
        self.assertEqual([call.kwargs['params']['page'] for call in self.get.call_args_list], [1, 2])

    def test_every_sort_keeps_upstream_order_and_query_parameters(self):
        for sort in ('updated', 'created', 'pushed', 'full_name'):
            with self.subTest(sort=sort):
                self.get.return_value = github_response([repository('z'), repository('a')])
                response = self.client.get('/api/repositories', query_string={'sort': sort})
                self.assertEqual(response.status_code, 200)
                self.assertEqual([repo['name'] for repo in response.get_json()['repositories']], ['z', 'a'])
                self.assertEqual(self.get.call_args.kwargs['params'], {
                    'type': 'owner', 'sort': sort, 'direction': 'desc', 'per_page': 100, 'page': 1,
                })

    def test_malformed_later_page_never_populates_the_cache(self):
        self.get.side_effect = [
            github_response([repository()], headers={'Link': '<https://example.com>; rel="next"'}),
            github_response([None]),
        ]
        response = self.client.get('/api/repositories')
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json(), {'error': 'Invalid response from GitHub'})
        self.assertIsNone(api.repo_cache['data'])

    def test_malformed_rows_on_refresh_preserve_previous_success_without_exposing_payloads(self):
        self.get.return_value = github_response([repository('cached')])
        self.client.get('/api/repositories')
        invalid_repos = [None, [], {}, dict(repository(), name={'private': 'detail'}),
                         dict(repository(), topics=[1]), dict(repository(), stargazers_count=-1)]
        for repo in invalid_repos:
            with self.subTest(repo=repo):
                self.get.return_value = github_response([repo])
                response = self.client.get('/api/repositories?force_refresh=true')
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.get_json(), {'error': 'Invalid response from GitHub'})
                cached = self.client.get('/api/repositories').get_json()
                self.assertTrue(cached['cached'])
                self.assertEqual(cached['repositories'][0]['name'], 'cached')

    def test_rate_limit_failures_remain_sanitized_gateway_errors(self):
        self.get.return_value = github_response({'message': 'private rate limit detail'}, 429)
        self.post.return_value = github_response({'message': 'private rate limit detail'}, 429)
        for endpoint in ('/api/repositories', '/api/featured', '/api/pinned',
                         '/api/repositories/example/readme', '/api/repositories/example/languages'):
            with self.subTest(endpoint=endpoint):
                response = self.client.get(endpoint)
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.get_json(), {'error': 'GitHub API request failed'})
        self.assertIsNone(api.repo_cache['data'])

    def test_featured_uses_native_ranking_projection_and_stable_ties(self):
        fixtures = [repository('first', stars=3), repository('second', stars=3),
                    repository('newer', stars=3), repository('fork', stars=99, fork=True)]
        fixtures[0]['topics'] = list('abcdefg')
        fixtures[2]['updated_at'] = '2026-11-01T00:00:00Z'
        self.get.return_value = github_response(fixtures)
        with patch.object(api.repository_processor, 'process', wraps=api.repository_processor.process) as process:
            response = self.client.get('/api/featured?limit=3')
            self.assertEqual([call.args[0] for call in process.call_args_list], ['repositories', 'featured'])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'featured_repositories': legacy_featured(legacy_repositories(fixtures), 3), 'count': 3,
        })

    def test_python_positive_integer_limit_and_boolean_contract_is_preserved(self):
        self.get.return_value = github_response([repository('fork', fork=True), repository('owned')])
        response = self.client.get('/api/repositories', query_string={
            'include_forks': ' TrUe ', 'force_refresh': ' FALSE ', 'limit': '١_٠',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['count'], 2)
        featured = self.client.get('/api/featured', query_string={'limit': str(10 ** 100)})
        self.assertEqual(featured.status_code, 200)
        self.assertEqual(featured.get_json()['count'], 1)


if __name__ == '__main__':
    unittest.main()
