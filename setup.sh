#!/bin/sh
# Codex Cloud setup for an attached checkout. Run as the session user.
set -eu
repo=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
export AI_SKILLS_NO_AUTOUPDATE=1
exec sh "$repo/install.sh" --source "$repo" --all --target codex
