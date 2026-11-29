"""`python -m edge_agent ...` is the same as the `edge-agent` command."""

import sys

from edge_agent.cli import main

if __name__ == "__main__":
    sys.exit(main())
