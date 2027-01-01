from flask import Flask, jsonify, make_response, render_template, request
from flask_cors import CORS
import base64
from itertools import islice
import logging
import math
import os
import re
import time
from urllib.parse import parse_qs, urlsplit
from dotenv import load_dotenv
import requests

from portfolio import PortfolioChoiceError, parse_selection, select_projects
from snapshot import GitHubAPIError, GitHubTimeoutError, IncompletePagination, Snapshot, TTLCache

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
        return parsed if math.isfinite(parsed) and parsed > 0 else default
    except (TypeError, ValueError):
        return default


def _parse_int(value, default, minimum=1):
    try:
        parsed = int(value)
        return parsed if parsed >= minimum else default
    except (TypeError, ValueError):
        return default


# GitHub API configuration
GITHUB_TOKEN = os.getenv('GITHUB_TOKEN')
GITHUB_USERNAME = os.getenv('GITHUB_USERNAME')
GITHUB_API_BASE = 'https://api.github.com'
DEFAULT_REQUEST_TIMEOUT = _parse_positive_float(os.getenv('GITHUB_API_TIMEOUT'), 10.0)
DEFAULT_MAX_PAGES = _parse_int(os.getenv('GITHUB_MAX_PAGES'), 20)
DEFAULT_CACHE_TTL_SECONDS = _parse_int(os.getenv('CACHE_TTL_SECONDS'), 30 * 60)
REFRESH_SECONDS = _parse_positive_float(os.getenv('REFRESH_TIMEOUT_SECONDS'), 20.0)
STALE_SECONDS = _parse_int(os.getenv('CACHE_STALE_SECONDS'), 120, minimum=0)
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


repo_cache = TTLCache(DEFAULT_CACHE_TTL_SECONDS, stale_seconds=STALE_SECONDS,
                      refresh_seconds=REFRESH_SECONDS)
