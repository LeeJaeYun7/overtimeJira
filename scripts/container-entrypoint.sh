#!/bin/sh
set -eu

# An EFS mount replaces the /runtime contents created while building the image.
# Recreate the directories targeted by /app's persistent-storage symlinks.
mkdir -p /runtime/logs /runtime/state /runtime/workspace

exec "$@"
