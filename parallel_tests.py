"""The test runner moved to `dev_cli.dev.test`. This path stays for now so an installed `dev repo publish` from
before the move still recognizes this checkout and runs its tests; remove it once every install has the move."""

import sys

from dev_cli.dev import test

sys.modules[__name__] = test
