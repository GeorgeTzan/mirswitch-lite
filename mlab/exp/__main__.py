"""python -m mlab.exp <name> --platform P [--topo F] [--quick] [--vpp-poll-sleep N|unset]
[--host-tx-offload] [--out DIR]: the same as `python -m mlab exp ...` (names: mlab.exp.REGISTRY)."""
import sys

from mlab.cli import main

sys.exit(main(["exp", *sys.argv[1:]]))
