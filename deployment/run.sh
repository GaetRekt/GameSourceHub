#!/usr/bin/env bash
set -e
# Works from any caller directory; bootstrap keeps data rooted at the project.
gsh_project_root="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$gsh_project_root"
exec python3 bootstrap.py
