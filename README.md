# ai-common

Shared agent skills, installed **once per user environment** and kept up to
date automatically. Nothing gets copied into project repos.

## How it works

```
~/.agents/ai-common/                       one git checkout (the source of truth)
~/.agents/skills/<name>  -> ../ai-common/skills/<name>    hub: the open Agent Skills path
                                                          (Codex, Cursor, OpenCode and others read it)
~/.claude/skills/<name>  -> ../../.agents/skills/<name>   Claude Code
~/.gemini/skills/<name>  -> ../../.agents/skills/<name>   Gemini CLI (if ~/.gemini/settings.json exists)
~/.gemini/config/skills/<name>          -> hub             Antigravity IDE (if ~/.gemini/config exists)
~/.gemini/antigravity-cli/skills/<name> -> hub             Antigravity CLI (if installed)
~/.agents/ai-common.json                   your selection, targets, last update time
```

- **Every tool reads the same files.** Each tool's skills folder links to the hub,
  and the hub links into the checkout. A `git pull` updates every tool at once;
  only adding or removing a skill changes links.
- **Links are relative and built from real paths.** They keep working if `~/.claude`
  is itself a dotfiles symlink, or if the checkout lives outside `$HOME`
  (as in cloud sessions).
- **It leaves your own skills alone.** Real directories and symlinks it did not
  create are never changed. It warns and skips instead.
- **`--all` includes future skills.** New skills merged into ai-common show up
  everywhere on the next update. Skills removed from ai-common are unlinked.
- Each tool target is linked only if that tool's folder already exists. Run
  `ai-skills install --all` again after installing a new tool, or force one with `--target`.
- Codex, Cursor, and OpenCode already read `~/.agents/skills`, so they aren't linked by default.
  Linking them as well would make each skill appear twice. Use `--target codex` /
  `--target cursor` only if your version doesn't read the hub.

## Install (laptop / workstation)

```bash
git clone https://github.com/techleek/ai-common ~/.agents/ai-common
sh ~/.agents/ai-common/install.sh            # all skills + auto-update
# or pick some:  sh ~/.agents/ai-common/install.sh -s skill-authoring -s other-skill
```

`install.sh` also adds `~/.local/bin/ai-skills` and turns on auto-update:

- **Claude Code SessionStart hook** (`~/.claude/settings.json`): runs `ai-skills update`
  in the background, at most once an hour. It never slows down or blocks a session, and
  if you're offline it keeps the current skills.
- **OpenCode global plugin** (`~/.config/opencode/plugins/ai-skills-autoupdate.js`):
  runs `ai-skills update` in the background on startup and new sessions, at most once an hour.
- **Hourly cron job** (where `crontab` exists) for the other tools.

```bash
ai-skills list                    # skills hosted in ai-common
ai-skills status                  # selection, targets, link health
ai-skills add -s NAME / remove -s NAME
ai-skills install --all --target claude --target gemini
ai-skills update                  # pull now
ai-skills autoupdate on|off
ai-skills uninstall               # remove all links, hooks, plugin and cron entry
```

## Codex Cloud

Paste the contents of [setup.sh](setup.sh) into the environment setup field.
No workspace checkout is required. The script clones into `~/.agents/ai-common`
on first use and reuses that checkout on subsequent runs. It needs Git,
Python 3.11+, a writable home and initial repository access. For private
repositories, configure Git credentials or set `AI_COMMON_REPO` to an
accessible mirror. Avoid embedding tokens in the URL.

If the repository is already attached, run `sh /path/to/ai-common/setup.sh`
instead to use that checkout offline. Run as the session user before skill
discovery. Both modes select all skills and replace the saved target list
with Codex in a dedicated cloud home. Auto-update is disabled and errors
propagate. Verify with `~/.local/bin/ai-skills status`.

## Cloud instances (Claude Code on the web)

Cloud containers start fresh each time, and their home directory isn't kept.
So install at container start using the **environment's setup script**. Each
session then gets the latest skills without needing auto-update. End the script
with `|| true`: if the setup script fails, the session won't start.

**Option A: public repo (recommended; works in the Default environment, other
cloud agents and devcontainers).** The skills hold no secrets, so this is the simplest:

```bash
{ git clone --quiet --depth 1 https://github.com/techleek/ai-common ~/.agents/ai-common \
  && AI_SKILLS_NO_AUTOUPDATE=1 sh ~/.agents/ai-common/install.sh; } || true
```

**Option B: keep it private.** A setup script can't fetch a private repo on its own.
Use a non-Default environment with `techleek/ai-common` in its **Repositories** list,
select it when starting each session, and use:

```bash
if [ -d ai-common ]; then AI_SKILLS_NO_AUTOUPDATE=1 sh ai-common/install.sh --source "$PWD/ai-common" || true; fi
```

The script runs from the directory that holds the cloned repos. `--source` links
`~/.agents/ai-common` to that clone instead of cloning again.

## Adding or changing a skill

See [`skills/skill-authoring/SKILL.md`](skills/skill-authoring/SKILL.md). Rules: the
directory name must equal the frontmatter `name`, a `description` is required,
and no symlinks inside a skill. CI runs `python3 scripts/ai_skills.py validate`
and the tests.
