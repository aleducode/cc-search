#!/bin/zsh
# Local development: run cc-search from the repo without installing
cd "$(dirname "$0")"
exec python3 -m cc_search "$@"
