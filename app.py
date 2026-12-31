from flask import Flask, jsonify, request
from flask_cors import CORS
import base64
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from dotenv import load_dotenv
import requests

# Load environment variables
load_dotenv()

# Initialize Flask app
app = Flask(__name__)
CORS(app)  # Enable CORS for frontend integration

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _parse_positive_float(value, default):
    try:
        parsed = float(value)
        return parsed if parsed > 0 else default
    except (TypeError, ValueError):
        return default


def _parse_positive_int(value, default):
    try:
        parsed = int(value)
        return parsed if parsed > 0 else default
    except (TypeError, ValueError):
        return default


# GitHub API configuration
GITHUB_TOKEN = os.getenv('GITHUB_TOKEN')
GITHUB_USERNAME = os.getenv('GITHUB_USERNAME')
GITHUB_API_BASE = 'https://api.github.com'
DEFAULT_REQUEST_TIMEOUT = _parse_positive_float(os.getenv('GITHUB_API_TIMEOUT'), 10.0)
DEFAULT_MAX_PAGES = _parse_positive_int(os.getenv('GITHUB_MAX_PAGES'), 20)
DEFAULT_CACHE_TTL_SECONDS = _parse_positive_int(os.getenv('CACHE_TTL_SECONDS'), 30 * 60)
REPOS_PER_PAGE = 100

VALID_SORTS = ('updated', 'created', 'pushed', 'full_name')
VALID_DIRECTIONS = ('asc', 'desc')

PUBLIC_REPO_FIELDS = (
    'id',
    'name',
    'full_name',
    'description',
    'url',
    'clone_url',
    'language',
    'stars',
    'forks',
    'created_at',
    'updated_at',
    'pushed_at',
    'topics',
    'is_private',
    'homepage',
    'archived',
)


class GitHubAPIError(Exception):
    """Raised when an upstream GitHub API request fails."""


class GitHubTimeoutError(GitHubAPIError):
    """Raised when an upstream GitHub API request times out."""


class TTLCache:
    """Thread-safe in-memory TTL cache that properly caches empty values (e.g. [])."""

    def __init__(self, ttl_seconds=DEFAULT_CACHE_TTL_SECONDS, clock=time.monotonic):
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._fetch_lock = threading.Lock()
        self._data = None
        self._last_updated = None
        self._expires_at = None

    @property
    def cache_duration(self):
        return timedelta(seconds=self.ttl_seconds)

    @property
    def last_updated(self):
        with self._lock:
            return self._last_updated

    def is_valid(self):
        with self._lock:
            return (
                self._data is not None
                and self._expires_at is not None
                and self._clock() < self._expires_at
            )

    def get(self):
        with self._lock:
            if (
                self._data is not None
                and self._expires_at is not None
                and self._clock() < self._expires_at
            ):
                return self._data, self._last_updated
            return None, None

    def set(self, data):
        now_dt = datetime.now()
        expires_at = self._clock() + self.ttl_seconds
        with self._lock:
            self._data = data
            self._last_updated = now_dt
            self._expires_at = expires_at
        return now_dt

    def clear(self):
        with self._lock:
            self._data = None
            self._last_updated = None
            self._expires_at = None

    def get_or_fetch(self, fetcher, force_refresh=False):
        """Return (data, used_cache, last_updated), avoiding duplicate refreshes."""
        if not force_refresh:
            cached_data, cached_updated = self.get()
            if cached_data is not None:
                return cached_data, True, cached_updated

        with self._fetch_lock:
            if not force_refresh:
                cached_data, cached_updated = self.get()
                if cached_data is not None:
                    return cached_data, True, cached_updated

            fresh_data = fetcher()
            updated_at = self.set(fresh_data)
            return fresh_data, False, updated_at


# Canonical caches for storing upstream GitHub data (in production, use Redis or similar)
repo_cache = TTLCache(ttl_seconds=DEFAULT_CACHE_TTL_SECONDS)
pinned_cache = TTLCache(ttl_seconds=DEFAULT_CACHE_TTL_SECONDS)


