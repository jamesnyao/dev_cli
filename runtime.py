"""Managed Python's entry point for the launchers, which run it with -I. The code lives in `dev_cli.core.runtime`."""

from pathlib import Path
import subprocess
import sys

if __name__ == '__main__':
    # -I leaves this folder off sys.path; add it so the package loads from this checkout only.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from dev_cli.core import runtime  # pylint: disable=wrong-import-position

if __name__ == '__main__':
    try:
        sys.exit(runtime.main())
    except subprocess.CalledProcessError as error:
        print(f'Managed Python command failed: {error}', file=sys.stderr)
        sys.exit(error.returncode)
    except (OSError, ValueError, RuntimeError) as error:
        print(f'Managed Python: {error}', file=sys.stderr)
        sys.exit(1)
else:
    sys.modules[__name__] = runtime