pinned_cache = TTLCache(DEFAULT_CACHE_TTL_SECONDS, stale_seconds=STALE_SECONDS,
                        refresh_seconds=REFRESH_SECONDS)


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
    *,
    limit=None,
):
    """Project a list or a snapshot. Sort once per generation, then stop at limit."""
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

    reverse = sort_direction == 'desc'
    if sort_key == 'full_name':
        def key(row):
            return ((row.get('full_name') or '').lower(), row['id'])
    else:
        field = f'{sort_key}_at'

        def key(row):
            # Missing dates come last in both directions.
            stamp = row.get(field)
            return (stamp is not None if reverse else stamp is None, stamp or '', row['id'])

    if limit == 0:
        return []
    if isinstance(canonical_repos, Snapshot):
        ordered = canonical_repos.ordered(sort_key, key, reverse)
    else:
        ordered = sorted(canonical_repos, key=key, reverse=reverse)

    selected = (
        row for row in ordered
        if not (filter_forks and row.get('is_fork', False))
        and (allowed_languages is None or (row.get('language') or '').lower() in allowed_languages)
    )
    if limit is not None:
        selected = islice(selected, min(limit, len(ordered)))
    return [_to_public_repo(row) for row in selected]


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
        refresh_seconds=REFRESH_SECONDS,
        clock=time.monotonic,
    ):
        self.refresh_seconds = refresh_seconds
        self._clock = clock
        self.token = token
        self.username = username
        self.timeout = timeout
        self.max_pages = max_pages
        self.per_page = per_page
        self.session = session or requests.Session()
        self.headers = {
            'Accept': 'application/vnd.github.v3+json',
            'User-Agent': 'GitHub-Template-API',
        }
        if token:
            self.headers['Authorization'] = f'token {token}'

    def fetch_all_repositories(self):
        """Collect a complete public owner snapshot within a single refresh budget."""
        url = f"{GITHUB_API_BASE}/users/{self.username}/repos"
        deadline = self._clock() + self.refresh_seconds
        all_repos = []
        seen_ids = set()
        try:
            for page in range(1, self.max_pages + 1):
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise GitHubTimeoutError("Repository refresh deadline exceeded")
                # Rebuild every request from trusted owner parameters, even for Link pages.
                response = self.session.get(
                    url, headers=self.headers, allow_redirects=False,
                    params={'type': 'owner', 'sort': 'updated', 'direction': 'desc',
                            'per_page': self.per_page, 'page': page},
                    timeout=min(self.timeout, remaining),
                )
                response.raise_for_status()
                if response.status_code != 200:
                    raise GitHubAPIError("Unexpected GitHub repository page status")
                rows = response.json()
                if not isinstance(rows, list) or len(rows) > self.per_page:
                    raise GitHubAPIError("Unexpected GitHub repositories response format")

                for repo in rows:
                    if repo['private'] is True:
                        continue
                    if repo['private'] is not False or not self._valid_owner_repo(repo):
                        raise GitHubAPIError("Invalid public owner repository")
                    if repo['id'] not in seen_ids:
                        seen_ids.add(repo['id'])
                        all_repos.append(_normalize_repo(repo))

                if self._clock() >= deadline:
                    raise GitHubTimeoutError("Repository refresh deadline exceeded")
                if not self._has_next_page(response, url, page, len(rows), all_repos):
                    return all_repos

            raise IncompletePagination("GitHub page limit exceeded", all_repos)
        except requests.exceptions.Timeout as e:
            raise GitHubTimeoutError("Timed out fetching repositories from GitHub") from e
        except requests.exceptions.RequestException as e:
            raise GitHubAPIError("Failed to fetch repositories from GitHub") from e
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise GitHubAPIError("Malformed GitHub repository page") from e

    def _has_next_page(self, response, url, page, row_count, collected):
        links = getattr(response, 'links', {})
        if not isinstance(links, dict):
            raise GitHubAPIError("Invalid GitHub pagination links")
        if not links:
            if any(key.lower() == 'link' for key in getattr(response, 'headers', {})):
                raise GitHubAPIError("Malformed GitHub pagination links")
            return row_count == self.per_page

        if 'next' not in links:
            if 'prev' not in links or page == 1 or 'last' in links:
                raise GitHubAPIError("Incomplete GitHub pagination links")
            return False

        target = urlsplit(links['next']['url'])
        query = parse_qs(target.query, keep_blank_values=True)
        # GitHub answers /users/NAME/repos with links to /user/ID/repos. The link
        # is only checked, never followed: every page is requested by name.
        same_list = (target.path.casefold() == urlsplit(url).path.casefold()
                     or re.fullmatch(r'/user/[0-9]+/repos', target.path))
        if (target[:2] != urlsplit(url)[:2]
                or not same_list
                or target.fragment or not row_count
                or query.get('type', ['owner']) != ['owner']
                or query.get('per_page', [str(self.per_page)]) != [str(self.per_page)]):
            raise GitHubAPIError("Unexpected GitHub pagination target")
        if query.get('page') == [str(page)]:
            raise IncompletePagination("Repeated GitHub page", collected)
        if query.get('page') != [str(page + 1)]:
            raise GitHubAPIError("Non-sequential GitHub pagination")
        return True

    def _valid_owner_repo(self, repo):
        owner = self.username.casefold()
        return (
            repo['full_name'].casefold() == f"{owner}/{repo['name'].casefold()}"
            and repo.get('owner', {}).get('login', owner).casefold() == owner
            and isinstance(repo['id'], int)
            and isinstance(repo['stargazers_count'], int)
            and isinstance(repo['forks_count'], int)
            and isinstance(repo.get('fork', False), bool)
            and (repo.get('topics') is None or isinstance(repo['topics'], list))
            and all(repo.get(key) is None or isinstance(repo[key], str)
                    for key in ('language', 'updated_at', 'created_at', 'pushed_at'))
        )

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
                timeout=min(self.timeout, self.refresh_seconds),
                allow_redirects=False,
            )
            response.raise_for_status()

            if response.status_code != 200:
                raise GitHubAPIError("Unexpected GitHub pinned response status")
            data = response.json()

            if data.get('errors'):
                logger.error("GraphQL errors: %s", data['errors'])
                for error in data['errors']:
                    message = (error.get('message') or '').lower()
                    if 'insufficient' in message or 'forbidden' in message:
                        logger.error("Token permissions issue: Your GitHub token may need additional scopes.")
                        logger.error("Required scopes: public_repo, read:user")
                        logger.error("Visit: https://github.com/settings/tokens to update your token")
                raise GitHubAPIError(f"GitHub GraphQL returned errors: {data['errors']}")

            user_data = data['data']['user']
            if user_data is None:
                return []
            pinned_items = user_data['pinnedItems']
            edges = pinned_items['edges']
            if not isinstance(edges, list) or len(edges) != pinned_items['totalCount']:
                raise GitHubAPIError("Incomplete GitHub pinned results")
            pinned_repos = []
            for edge in edges:
                repo = edge['node']
                if repo['isPrivate'] is True:
                    continue
                if repo['isPrivate'] is not False:
                    raise GitHubAPIError("Unknown pinned repository visibility")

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

        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise GitHubAPIError("Malformed GitHub pinned results") from e
        except requests.exceptions.Timeout as e:
            logger.error("Timeout fetching pinned repositories: %s", str(e))
            raise GitHubTimeoutError(f"Timed out fetching pinned repositories from GitHub: {str(e)}") from e
        except requests.exceptions.RequestException as e:
            logger.error("Error fetching pinned repositories: %s", str(e))
            raise GitHubAPIError(f"Failed to fetch pinned repositories: {str(e)}") from e