def clear_caches():
    """Clear all in-memory API caches."""
    repo_cache.clear()
    pinned_cache.clear()


def _normalize_repo(repo):
    """Normalize a GitHub REST repository object into a canonical internal record."""
    return {
        'id': repo['id'],
        'name': repo['name'],
        'full_name': repo['full_name'],
        'description': repo.get('description') or '',
        'url': repo['html_url'],
        'clone_url': repo['clone_url'],
        'language': repo.get('language'),
        'stars': repo['stargazers_count'],
        'forks': repo['forks_count'],
        'created_at': repo['created_at'],
        'updated_at': repo['updated_at'],
        'pushed_at': repo.get('pushed_at'),
        'topics': list(repo.get('topics') or []),
        'is_private': repo['private'],
        'homepage': repo.get('homepage'),
        'archived': repo.get('archived', False),
        'is_fork': bool(repo.get('fork', False)),
    }


def _to_public_repo(record):
    """Return a defensive public copy of a canonical repository record."""
    result = {field: record[field] for field in PUBLIC_REPO_FIELDS}
    result['topics'] = list(record['topics'])
    return result


def _normalize_language_filters(filter_languages):
    if not filter_languages:
        return None
    normalized = {
        lang.strip().lower()
        for lang in filter_languages
        if isinstance(lang, str) and lang.strip()
    }
    return normalized or None


def filter_and_sort_repositories(
    canonical_repos,
    filter_forks=True,
    filter_languages=None,
    sort='updated',
    direction='desc',
):
    """Filter and sort canonical repository records deterministically in memory."""
    sort_key = (sort or 'updated').strip().lower()
    if sort_key not in VALID_SORTS:
        raise ValueError(
            f"Invalid 'sort' parameter '{sort}'. Must be one of: {', '.join(VALID_SORTS)}"
        )

    sort_direction = (direction or 'desc').strip().lower()
    if sort_direction not in VALID_DIRECTIONS:
        raise ValueError(
            f"Invalid 'direction' parameter '{direction}'. Must be one of: {', '.join(VALID_DIRECTIONS)}"
        )

    allowed_languages = _normalize_language_filters(filter_languages)

    filtered = []
    for repo in canonical_repos:
        if filter_forks and repo.get('is_fork', False):
            continue

        if allowed_languages is not None:
            repo_language = (repo.get('language') or '').lower()
            if repo_language not in allowed_languages:
                continue

        filtered.append(repo)

    reverse = sort_direction == 'desc'

    if sort_key == 'full_name':
        sorted_repos = sorted(
            filtered,
            key=lambda r: ((r.get('full_name') or '').lower(), r['id']),
            reverse=reverse,
        )
    else:
        field_map = {
            'updated': 'updated_at',
            'created': 'created_at',
            'pushed': 'pushed_at',
        }
        field = field_map[sort_key]
        if reverse:
            sorted_repos = sorted(
                filtered,
                key=lambda r: (r.get(field) is not None, r.get(field) or '', r['id']),
                reverse=True,
            )
        else:
            sorted_repos = sorted(
                filtered,
                key=lambda r: (r.get(field) is None, r.get(field) or '', r['id']),
                reverse=False,
            )

    return [_to_public_repo(repo) for repo in sorted_repos]


def _parse_bool_param(name, default=False):
    raw = request.args.get(name)
    if raw is None:
        return default
    return raw.strip().lower() == 'true'


def _parse_limit_param(default=None):
    raw = request.args.get('limit')
    if raw is None or raw.strip() == '':
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError("Invalid 'limit' parameter: must be a non-negative integer")
    if value < 0:
        raise ValueError("Invalid 'limit' parameter: must be a non-negative integer")
    return value


