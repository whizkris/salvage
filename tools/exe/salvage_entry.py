"""Entry point for the salvage.exe build: the same command line, and the window when double-clicked."""
import sys

from salvage.cli import main

if __name__ == "__main__":
    sys.exit(main())
