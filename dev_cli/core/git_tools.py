"""Git commands the dev families share: run git in a repository, and read and normalize its remote."""
import re
import subprocess

def run_git(repo_path, *args):
    try:
        # Keep MSYS helpers from changing console modes through inherited input.
        result = subprocess.run(
            ['git', '-C', str(repo_path)] + list(args),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30
        )
        output = result.stdout if result.returncode == 0 else result.stderr or result.stdout
        return result.returncode == 0, output.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def normalize_github_url(url, host_aliases=None):
    """Convert GitHub URLs to SSH format with correct host alias.

    host_aliases maps a GitHub org/user to a git SSH host alias (e.g. from
    an ssh config Host entry), for multi-account setups. Defaults to none.
    """
    host_aliases = host_aliases or {}
    https_match = re.match(r'https://github\.com/([^/]+)/(.+?)(?:\.git)?$', url)
    if https_match:
        org, repo = https_match.groups()
        host = host_aliases.get(org, 'github.com')
        return f'git@{host}:{org}/{repo}.git'
    ssh_match = re.match(r'git@github\.com:([^/]+)/(.+?)(?:\.git)?$', url)
    if ssh_match:
        org, repo = ssh_match.groups()
        host = host_aliases.get(org, 'github.com')
        return f'git@{host}:{org}/{repo}.git'
    return url


def strip_url_credentials(url):
    """Strip embedded credentials from a URL for comparison."""
    return re.sub(r'https://[^@]+@', 'https://', url)


def get_remote_url(repo_path, normalize=False, host_aliases=None):
    success, url = run_git(repo_path, 'remote', 'get-url', 'origin')
    if success and normalize:
        return normalize_github_url(url, host_aliases)
    return url if success else ''
