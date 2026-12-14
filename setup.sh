#!/bin/sh
# Run from a trusted checkout or paste this whole script into cloud setup.
(
    set -eu
    export AI_SKILLS_NO_AUTOUPDATE=1 GIT_TERMINAL_PROMPT=0
    case "$0" in
        */setup.sh|setup.sh)
            repo=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
            if [ -f "$repo/install.sh" ] && [ -f "$repo/scripts/ai_skills.py" ]; then
                exec sh "$repo/install.sh" --source "$repo" --all --target codex
            fi
            ;;
    esac

    dest="$HOME/.agents/ai-common"
    if [ ! -d "$dest/.git" ]; then
        mkdir -p "$HOME/.agents"
        git clone --quiet --depth 1 "${AI_COMMON_REPO:-https://github.com/techleek/ai-common.git}" "$dest"
    fi
    exec sh "$dest/install.sh" --all --target codex
)
