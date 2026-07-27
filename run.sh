#!/bin/zsh
# Desarrollo local: levanta cc-search desde el repo sin instalar
cd "$(dirname "$0")"
exec python3 -m cc_search "$@"
