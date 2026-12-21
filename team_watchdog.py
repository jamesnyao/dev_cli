"""The scheduled tasks' entry point. Task Scheduler runs this path, so it stays at the checkout root; the code is in
`dev_cli.ai._session_runtime`."""

import sys

from dev_cli.ai import _session_runtime

if __name__ == '__main__':
    _session_runtime.scheduled(sys.argv[1:])
else:
    sys.modules[__name__] = _session_runtime
