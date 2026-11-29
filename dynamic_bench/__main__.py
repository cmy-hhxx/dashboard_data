"""Module entry point for `python3 -m dynamic_bench`."""

import sys
from .cli import main

if __name__ == "__main__":
    sys.exit(main())
