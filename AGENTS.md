# Agent Guidelines

Repository rules for work in `ipruning/dotfiles`. Operator workflows and command semantics live in [README.md](README.md).

## Layout

Each top-level entry owns one primitive:

| Path | Primitive | Owner and rule |
| --- | --- | --- |
| `manifest.toml` | mapping | Declarative `[apps.<name>]` table mapping reference files to `$HOME` and `~/.config`, with `linux_lite = true` for Linux Lite hosts. |
| `scripts/` | task | Lean Python modules backing `mise run <task>`: `common`, `sync`, `generate`, `mise_sync`, `update`, `check`, `lint`, `host`, `zsh_profile`. |
| `reference/` | reference | Desired configuration files. Compared with live files, applied only by an explicit scoped `restore`. |
| `shell/` | shell fragment | Zsh and Bash files sourced by the reference startup files. |
| `commands/` | command | Independent user commands on the macOS `PATH`, indexed in `commands/README.md`. |
| `services/` | service | Self-installing macOS tools that own their installation, launchd files, tests, and runbook. |
| `manual/` | manual config | Tracked configuration no task applies; the operator copies it by hand (browser extension settings, Zed configs, GitHub rulesets). |
| `generated/` | generated | Ignored local output written only by `mise run generate`. Never track it or read it as host truth. |
| `inventory/` | snapshot | Per-host software snapshots written only by `mise run inventory`; one point in time, never current host truth. |

On the host side, live means the file at its `$HOME` location. The repository root is `DOTFILES_ROOT` in shell and `REPO_ROOT` (or the `repo_root` parameter) in Python.

## Working rules

- `audit`, `check`, `doctor`, `format`, `lint`, `shell`, `secrets`, and `diff` (plus every external command they invoke) must stay strictly read-only.
- Every mutating task previews by default and mutates only with `--apply`; do not add `--dry-run` flags or mutate-by-default entrypoints. Preview or run the corresponding read-only check before mutating a host with `--apply`.
- Direction: `restore` makes live point at reference; `adopt` copies live back into reference.
- Compose modules through public functions only (`import-private-name` is enforced by Ruff).
- Report drift by location, file kind, and metadata only; never print or expose configuration contents in drift reports (byte comparison for regular files stays internal).
- Use `ruamel.yaml` for YAML reads and writes. Keep persistent Python lint and type policy in Ruff or ty.
- Never commit secrets. Track templates (`*.tpl.*`); keep materialized `*private*` files ignored. `mise run secrets` scans every tracked working-tree file via `gitleaks dir` in an isolated temp copy.
- Run `mise run verify` before finishing changes to scripts, tests, shell files, mappings, TOML, Markdown, workflows, commands, or services.

## Commands and services

- New command names use kebab-case. Runtime state, logs, and exported evidence live outside the repository.
- For executables under `commands/` and `services/`, shell is only a thin wrapper: at most 20 lines, no arrays, and no string processing (`${var%…}`, `${var//…}`, `=~`, `sed`, `awk`, `tr`, `cut`). Anything more is a Python command (`#!/usr/bin/python3` when stdlib-only and Python 3.9+ compatible for fast startup, or `uv run --script` with PEP 723 metadata when third-party packages are needed). Sourced shell fragments under `shell/` and `reference/` are outside this limit; `.agents/setup`, `.agents/resume`, and `.agents/environment.bash` stay Bash because Amp Orb bootstrap runs before mise or uv exist.
- A service executable owns its CLI, installation, removal, and dynamically generated launchd configuration; keep its tests and runbook beside it and do not add a second wrapper under `commands/`. `services/macos-session-health` is frozen at its current scope.
- Verify service changes through the relevant public CLI preview, tests, or lifecycle path.

## Dependency policy

Two tiers, in decreasing strictness:

1. Hard floor: Git and mise bootstrap the repository; `mise.toml` pins every executable the repository itself needs and `uv.lock` pins its Python packages. Keep `settings.auto_install = false` as the single bootstrap boundary; do not split it into narrower settings.
2. Optional host capabilities (`atuin`, `starship`, `zsh`, `tv`, `gum`, ...): guard every use (`command -v`, `[[ -d ]]`, `[[ -r ]]`), degrade gracefully when absent, and report the gap as a `check` warning with an install hint. Shared personal tools belong in the global mise reference; host-specific tools belong to that host's package manager. Neither path may install during inspection or shell startup.

If a tool participates in `mise run verify`, pin it through mise. If it is not pinnable through mise (such as `luajit` for Rex Lua tests), skip its scope loudly locally instead of failing, and install it explicitly in CI rather than adding cross-platform installers.

## Shell and mise on this host

These rules describe the reference Zsh setup; Linux Lite Bash uses `mise activate` in interactive shells and falls back to shims in non-interactive shells.

