"""dev_config.json and what follows from it: the checkout and its sample, the private override file, the loaded
settings, this machine's workspace root, and the local state folder.

It stays apart from dev_cli.core.config, the side-effect-free loader that the private configuration's publish check
imports from a pinned checkout and calls as load_config(sample, override); this module's load_config takes no
arguments, resolves the override file at import, and sets the configured user name.
"""
import json
import os
from pathlib import Path

from dev_cli.core import config as configuration
from dev_cli.core import user as team_user
from dev_cli.core.config import expand_config_path

SCRIPT_DIR = Path(__file__).resolve().parents[2]  # the checkout: dev_cli/dev/cli.py


# dev.py is a public, work-agnostic tool: SAMPLE_CONFIG_FILE ships inside it
# with placeholder values so the tool is usable (and demonstrates its own
# schema) out of the box. Real, private values live in OVERRIDE_CONFIG_FILE,
# one level up -- e.g. a private parent repo that has dev_cli as a git
# submodule -- and win on top of the sample when both define the same key.
SAMPLE_CONFIG_FILE = SCRIPT_DIR / 'dev_config.json'


def _resolve_override_config_file():
    return configuration.resolve_override_config_file(SCRIPT_DIR)


OVERRIDE_CONFIG_FILE = _resolve_override_config_file()


CONFIG_DIR = OVERRIDE_CONFIG_FILE.parent


DEV_TEMP_DIR = Path.home().resolve() / '.dev_temp'


def load_config():
    config = configuration.load_config(SAMPLE_CONFIG_FILE, OVERRIDE_CONFIG_FILE)
    team_user.configure(config)
    return config


def save_config(config):
    """Write real values to OVERRIDE_CONFIG_FILE. SAMPLE_CONFIG_FILE (inside
    dev_cli) is a static, public example and is never written by dev.py."""
    OVERRIDE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    for repo in config.get('repos', []):
        if 'skipOn' in repo:
            repo['skipOn'] = sorted(repo['skipOn'])
    config['repos'] = sorted(config.get('repos', []), key=lambda r: r.get('path', r.get('name', '')))
    with open(OVERRIDE_CONFIG_FILE, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(config, f, indent=2, sort_keys=True)


class WorkspaceRootError(ValueError):
    """No `workspaceRoots` entry for DEVCONFIG: a setup error that `main` reports in one line, not a traceback."""


def get_base_path(config=None):
    if config is None:
        config = load_config()
    devconfig = os.getenv('DEVCONFIG', '')
    roots = config.get('workspaceRoots', {})
    if devconfig and devconfig in roots:
        return expand_config_path(roots[devconfig])
    raise WorkspaceRootError(
        f'No workspaceRoot found for DEVCONFIG={devconfig!r}. Check {OVERRIDE_CONFIG_FILE} workspaceRoots.')
