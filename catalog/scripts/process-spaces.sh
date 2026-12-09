#!/usr/bin/env bash
# Batch-process X Spaces: download, transcribe, and stage catalog entries.
# Usage: bash process-spaces.sh <url> [<url> ...]
#        bash process-spaces.sh -f urls.txt   # one URL per line, # for comments

set -euo pipefail
exec python3 -u "$(dirname "${BASH_SOURCE[0]}")/intake-space.py" batch "$@"