- Every Zsh, interactive or not, resolves mise tools through the shims that `.zshenv` puts first on `PATH`; Zsh never loads `mise activate`. `PATH` holds no `mise/installs/<tool>/<version>` directory, so an upgrade or install is visible on the next call in every shell and agent snapshot.
- Interactive Zsh defers `compinit` and ZLE plugins (`fzf-tab`, `zsh-autosuggestions`, `fast-syntax-highlighting`) until the first `zle-line-init`, so non-TTY `zsh -i -c` skips them and interactive terminals paint the first prompt immediately.
- Starship reads `DOTFILES_GH_USER`, `DOTFILES_MODAL_PROFILE`, and `DOTFILES_STICKY_NOTE` via `[env_var.*]`, populated in pure Zsh inside a `precmd` hook (`shell/zsh/env.zsh`) with mtime caching and zero forks per prompt.
- Project `[env]` values, `_.file`, `_.path`, and `_.python.venv` reach only processes mise launches: shims, `mise exec --`, and `mise run`. The shell itself does not see them; inspect them with `mise env`, and run non-mise programs that need them with `mise exec -- <command>`. Because a mise-launched process (`python3`, `uv`, `node`) inherits the launch directory's `[env]` (including `GH_TOKEN`) and prepends `mise/installs/<tool>/<version>` ahead of `shims/`, cross-org subprocesses that invoke `gh` must `cd` before calling the shim, use `/usr/bin/python3`, or run `mise exec -C <dir>`.
- In a project with `_.python.venv`, bare `python` is the mise interpreter, not the virtualenv. Use `uv run`, `mise exec -- python`, or `.venv/bin/python`.
- `gh` belongs to the shared mise baseline, so its shim applies directory `[env]` such as the `GH_TOKEN` that selects the account under a workspace (`[apps.workspace-mise]` tracks `~/Developer/{ipruning,jihuanshe}/mise.toml`, preserving any explicit caller `GH_TOKEN` override); `gh auth git-credential` used by Git resolves the same shim. Any untracked `mise.local.toml` that sets `GH_TOKEN` (such as `~/dotfiles/mise.local.toml` or `~/.config/skillshare/skills/mise.local.toml`) must keep the same `get_env` override guard; `mise run check` warns when it is missing.
- Always set `jihuanshe` remotes to the raw URL without a username (`https://github.com/jihuanshe/...`) and inspect the raw value with `git config --get remote.origin.url`. `~/.private.gitconfig` rewrites those remotes via `url."https://alex-jhs@github.com/jihuanshe/".insteadOf`, so `git remote -v` displays `alex-jhs@`, while Jihuanshe Git identity relies on `includeIf "hasconfig:remote.*.url:https://github.com/jihuanshe/**"` loading `~/.jihuanshe.gitconfig`; writing `alex-jhs@` into the remote breaks the `includeIf` match and falls back to the local machine identity.
- The global mise config enables `idiomatic_version_file_enable_tools = ["pnpm"]`, so a project that pins pnpm only through `package.json` `packageManager` gets that version. `auto_install = false` still applies: install a missing version with `mise install pnpm@<version>`.

## Multi-host rollout verification

After pushing structural dotfiles changes, preview with `mise run rollout` and sync/verify across `hetzner-hio1-ccx23`, `hetzner-hel1-ex63`, `mac-mini`, and `ser9pro` (Omarchy, `audit-only`) with `mise run rollout -- --apply` (pass `--host <alias>` to narrow).

- `mise run rollout -- --apply` runs `git pull --ff-only`, `mise exec -- uv sync --locked`, `mise run generate -- --offline --apply` (skipped on `audit-only` hosts), `prek install`, `check`, `verify`, and `diff`.
- `rollout` does not install newly pinned `mise.toml` tools or run `mise-sync`: when `mise.toml` pins change, run `mise install --locked <tools>` on each host first; when the global baseline changes, preview and run `mise run mise-sync -- --apply` on managed hosts so `mise doctor` stays clean.
- Reconcile drift manually without adding migration scripts to the repository: restore stale copies (`restore`), adopt genuine personal preferences (`adopt` and commit), and move host-specific overrides into private files such as `~/.zshenv.private.zsh`.
- After renaming or moving repository paths, grep unlinked host copies (such as `~/.z*`, `~/.bashrc`, and `~/.config/zed`) for `dotfiles/<old-path>`; `diff` misses Zsh on Linux Lite and manual configs on every host.
- On `audit-only` hosts (`ser9pro`), keep configs host-owned with minimal in-place edits instead of replacing files with symlinks.
- When waiting on extra parallel SSH commands across hosts, wait by PID instead of `pgrep -f ssh` (which matches interactive SSH sessions).

## Skillshare boundary

Global harness prompts and skills are owned by `ipruning/ops` (`skills/`). This repository may inspect the configured source and store its reference configuration, but it must not synchronize or rewrite global harness files.

## Commits and PR titles

- Both Git commit messages and GitHub PR titles follow [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/) with a required scope: `<type>(<scope>): <summary>`.
- Write `<summary>` in lowercase English imperative mood with no trailing period. Append `!` before `:` for breaking changes (and explain migration in the body or a `BREAKING CHANGE:` footer when needed), for example `feat(check): add host capability checks` or `refactor(repo)!: replace mackup with manifest.toml`.
- Allowed types: `feat`, `fix`, `perf`, `refactor`, `docs`, `test`, `chore`, `ci`. Choose `<scope>` from the primary area changed (such as `scripts`, `shell`, `check`, `host`, `mise`, `manifest`, `rex`, `commands`, `services`, `ci`, `docs`, `repo`).
- Because `main` uses squash merges (`manual/github-ruleset-main.json`), the PR title becomes the default-branch commit subject. Keep one logical change per commit and PR.
