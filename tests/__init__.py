"""dev_cli's tests, laid out like the code they cover."""

from pathlib import Path

# The checkout under test: its modules import from here, and fixtures copy its files.
ROOT = Path(__file__).resolve().parent.parent
