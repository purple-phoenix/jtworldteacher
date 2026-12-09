#!/usr/bin/env bash
# Download one X Space (no transcription).
# Usage: bash download-space.sh <url>

set -euo pipefail
exec python3 -u "$(dirname "${BASH_SOURCE[0]}")/intake-space.py" single "$@"
