# GitHub Template API

A Flask-based API service for fetching GitHub repositories to template website sections with your project portfolio.

## 🚀 Quick Start

### 1. Clone and Setup

Use Python 3.10 or later. The offline suite runs with Python 3.13.

```bash
# Clone the repository (if you haven't already)
git clone https://github.com/LLRHook/github-template-api.git
cd github-template-api

# Create virtual environment
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
```

### 2. Configure Environment

Create a local `.env` file for the portfolio account.

```env
GITHUB_TOKEN=your_github_personal_access_token
GITHUB_USERNAME=your_github_username
PORT=5001
FLASK_DEBUG=False
```

### 3. Get GitHub Personal Access Token

1. Go to [GitHub Settings > Developer settings > Personal access tokens](https://github.com/settings/tokens)
2. Click "Generate new token (classic)"
3. Select scopes: `public_repo` (for public repositories)
4. Copy the token and add it to your `.env` file

### 4. Run the API

```bash
python app.py
```

The API will be available at `http://localhost:5001`

## Offline tests

Run `python -m unittest discover -s tests -v` after installing the requirements. The fixtures use synthetic responses and require no account. The cache lives inside each worker process. A forced refresh updates only the worker that serves it.

## 📡 API Endpoints

### Health Check
```
GET /
```

Returns API status and configuration info.

### Get All Repositories
```
GET /api/repositories
```

**Query Parameters:**
- `include_forks` (boolean): Include forked repositories (default: false)
- `languages` (string): Comma-separated list of languages to filter by
- `sort` (string): Sort order - `updated`, `created`, `pushed`, `full_name` (default: updated)
- `direction` (string): Sort direction - `desc`, `asc` (default: desc)
- `limit` (integer): Maximum number of repositories to return
- `force_refresh` (boolean): Force refresh of cached data (default: false)

**Example:**
```bash
curl "http://localhost:5001/api/repositories?limit=10&languages=Python,JavaScript"
```

### Get Pinned Repositories
```
GET /api/pinned
```

Returns your pinned repositories - the ones you've specifically chosen to showcase on your GitHub profile. **This is the best endpoint for portfolio websites!**

**Example:**
```bash
curl "http://localhost:5001/api/pinned"
```

### Get Featured Repositories
```
GET /api/featured
```

Returns top repositories optimized for website display (based on stars and activity).

**Query Parameters:**
- `limit` (integer): Number of featured repositories (default: 6)
- `force_refresh` (boolean): Force refresh of cached data (default: false)

**Example:**
```bash
curl "http://localhost:5001/api/featured?limit=4"
```

### Get Repository Languages
```
GET /api/repositories/{repo_name}/languages
```

Returns programming languages used in a specific repository.

## 📋 Response Format

### Repository Object
```json
{
  "id": 12345,
  "name": "my-awesome-project",
  "full_name": "username/my-awesome-project",
  "description": "An awesome project description",
  "url": "https://github.com/username/my-awesome-project",
  "clone_url": "https://github.com/username/my-awesome-project.git",
  "language": "Python",
  "stars": 42,
  "forks": 7,
  "created_at": "2023-01-01T00:00:00Z",
  "updated_at": "2023-12-01T00:00:00Z",
  "pushed_at": "2023-12-01T00:00:00Z",
  "topics": ["api", "python", "flask"],
  "is_private": false,
  "homepage": "https://my-project.com",
  "archived": false
}
```

## 🌐 Frontend Integration

### Same-origin JavaScript consumer

Run this in a module script on a page with `<p id="status"></p><ul id="projects"></ul>`.
The backend holds the GitHub credentials. Keep the existing list on errors or incomplete results.

```javascript
const status = document.querySelector('#status');
try {
  const response = await fetch('/api/featured?limit=4');
  if (!response.ok) throw new Error('Projects unavailable');
  const { featured_repositories, stale, partial, last_updated } = await response.json();
  if (partial) throw new Error('Incomplete list');
  const items = featured_repositories.map(repo => {
    const item = document.createElement('li');
    item.textContent = repo.name + ' (' + repo.stars + ' stars)';
    return item;
  });
  document.querySelector('#projects').replaceChildren(...items);
  const when = new Date(last_updated).toLocaleString();
  status.textContent = stale ? 'Refresh failed. Showing projects from ' + when : 'Updated ' + when;
} catch (error) {
  status.textContent = 'Could not load all projects. Try again later.';
}
```

### React Example

```jsx
import { useState, useEffect } from 'react';

function FeaturedProjects() {
  const [projects, setProjects] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    fetch('http://localhost:5001/api/featured?limit=6')
      .then(res => {
        if (!res.ok) throw new Error('Projects unavailable');
        return res.json();
      })
      .then(data => {
        if (data.partial) throw new Error('Incomplete list');
        setProjects(data.featured_repositories);
        setLoading(false);
      })
      .catch(err => {
        console.error('Failed to load projects:', err);
        setLoading(false);
      });
  }, []);

  if (loading) return <div>Loading projects...</div>;

  return (
    <div className="featured-projects">
      <h2>Featured Projects</h2>
      <div className="projects-grid">
        {projects.map(project => (
          <div key={project.name} className="project-card">
            <h3>
              <a href={project.url} target="_blank" rel="noopener noreferrer">
                {project.name}
              </a>
            </h3>
            <p>{project.description}</p>
            <div className="project-meta">
              <span className="language">{project.language || 'N/A'}</span>
              <span className="stars">⭐ {project.stars}</span>
            </div>
            <div className="topics">
              {project.topics.map(topic => (
                <span key={topic} className="topic">{topic}</span>
              ))}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
```

## 🔧 Configuration Options

### Environment Variables

- `GITHUB_TOKEN`: Your GitHub personal access token
- `GITHUB_USERNAME`: Your GitHub username
- `FLASK_ENV`: Flask environment (development/production)
- `FLASK_DEBUG`: Enable Flask debug mode (True/False)
- `PORT`: Port to run the server on (default: 5001)
- `GITHUB_API_TIMEOUT`: Upstream GitHub HTTP timeout in seconds (default: 10)
- `GITHUB_MAX_PAGES`: Maximum repository pages fetched per refresh (default: 20)
- `REFRESH_TIMEOUT_SECONDS` bounds a refresh and its waiting callers (default 20 seconds). Each page gets at most the remaining budget. Late responses are discarded. A blocking HTTP read can still finish after the deadline.
- `CACHE_TTL_SECONDS` controls freshness (default 1800 seconds).
- `CACHE_STALE_SECONDS` allows fallback for 120 seconds after expiry by default. Set it to 0 to disable fallback after expiry.

### Snapshot behavior

`/api/repositories` and `/api/featured` share one complete public owner list. Filtering, sorting, fork selection and limits run after lookup. `/api/pinned` has a separate snapshot of the configured profile's public pins. Empty lists are valid. Each worker keeps its own snapshots and limits.

- **Refreshes** share one upstream fetch per snapshot when callers overlap. Ordinary reads can keep using a fresh list during a forced refresh. While fresh, `force_refresh=true` allows two extra fetches per rolling 30 seconds. Further calls reuse the snapshot.
- **Freshness** uses the top-level `last_updated` UTC timestamp of the last complete fetch. `cached` is true for reused results, including callers that joined another refresh. A project's own update date is separate.
- **Failures** pause retries for 10 seconds, including forced requests. A usable previous snapshot returns HTTP 200 with `stale: true`, `cached: true` and its original timestamp. Failures never extend its lifetime. Without usable data the API returns 502 for upstream errors or 504 for timeouts.
- **Incomplete pagination** never replaces a snapshot. For compatibility, a cold page cap or repeated page can return HTTP 200 with the available rows, `partial: true`, `cached: false` and `last_updated: null`. These rows are discarded after the request. Check `partial` before displaying a complete list. Stale and partial responses carry `Cache-Control: no-store`.

## 🚀 Deployment

### Using Gunicorn (Production)

```bash
gunicorn -w 4 -b 0.0.0.0:5001 app:app
```

### Docker

```dockerfile
FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
EXPOSE 5001

CMD ["gunicorn", "-w", "4", "-b", "0.0.0.0:5001", "app:app"]
```

### Environment Variables for Production

Make sure to set these in your production environment:
- `GITHUB_TOKEN`
- `GITHUB_USERNAME`
- `FLASK_ENV=production`
- `FLASK_DEBUG=False`

## 🔒 Security Notes

1. **Never commit your `.env` file** - it's already in `.gitignore`
2. **Use environment variables** in production, not `.env` files
3. **Rotate your GitHub tokens** regularly
4. **Use HTTPS** in production
5. **Consider rate limiting** for public APIs

## 📈 Rate Limits

GitHub API rate limits:
- **Authenticated requests**: 5,000 per hour
- **Unauthenticated requests**: 60 per hour

The API includes caching to help manage rate limits effectively.

## 🤝 Contributing

1. Fork the repository
2. Create a feature branch
3. Commit your changes
4. Push to the branch
5. Create a Pull Request

## 📄 License

This project is licensed under the MIT License.