# Initialize GitHub service
github_service = None
if GITHUB_USERNAME:
    github_service = GitHubService(GITHUB_TOKEN, GITHUB_USERNAME)


def is_cache_valid():
    """Check if cached repository data is still valid."""
    return repo_cache.is_valid()


def _snapshot_response(snapshot, key, repos):
    response = jsonify({key: repos, 'count': len(repos), **snapshot.metadata()})
    # A downstream cache must not extend the fallback window or replay a partial list.
    if snapshot.partial or snapshot.stale:
        response.cache_control.no_store = True
    return response


def _repository_snapshot(force_refresh, service=None):
    if service is None:
        service = github_service
    return repo_cache.read(service.fetch_all_repositories, force_refresh,
                           owner=(service, service.username.casefold()))


def get_cached_repositories(force_refresh=False):
    """Keep the original Python helper's three-value return contract."""
    return _repository_snapshot(force_refresh).as_tuple()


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
            'error': 'GitHub service not configured. Please set GITHUB_USERNAME.'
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

        snapshot = _repository_snapshot(force_refresh)
        repos = filter_and_sort_repositories(
            snapshot,
            filter_forks=not include_forks,
            filter_languages=languages,
            sort=sort,
            direction=direction,
            limit=limit,
        )

        return _snapshot_response(snapshot, 'repositories', repos)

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


@app.get('/api/portfolio')
def get_portfolio():
    """A small, ordered public feed or a portable HTML page."""
    service = github_service
    if not service:
        return jsonify(error='Set GITHUB_USERNAME to a public profile.'), 503
    try:
        selection = parse_selection(request.args.getlist('select'))
        limit = _parse_limit_param(default=len(selection) or 6)
        if limit > 12:
            raise ValueError('The portfolio supports at most 12 projects.')
        output = request.args.get('format', 'json')
        if output not in ('json', 'html'):
            raise ValueError('Use format=json or format=html.')
        snapshot = _repository_snapshot(_parse_bool_param('force_refresh'), service)
        if snapshot.partial:
            raise GitHubAPIError('The full project list is unavailable.')
        projects = select_projects(snapshot, service.username, selection, limit)
    except (ValueError, GitHubAPIError) as exc:
        status = 400
        if isinstance(exc, PortfolioChoiceError):
            status = 422
        elif isinstance(exc, GitHubTimeoutError):
            status = 504
        elif isinstance(exc, GitHubAPIError):
            status = 502
        response = jsonify(error=str(exc))
        response.cache_control.no_store = True
        return response, status

    # Cache hits and cold reads represent the same document. Keep the per-request
    # flag out of that representation so a conditional GET can match immediately.
    data = dict(owner=service.username, projects=projects, count=len(projects),
                last_updated=snapshot.last_updated.isoformat(), stale=snapshot.stale)
    if output == 'html':
        response = make_response(render_template('portfolio.html', **data))
    else:
        response = jsonify(data)
    if snapshot.stale:
        response.cache_control.no_store = True
        return response
    response.cache_control.no_cache = True
    response.add_etag()
    return response.make_conditional(request)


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
        service = github_service
        if not service.token:
            return jsonify({'error': 'Profile pins require a configured GitHub token.'}), 503
        snapshot = pinned_cache.read(service.get_pinned_repositories, force_refresh,
                                     owner=(service, service.username.casefold()))
        pinned_repos = snapshot.data

        # Format for website display
        formatted_repos = []
        for repo in pinned_repos:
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

        return _snapshot_response(snapshot, 'pinned_repositories', formatted_repos)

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

        snapshot = _repository_snapshot(force_refresh)
        ranked = snapshot.ordered('featured', lambda row: (row['stars'], row.get('updated_at') or ''))
        featured_repos = islice((row for row in ranked if not row.get('is_fork', False)),
                                min(limit, len(ranked)))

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

        return _snapshot_response(snapshot, 'featured_repositories', formatted_repos)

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
    if not GITHUB_USERNAME:
        logger.warning("Set GITHUB_USERNAME to the public profile to display.")

    app.run(
        host='0.0.0.0',
        port=int(os.getenv('PORT', 5001)),
        debug=os.getenv('FLASK_DEBUG', 'False').lower() == 'true',
    )
