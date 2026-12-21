#!/usr/bin/env python3
"""Dev CLI's entry point. The commands live in `dev_cli.dev.cli`; this path stays so launchers, scheduled tasks,
credential helpers and installed copies keep working."""

import importlib.util
from pathlib import Path
import sys


def _load():
    """`dev_cli.dev.cli`, also registered as `dev` before it runs, so every `import dev`, including those its own
    imports make on the way, gets this one module."""
    name = 'dev_cli.dev.cli'
    if name not in sys.modules:
        checkout = str(Path(__file__).resolve().parent)
        if checkout not in sys.path:
            sys.path.insert(0, checkout)
        spec = importlib.util.find_spec(name)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = sys.modules['dev'] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[name], sys.modules['dev']
            raise
        sys.modules['dev_cli.dev'].cli = module
    sys.modules['dev'] = sys.modules[name]
    return sys.modules[name]


if __name__ == '__main__':
    sys.exit(_load().main())
else:
    _load()
