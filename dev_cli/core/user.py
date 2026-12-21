"""The name of the person the team works for, as the team's formats write it ("Ready for <name>:", "Done by <name>:"),
from `ai.user` in dev_config.json, `DEFAULT` when unset.

`configure` sets it once the config is read: `dev_config.load_config` does for everything run through dev, and a module run
directly as a script calls `configure_from_files` first. The patterns that hold the name are built on first use and
cached per name, so a module can use them without the config at import.
"""

import functools
import re

DEFAULT = 'User'
_STATE = {'name': DEFAULT}


def configure(config):
    """Take the name from a loaded config's `ai.user`."""
    _STATE['name'] = str(((config or {}).get('ai') or {}).get('user') or DEFAULT).strip() or DEFAULT


def configure_from_files():
    """Take the name from the dev config files, for a module run as its own script rather than through dev."""
    from dev_cli.core import config as configuration  # pylint: disable=import-outside-toplevel
    configure(configuration.load_config())


def name():
    """The name, as the formats write it."""
    return _STATE['name']


def key():
    """The name as one lowercase word, for a command's value or a record key, such as the `<key>-decision` gate."""
    return re.sub(r'\W+', '-', name().casefold()).strip('-') or DEFAULT.casefold()


def pattern(template, flags=0):
    """`template` compiled with each `{user}` replaced by the escaped name and each `{key}` by the escaped key."""
    return _compiled(template, flags, name(), key())


@functools.lru_cache(maxsize=None)
def _compiled(template, flags, user, word):
    return re.compile(template.replace('{user}', re.escape(user)).replace('{key}', re.escape(word)), flags)
