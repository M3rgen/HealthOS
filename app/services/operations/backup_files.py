"""Module entry point for the stand-alone backup file helper."""

import sys

from scripts.backup_files import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
