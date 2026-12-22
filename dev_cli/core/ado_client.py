"""The Azure DevOps client the dev families share: the cached access token, requests, and remotes."""
import base64
from datetime import datetime, timezone
import http.client
import json
import re
import shutil
import subprocess
import urllib.parse
import urllib.request

from dev_cli.core import dev_config
from dev_cli.core import terminal

ADO_TOKEN_CACHE_FILE = dev_config.DEV_TEMP_DIR / 'ado_token_cache.json'


ADO_TOKEN_CACHE_SECONDS = 2400  # 40 minute fallback when JWT exp can't be parsed


ADO_TOKEN_EXPIRY_BUFFER = 60  # Treat token as expired this many seconds before its real exp


ADO_API_VERSION = '7.1'


def _decode_jwt_exp(token):
    """Return the JWT `exp` claim (epoch seconds) for the given token, or None.

    `az account get-access-token` returns tokens from its own cache, so a freshly
    fetched token may already be partway through (or past) its lifetime. The JWT
    itself carries the real expiry — trust that instead of a wall-clock heuristic.
    """
    if not token or not isinstance(token, str):
        return None
    parts = token.split('.')
    if len(parts) < 2:
        return None
    payload = parts[1]
    padding = '=' * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload + padding)
        claims = json.loads(decoded)
    except (ValueError, json.JSONDecodeError):
        return None
    exp = claims.get('exp')
    if isinstance(exp, (int, float)):
        return float(exp)
    return None


def _get_cached_ado_token():
    """Return cached token if still valid, else None."""
    if not ADO_TOKEN_CACHE_FILE.exists():
        return None
    try:
        cache = json.loads(ADO_TOKEN_CACHE_FILE.read_text())
        expires = cache.get('expires', 0)
        token = cache.get('token')
        now = datetime.now(timezone.utc).timestamp()
        if now >= expires:
            return None
        jwt_exp = _decode_jwt_exp(token)
        if jwt_exp is not None and now >= jwt_exp - ADO_TOKEN_EXPIRY_BUFFER:
            return None
        return token
    except (json.JSONDecodeError, KeyError):
        pass
    return None


def _cache_ado_token(token):
    """Cache a token with expiry derived from its JWT `exp` claim when possible."""
    jwt_exp = _decode_jwt_exp(token)
    if jwt_exp is not None:
        expires = jwt_exp - ADO_TOKEN_EXPIRY_BUFFER
    else:
        expires = datetime.now(timezone.utc).timestamp() + ADO_TOKEN_CACHE_SECONDS
    cache = {
        'token': token,
        'expires': expires,
    }
    ADO_TOKEN_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    ADO_TOKEN_CACHE_FILE.write_text(json.dumps(cache))