def _parse_languages_param():
    values = [
        lang.strip()
        for raw in request.args.getlist('languages')
        for lang in raw.split(',')
        if lang.strip()
    ]
    return values or None


class GitHubService:
    """Service class for GitHub API interactions"""

    def __init__(
        self,
        token,
        username,
        timeout=DEFAULT_REQUEST_TIMEOUT,
        max_pages=DEFAULT_MAX_PAGES,
        per_page=REPOS_PER_PAGE,
        session=None,
    ):
        self.token = token
        self.username = username
        self.timeout = timeout
        self.max_pages = max_pages
        self.per_page = per_page
        self.session = session or requests.Session()
        self.headers = {
            'Authorization': f'token {token}',
            'Accept': 'application/vnd.github.v3+json',
            'User-Agent': 'GitHub-Template-API',
        }

    def fetch_all_repositories(self):
        """
        Fetch all owner repositories across all GitHub API pages.

        Follows RFC 5988 Link rel="next" headers when present and falls back to
        page-number pagination when Link headers are omitted, bounded by max_pages.
        """
        url = f"{GITHUB_API_BASE}/users/{self.username}/repos"
        page = 1
        params = {
            'type': 'owner',
            'sort': 'updated',
            'direction': 'desc',
            'per_page': self.per_page,
            'page': page,
        }

        all_repos = []
        seen_ids = set()
        visited_requests = set()

        try:
            for _ in range(self.max_pages):
                request_key = (url, tuple(sorted(params.items())) if params else ())
                if request_key in visited_requests:
                    logger.warning("Stopping pagination after encountering repeated URL: %s", url)
                    break
                visited_requests.add(request_key)

                response = self.session.get(
                    url,
                    headers=self.headers,
                    params=params,
                    timeout=self.timeout,
                )
                response.raise_for_status()

                page_repos = response.json()
                if not isinstance(page_repos, list):
                    raise GitHubAPIError("Unexpected GitHub repositories response format")

                for repo in page_repos:
                    if repo.get('private'):
                        continue
                    repo_id = repo['id']
                    if repo_id in seen_ids:
                        continue
                    seen_ids.add(repo_id)
                    all_repos.append(_normalize_repo(repo))

                next_link = (getattr(response, 'links', None) or {}).get('next', {}).get('url')
                if next_link:
                    if urlsplit(next_link)[:2] != urlsplit(GITHUB_API_BASE)[:2]:
                        raise GitHubAPIError("Unexpected GitHub pagination origin")
                    url = next_link
                    params = None
                    page += 1
                    continue

                headers = getattr(response, 'headers', None) or {}
                has_link_header = any(k.lower() == 'link' for k in headers.keys()) or bool(
                    getattr(response, 'links', None)
                )
                if has_link_header:
                    break

                if len(page_repos) < self.per_page:
                    break

                page += 1
                url = f"{GITHUB_API_BASE}/users/{self.username}/repos"
                params = {
                    'type': 'owner',
                    'sort': 'updated',
                    'direction': 'desc',
                    'per_page': self.per_page,
                    'page': page,
                }

            return all_repos

        except requests.exceptions.Timeout as e:
            logger.error("Timeout fetching repositories after %ss: %s", self.timeout, str(e))
            raise GitHubTimeoutError(f"Timed out fetching repositories from GitHub: {str(e)}") from e
        except requests.exceptions.RequestException as e:
            logger.error("Error fetching repositories: %s", str(e))
            raise GitHubAPIError(f"Failed to fetch repositories: {str(e)}") from e

    def fetch_repositories(
        self,
        filter_forks=True,
        filter_languages=None,
        sort='updated',
        direction='desc',
    ):
        """
        Fetch repositories from GitHub API and apply requested filtering and sorting.

        Args:
            filter_forks (bool): Exclude forked repositories
            filter_languages (list): Filter by programming languages
            sort (str): Sort order ('updated', 'created', 'pushed', 'full_name')
            direction (str): Sort direction ('desc' or 'asc')
        """
        canonical_repos = self.fetch_all_repositories()
        return filter_and_sort_repositories(
            canonical_repos,
            filter_forks=filter_forks,
            filter_languages=filter_languages,
            sort=sort,
            direction=direction,
        )

    def get_repository_languages(self, repo_name):
        """Get programming languages used in a specific repository"""
        try:
            url = f"{GITHUB_API_BASE}/repos/{self.username}/{repo_name}/languages"
            response = self.session.get(url, headers=self.headers, timeout=self.timeout)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.Timeout as e:
            logger.error("Timeout fetching languages for %s: %s", repo_name, str(e))
            raise GitHubTimeoutError(
                f"Timed out fetching languages for {repo_name}: {str(e)}"
            ) from e
        except requests.exceptions.RequestException as e:
            logger.error("Error fetching languages for %s: %s", repo_name, str(e))
            return {}

    def get_repository_readme(self, repo_name):
        """Get README content for a specific repository"""
        try:
            url = f"{GITHUB_API_BASE}/repos/{self.username}/{repo_name}/readme"
            response = self.session.get(url, headers=self.headers, timeout=self.timeout)
            if response.status_code == 404:
                return None
            response.raise_for_status()

            readme_data = response.json()

            # Decode README content from base64
            if 'content' in readme_data:
                content_base64 = readme_data['content']
                readme_content = base64.b64decode(content_base64).decode('utf-8')

                logger.info("Fetched README for %s (%d bytes)", repo_name, len(readme_content))

                return {
                    'path': readme_data.get('path'),
                    'size': readme_data.get('size'),
                    'content': readme_content,
                    'download_url': readme_data.get('download_url'),
                }
            else:
                logger.warning("No content found in README for %s", repo_name)
                return None

        except requests.exceptions.Timeout as e:
            logger.error("Timeout fetching README for %s: %s", repo_name, str(e))
            raise GitHubTimeoutError(
                f"Timed out fetching README for {repo_name}: {str(e)}"
            ) from e
        except requests.exceptions.RequestException as e:
            logger.error("Error fetching README for %s: %s", repo_name, str(e))
            return None

    def get_pinned_repositories(self):
        """Get pinned repositories using GitHub GraphQL API"""
        graphql_url = "https://api.github.com/graphql"

        query = """
        query($username: String!) {
            user(login: $username) {
                pinnedItems(first: 6, types: [REPOSITORY]) {
                    totalCount
                    edges {
                        node {
                            ... on Repository {
                                id
                                name
                                nameWithOwner
                                description
                                url
                                homepageUrl
                                stargazerCount
                                forkCount
                                isPrivate
                                isFork
                                isArchived
                                createdAt
                                updatedAt
                                pushedAt
                                primaryLanguage {
                                    name
                                    color
                                }
                                languages(first: 5, orderBy: {field: SIZE, direction: DESC}) {
                                    edges {
                                        node {
                                            name
                                        }
                                        size
                                    }
                                }
                                repositoryTopics(first: 10) {
                                    edges {
                                        node {
                                            topic {
                                                name
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        """

        graphql_headers = {
            'Authorization': f'Bearer {self.token}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        }

        try:
            response = self.session.post(
                graphql_url,
                json={
                    'query': query,
                    'variables': {'username': self.username},
                },
                headers=graphql_headers,
                timeout=self.timeout,
            )
            response.raise_for_status()

            data = response.json()

            if 'errors' in data:
                logger.error("GraphQL errors: %s", data['errors'])
                for error in data['errors']:
                    message = (error.get('message') or '').lower()
                    if 'insufficient' in message or 'forbidden' in message:
                        logger.error("Token permissions issue: Your GitHub token may need additional scopes.")
                        logger.error("Required scopes: public_repo, read:user")
                        logger.error("Visit: https://github.com/settings/tokens to update your token")
                raise GitHubAPIError(f"GitHub GraphQL returned errors: {data['errors']}")

            user_data = (data.get('data') or {}).get('user') or {}
            pinned_items = user_data.get('pinnedItems') or {}

            logger.info("Found %s pinned repositories", pinned_items.get('totalCount', 0))

            pinned_repos = []
            for edge in pinned_items.get('edges') or []:
                if not edge or not edge.get('node'):
                    continue
                repo = edge['node']

                topics = [
                    topic_edge['node']['topic']['name']
                    for topic_edge in (repo.get('repositoryTopics') or {}).get('edges') or []
                    if topic_edge and topic_edge.get('node') and topic_edge['node'].get('topic')
                ]

                languages = {
                    lang_edge['node']['name']: lang_edge['size']
                    for lang_edge in (repo.get('languages') or {}).get('edges') or []
                    if lang_edge and lang_edge.get('node')
                }

                primary_language = repo.get('primaryLanguage') or {}

                repo_data = {
                    'id': repo['id'],
                    'name': repo['name'],
                    'full_name': repo['nameWithOwner'],
                    'description': repo.get('description') or '',
                    'url': repo['url'],
                    'homepage': repo.get('homepageUrl'),
                    'language': primary_language.get('name'),
                    'language_color': primary_language.get('color'),
                    'stars': repo['stargazerCount'],
                    'forks': repo['forkCount'],
                    'created_at': repo['createdAt'],
                    'updated_at': repo['updatedAt'],
                    'pushed_at': repo['pushedAt'],
                    'topics': topics,
                    'languages': languages,
                    'is_private': repo['isPrivate'],
                    'is_fork': repo['isFork'],
                    'archived': repo['isArchived'],
                    'is_pinned': True,
                }

                pinned_repos.append(repo_data)

            return pinned_repos

        except requests.exceptions.Timeout as e:
            logger.error("Timeout fetching pinned repositories: %s", str(e))
            raise GitHubTimeoutError(f"Timed out fetching pinned repositories from GitHub: {str(e)}") from e
        except requests.exceptions.RequestException as e:
            logger.error("Error fetching pinned repositories: %s", str(e))
            raise GitHubAPIError(f"Failed to fetch pinned repositories: {str(e)}") from e


# Initialize GitHub service
github_service = None
if GITHUB_TOKEN and GITHUB_USERNAME:
    github_service = GitHubService(GITHUB_TOKEN, GITHUB_USERNAME)


def is_cache_valid():
    """Check if cached repository data is still valid."""
    return repo_cache.is_valid()


def get_cached_repositories(force_refresh=False):
    """Fetch or reuse the canonical owner repository list from repo_cache."""
    if force_refresh:
        logger.info("Force refreshing canonical repository cache from GitHub")
    elif repo_cache.is_valid():
        logger.info("Returning cached canonical repository data")
    else:
        logger.info("Fetching fresh canonical repository data from GitHub")

    return repo_cache.get_or_fetch(
        github_service.fetch_all_repositories,
        force_refresh=force_refresh,
    )


@app.route('/')
def health_check():
    """Health check endpoint"""
    return jsonify({
        'status': 'healthy',
        'service': 'GitHub Template API',
        'version': '1.0.0',
        'github_configured': github_service is not None,
    })


@app.route('/api/repositories', methods=['GET'])
def get_repositories():
    """
    Get GitHub repositories with optional filtering

    Query parameters:
    - include_forks: Include forked repositories (default: false)
    - languages: Comma-separated list of languages to filter by
    - sort: Sort order (updated, created, pushed, full_name)
    - direction: Sort direction (desc, asc; default: desc)
    - limit: Maximum number of repositories to return
    - force_refresh: Force refresh of cached data
    """

    if not github_service:
        return jsonify({
            'error': 'GitHub service not configured. Please set GITHUB_TOKEN and GITHUB_USERNAME environment variables.'
        }), 500

    try:
        include_forks = _parse_bool_param('include_forks', default=False)
        languages = _parse_languages_param()
        sort = (request.args.get('sort') or 'updated').strip().lower()
        direction = (request.args.get('direction') or 'desc').strip().lower()
        limit = _parse_limit_param(default=None)
        force_refresh = _parse_bool_param('force_refresh', default=False)

        # Validate sort/direction before potentially triggering an upstream refresh
        if sort not in VALID_SORTS:
            raise ValueError(
                f"Invalid 'sort' parameter '{sort}'. Must be one of: {', '.join(VALID_SORTS)}"
            )
        if direction not in VALID_DIRECTIONS:
            raise ValueError(
                f"Invalid 'direction' parameter '{direction}'. Must be one of: {', '.join(VALID_DIRECTIONS)}"
            )

        canonical_repos, used_cache, last_updated = get_cached_repositories(
            force_refresh=force_refresh
        )

        repos = filter_and_sort_repositories(
            canonical_repos,
            filter_forks=not include_forks,
            filter_languages=languages,
            sort=sort,
            direction=direction,
        )

        if limit is not None:
            repos = repos[:limit]

        return jsonify({
            'repositories': repos,
            'count': len(repos),
            'cached': used_cache,
            'last_updated': last_updated.isoformat() if last_updated else None,
        })

    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except GitHubTimeoutError as e:
        logger.error("Timeout in get_repositories: %s", str(e))
        return jsonify({'error': str(e)}), 504
    except GitHubAPIError as e:
        logger.error("Upstream GitHub error in get_repositories: %s", str(e))
        return jsonify({'error': str(e)}), 502
    except Exception as e:
        logger.error("Error in get_repositories: %s", str(e))
        return jsonify({'error': str(e)}), 500


@app.route('/api/repositories/<repo_name>/languages', methods=['GET'])
def get_repository_languages(repo_name):
    """Get programming languages used in a specific repository"""

    if not github_service:
        return jsonify({
            'error': 'GitHub service not configured'
        }), 500

    try:
        languages = github_service.get_repository_languages(repo_name)
        return jsonify({
            'repository': repo_name,
            'languages': languages,
        })
    except GitHubTimeoutError as e:
        logger.error("Timeout getting languages for %s: %s", repo_name, str(e))
        return jsonify({'error': str(e)}), 504
    except GitHubAPIError as e:
        logger.error("Upstream GitHub error getting languages for %s: %s", repo_name, str(e))
        return jsonify({'error': str(e)}), 502
    except Exception as e:
        logger.error("Error getting languages for %s: %s", repo_name, str(e))
        return jsonify({'error': str(e)}), 500


@app.route('/api/repositories/<repo_name>/readme', methods=['GET'])
def get_repository_readme(repo_name):
    """Get README content for a specific repository"""

    if not github_service:
        return jsonify({
            'error': 'GitHub service not configured'
        }), 500

    try:
        readme_data = github_service.get_repository_readme(repo_name)

        if readme_data:
            return jsonify({
                'repository': repo_name,
                'readme': readme_data,
            })
        else:
            return jsonify({
                'repository': repo_name,
                'readme': None,
                'message': 'README not found or not accessible',
            }), 404

    except GitHubTimeoutError as e:
        logger.error("Timeout getting README for %s: %s", repo_name, str(e))
        return jsonify({'error': str(e)}), 504
    except GitHubAPIError as e:
        logger.error("Upstream GitHub error getting README for %s: %s", repo_name, str(e))
        return jsonify({'error': str(e)}), 502
    except Exception as e:
        logger.error("Error getting README for %s: %s", repo_name, str(e))
        return jsonify({'error': str(e)}), 500


@app.route('/api/pinned', methods=['GET'])
def get_pinned_repositories():
    """
    Get pinned repositories - the ones you've specifically chosen to showcase
    This endpoint is perfect for website portfolio sections
    """

    if not github_service:
        return jsonify({
            'error': 'GitHub service not configured'
        }), 500

    try:
        force_refresh = _parse_bool_param('force_refresh', default=False)
        pinned_repos, used_cache, last_updated = pinned_cache.get_or_fetch(
            github_service.get_pinned_repositories,
            force_refresh=force_refresh,
        )

        # Format for website display
        formatted_repos = []
        for repo in pinned_repos:
            if repo['is_private']:
                continue
            formatted_repos.append({
                'name': repo['name'],
                'description': repo['description'] or 'No description available',
                'url': repo['url'],
                'homepage': repo['homepage'],
                'language': repo['language'],
                'language_color': repo['language_color'],
                'stars': repo['stars'],
                'forks': repo['forks'],
                'topics': list(repo['topics']),
                'languages': dict(repo['languages']),
                'last_updated': repo['updated_at'],
                'is_pinned': True,
            })

        return jsonify({
            'pinned_repositories': formatted_repos,
            'count': len(formatted_repos),
            'cached': used_cache,
            'last_updated': last_updated.isoformat() if last_updated else None,
        })

    except GitHubTimeoutError as e:
        logger.error("Timeout in get_pinned_repositories: %s", str(e))
        return jsonify({'error': str(e)}), 504
    except GitHubAPIError as e:
        logger.error("Upstream GitHub error in get_pinned_repositories: %s", str(e))
        return jsonify({'error': str(e)}), 502
    except Exception as e:
        logger.error("Error in get_pinned_repositories: %s", str(e))
        return jsonify({'error': str(e)}), 500


@app.route('/api/featured', methods=['GET'])
def get_featured_repositories():
    """
    Get featured repositories (top repositories by stars/activity)
    This endpoint is optimized for website templating
    """

    if not github_service:
        return jsonify({
            'error': 'GitHub service not configured'
        }), 500

    try:
        limit = _parse_limit_param(default=6)
        force_refresh = _parse_bool_param('force_refresh', default=False)

        canonical_repos, used_cache, last_updated = get_cached_repositories(
            force_refresh=force_refresh
        )

        non_fork_repos = [r for r in canonical_repos if not r.get('is_fork', False)]

        # Sort by stars and recent activity for featured display
        featured_repos = sorted(
            non_fork_repos,
            key=lambda r: (r['stars'], r.get('updated_at') or ''),
            reverse=True,
        )[:limit]

        # Format for website display
        formatted_repos = []
        for repo in featured_repos:
            formatted_repos.append({
                'name': repo['name'],
                'description': repo['description'] or 'No description available',
                'url': repo['url'],
                'language': repo['language'],
                'stars': repo['stars'],
                'topics': list(repo['topics'][:5]),  # Limit topics for display
                'last_updated': repo['updated_at'],
            })

        return jsonify({
            'featured_repositories': formatted_repos,
            'count': len(formatted_repos),
            'cached': used_cache,
            'last_updated': last_updated.isoformat() if last_updated else None,
        })

    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except GitHubTimeoutError as e:
        logger.error("Timeout in get_featured_repositories: %s", str(e))
        return jsonify({'error': str(e)}), 504
    except GitHubAPIError as e:
        logger.error("Upstream GitHub error in get_featured_repositories: %s", str(e))
        return jsonify({'error': str(e)}), 502
    except Exception as e:
        logger.error("Error in get_featured_repositories: %s", str(e))
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    # Check if required environment variables are set
    if not GITHUB_TOKEN or not GITHUB_USERNAME:
        logger.warning("GITHUB_TOKEN and GITHUB_USERNAME must be set in environment variables")
        print("⚠️  Please create a .env file with your GitHub credentials:")
        print("   GITHUB_TOKEN=your_github_token")
        print("   GITHUB_USERNAME=your_github_username")

    app.run(
        host='0.0.0.0',
        port=int(os.getenv('PORT', 5001)),
        debug=os.getenv('FLASK_DEBUG', 'False').lower() == 'true',
    )
