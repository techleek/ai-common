#!/usr/bin/env bash
# Builds a git repo: base commit from files/base, then applies files/change/ as uncommitted edits.
set -eu
src="$(dirname "$0")/files"
cp -R "$src/base/." .
git init -q -b main . && git add -A
git -c user.name=t -c user.email=t@t commit -qm "base"
cp -R "$src/change/." .