def get_ado_token():
    """Get an ADO access token, using cache if available."""
    cached = _get_cached_ado_token()
    if cached:
        return cached

    az_cmd = shutil.which('az') or 'az'
    result = subprocess.run(
        [az_cmd, 'account', 'get-access-token',
         '--resource', '499b84ac-1321-427f-aa17-267ca6975798',
         '--query', 'accessToken', '-o', 'tsv'],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        return None
    token = result.stdout.strip()
    if token:
        _cache_ado_token(token)
    return token


def quoted(name):
    """An organization, project, repository, or other ADO name as one URL path segment, quoted once."""
    return urllib.parse.quote(name, safe='')


def project_url(org, project=None):
    """The ADO organization's URL, or its project's, from their names (`Team Project`, not `Team%20Project`)."""
    return f'https://dev.azure.com/{quoted(org)}' + (f'/{quoted(project)}' if project else '')


def parse_ado_remote(url):
    """Parse org, project, repo from an ADO git remote URL.

    Supports:
      https://dev.azure.com/{org}/{project}/_git/{repo}
      https://{user}@dev.azure.com/{org}/{project}/_git/{repo}
      https://{org}.visualstudio.com/DefaultCollection/{project}/_git/{repo}
      https://{org}.visualstudio.com/{project}/_git/{repo}
      git@ssh.dev.azure.com:v3/{org}/{project}/{repo}
    Returns their names, decoded from the URL (`Team%20Project` is `Team Project`), or None.
    """
    url = re.sub(r'\.git$', '', url)
    for pattern in (r'https://(?:[^@]+@)?dev\.azure\.com/([^/]+)/([^/]+)/_git/(.+)',
                    r'https://([^.]+)\.visualstudio\.com/(?:DefaultCollection/)?([^/]+)/_git/(.+)',
                    r'git@ssh\.dev\.azure\.com:v3/([^/]+)/([^/]+)/(.+)'):
        m = re.match(pattern, url)
        if m:
            return tuple(urllib.parse.unquote(part) for part in m.groups())
    return None


class AdoError(ValueError):
    """No ADO token was available, or ADO rejected a request; `code` is the HTTP status when there is one."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def ado_request(method, url, body=None, timeout=30, *, text=False, content_type='application/json'):
    """Send one authenticated ADO request; return JSON (None when empty), or UTF-8 plain text with `text=True`.

    Raises AdoError without a token or when ADO rejects the request, with ADO's detail. A network error, a timeout,
    or a response cut short or not JSON raises OSError: a write may have taken effect before its response was lost,
    so callers must not assume it did not.
    """
    token = get_ado_token()
    if not token:
        raise AdoError('no ADO token; run az login')
    headers = {'Authorization': f'Bearer {token}'}
    if text:
        headers['Accept'] = 'text/plain'
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = content_type
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if text and response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'text/plain':
                raise OSError(f'ADO {method} response is not plain text')
            payload = response.read()
    except urllib.error.HTTPError as error:
        try:
            detail = error.read().decode('utf-8', 'replace')
        except (OSError, http.client.HTTPException):
            detail = ''
        raise AdoError(f'ADO {method} failed ({error.code}): {detail}', error.code) from None
    except http.client.HTTPException as error:
        raise OSError(f'ADO {method} response was cut short: {error!r}') from error
    if text:
        try:
            return payload.decode('utf-8-sig')
        except UnicodeError as error:
            raise OSError(f'ADO {method} text response is not UTF-8') from error
    if not payload.strip():
        return None
    try:
        return json.loads(payload)
    except ValueError as error:
        raise OSError(f'ADO {method} response is not JSON') from error


def ado_get_json(url, timeout=30):
    """GET JSON from an ADO REST endpoint. Returns the parsed body, or None on any failure (no token, rejection,
    network error or timeout, or a body that is not JSON), which callers treat as "unavailable".
    """
    try:
        return ado_request('GET', url, timeout=timeout)
    except (OSError, ValueError):
        return None


def ado_list_pages(url, params, id_key, *, short_page_is_last=False):
    """Read an offset-paginated ADO list, rejecting overlapping pages."""
    page_size = 100
    records, seen = [], set()
    while True:
        query = urllib.parse.urlencode({
            **params, '$top': page_size, '$skip': len(records),
        })
        data = ado_request('GET', f'{url}?{query}')
        if not isinstance(data, dict) or not isinstance(data.get('value'), list):
            raise ValueError(f'Invalid Azure DevOps list at offset {len(records)}')
        page = data['value']
        if not page:
            return records
        for record in page:
            key = record.get(id_key) if isinstance(record, dict) else None
            if not isinstance(key, (int, str)) or isinstance(key, bool) or not key:
                raise ValueError(f'Invalid {id_key} at offset {len(records)}')
            if key in seen:
                raise ValueError(f'Repeated {id_key} at offset {len(records)}; pagination did not advance safely')
            seen.add(key)
            records.append(record)
        if short_page_is_last and len(page) < page_size:
            return records


def authenticated_ado_user(org_url):
    response = ado_request('GET', f'{org_url}/_apis/connectionData?connectOptions=0&lastChangeId=-1&lastChangeId64=-1')
    user = response.get('authenticatedUser') if isinstance(response, dict) else None
    creator = user.get('id') if isinstance(user, dict) else None
    if not isinstance(creator, str) or not creator.strip() or creator == '00000000-0000-0000-0000-000000000000':
        raise ValueError('Could not identify the authenticated Azure DevOps user')
    return creator


def ado_post_json(url, body, timeout=30):
    """POST a JSON body to an ADO REST endpoint. Returns the parsed response, or None (with an error printed) when
    there is no token or ADO rejects it. Network errors and timeouts propagate, since the POST may have taken effect.
    """
    try:
        return ado_request('POST', url, body, timeout=timeout)
    except AdoError as error:
        terminal.emit_error(str(error))
        return None


def ado_patch_json(url, body, timeout=30):
    """PATCH a JSON body to an ADO REST endpoint. Returns the parsed response, or None (with an error printed) when
    there is no token or ADO rejects it. Network errors and timeouts propagate, since the PATCH may have taken effect.
    """
    try:
        return ado_request('PATCH', url, body, timeout=timeout)
    except AdoError as error:
        terminal.emit_error(str(error))
        return None
