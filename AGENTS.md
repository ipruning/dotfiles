# Agent Guidelines

This file governs work in this repository. Human-facing behavior and command
semantics live in `README.md`.

## Layout

Each top-level entry owns one primitive:

| Path | Primitive | Owner and rule |
| --- | --- | --- |
| `manifest.toml` | mapping | Declarative `[apps.<name>]` table mapping reference files to `$HOME` and `~/.config`, with `linux_lite = true` for Linux Lite hosts. |
| `scripts/` | task | Lean Python modules backing `mise run <task>`: `common`, `sync`, `generate`, `mise_sync`, `update`, `check`, `lint`, `host`, `zsh_profile`. |
| `reference/` | reference | Desired configuration files. Compared with live files, applied only by an explicit scoped `restore`. |
| `shell/` | shell fragment | Zsh and Bash files sourced by the reference startup files. |
| `commands/` | command | Independent user commands on the macOS `PATH`, indexed in `commands/README.md`. |
| `services/` | service | Self-installing tools that own their installation, launchd/systemd files, tests, and runbook. |
| `manual/` | manual config | Tracked configuration no task applies; the operator copies it by hand (browser extension settings, Zed configs, GitHub rulesets). |
| `generated/` | generated | Ignored local output written only by `mise run generate`. Never track it or read it as host truth. |
| `inventory/` | snapshot | Per-host software snapshots written only by `mise run inventory`; one point in time, never current host truth. |

On the host side, **live** means the file at its `$HOME` location. The
repository root is `DOTFILES_ROOT` in shell and `repo_root` in Python.

## Working rules

- `check`, `doctor`, `lint`, `shell`, `secrets`, and `diff` (plus every
  external command they invoke) must stay strictly read-only. Every mutating
  task previews by default and mutates only with `--apply`; do not add
  `--dry-run` flags or mutate-by-default entrypoints. Run the corresponding
  read-only check or preview before mutating the host with `--apply`.
- Direction: `restore` makes live point at reference; `adopt` copies live back
  into reference.
- Compose modules through public functions only (`import-private-name` is
  enforced by Ruff).
- Compare reference and live configuration by location and metadata; never
  expose configuration contents in drift reports.
- Use `ruamel.yaml` for YAML reads and writes. Persistent Python lint/type
  policy belongs in Ruff or ty.
- Never commit secrets. Track templates (`*.tpl.*`); keep materialized
  `*private*` files ignored. `mise run secrets` scans every tracked
  working-tree file via `gitleaks dir` in an isolated temp copy.
- Run `mise run verify` after changing Python tasks, shell files, mappings, or
  repository layout.

## Commands and services

- New command names use kebab-case. Runtime state, logs, and exported evidence
  live outside the repository.
- Shell is only a thin wrapper: at most 20 lines, no arrays, and no string
  processing (`${var%…}`, `${var//…}`, `=~`, sed, awk, tr, cut). Anything more
  is a Python command (`#!/usr/bin/python3` when stdlib-only and Python 3.9+
  compatible for fast startup, or `uv run --script` with PEP 723 metadata when
  third-party packages are needed). Exception: the Orb bootstrap
  `.agents/setup` installs mise before mise, uv, or a managed Python exist, so
  it stays Bash (as do `.agents/resume` and the sourced
  `.agents/environment.bash`).
- A service's executable owns its CLI, installation, removal, and dynamically
  generated launchd/systemd configuration; keep its tests and runbook beside it
  and do not add a second wrapper under `commands/`. `services/macos-session-health`
  is frozen at its current scope.
- Verify service changes through the relevant public CLI preview, tests, or
  lifecycle path.

## Dependency policy

Two tiers, in decreasing strictness:

1. Hard floor: Git and mise bootstrap the repository; `mise.toml` pins every
   executable the repository itself needs and `uv.lock` pins its Python
   packages. Nothing else is required.
2. Optional host capabilities (atuin, starship, zsh, tv, gum, ...): guard every
   use (`command -v`, `[[ -d ]]`, `[[ -r ]]`), degrade gracefully when absent,
   and report the gap as a `check` warning with an install hint. Shared
   personal tools may be declared in the global mise reference; host-specific
   tools belong to that host's package manager. Neither path may install
   during inspection or shell startup.

If a tool participates in `mise run verify`, it must be pinnable through mise.
If it is not pinnable, the gate must skip its scope loudly instead of failing.
Do not add cross-platform installers for optional tools.

## Shell and mise on this host

These rules describe the reference Zsh setup; Linux Lite Bash uses
`mise activate`.

- Every Zsh, interactive or not, resolves mise tools through the shims that
  `.zshenv` puts first on `PATH`; Zsh never loads `mise activate`. `PATH` holds
  no `mise/installs/<tool>/<version>` directory, so an upgrade or install is
  visible on the next call in every shell and agent snapshot.
- Interactive Zsh defers `compinit` and ZLE plugins (`fzf-tab`,
  `zsh-autosuggestions`, `fast-syntax-highlighting`) until the first
  `zle-line-init`, so non-TTY `zsh -i -c` skips them and interactive terminals
  paint the first prompt immediately.
- Starship reads `DOTFILES_GH_USER`, `DOTFILES_MODAL_PROFILE`, and
  `DOTFILES_STICKY_NOTE` via `[env_var.*]`, populated in pure Zsh inside a
  `precmd` hook (`shell/zsh/env.zsh`) with mtime caching and zero forks per
  prompt.
- Project `[env]` values, `_.file`, `_.path`, and `_.python.venv` reach only
  processes mise launches: shims, `mise exec --`, and `mise run`. The shell
  itself does not see them; inspect them with `mise env`, and run non-mise
  programs that need them with `mise exec -- <command>`.
- In a project with `_.python.venv`, bare `python` is the mise interpreter, not
  the virtualenv. Use `uv run`, `mise exec -- python`, or `.venv/bin/python`.
- `gh` belongs to the shared mise baseline, so its shim applies directory
  `[env]` such as the `GH_TOKEN` that selects the account under a workspace;
  `gh auth git-credential` used by Git resolves the same shim.
- `~/.private.gitconfig` rewrites `jihuanshe` remotes via
  `url."https://alex-jhs@github.com/jihuanshe/".insteadOf`, while company Git
  identity relies on
  `includeIf "hasconfig:remote.*.url:https://github.com/jihuanshe/**"` loading
  `~/.jihuanshe.gitconfig`. Because `git remote -v` displays the rewritten URL
  with `alex-jhs@`, always write the raw URL without a username
  (`https://github.com/jihuanshe/...`) when setting a `jihuanshe` remote (read
  the raw value with `git config --get remote.origin.url`), or `includeIf` will
  not match and commits will fall back to the local machine identity.
- `.zshenv` puts `~/.bun/bin` on `PATH` for `bun add -g` packages.
- The global mise config enables `idiomatic_version_file_enable_tools =
  ["pnpm"]`, so a project that pins pnpm only through `package.json`
  `packageManager` gets that version. `auto_install = false` still applies:
  install a missing version with `mise install pnpm@<version>`.

## Multi-host rollout verification

After pushing structural dotfiles changes, verify on `hetzner-hio1-ccx23`
(Debian root, `/root/dotfiles`), `hetzner-hel1-ex63`, `mac-mini`, and `ser9pro`
(Omarchy, `audit-only`):

- On each host, run `git pull --ff-only`, install any newly pinned tools from
  `mise.toml` (`mise install <tools>`), and run `mise exec -- uv sync --locked`
  before `mise run check`/`diff`/`verify`. Managed hosts also preview and apply
  `mise run mise-sync -- --apply` so `mise doctor` stays clean.
- Reconcile drift manually without adding migration scripts to the repository:
  restore stale copies (`restore`), adopt genuine personal preferences (`adopt`
  and commit), and move host-specific overrides into private files (such as
  `~/.zshenv.private.zsh`).
- After renaming or moving repository paths, grep unlinked host copies (such as
  `~/.z*`, `~/.bashrc`, `~/.config/zed`) for `dotfiles/<old-path>` references;
  `diff` alone misses them because `linux-lite` skips Zsh and Zed.
- On `audit-only` hosts (`ser9pro`), keep configs host-owned with minimal
  in-place edits rather than replacing files with symlinks.
- When waiting on parallel SSH commands across hosts, wait by PID instead of
  `pgrep -f ssh` (which matches interactive SSH sessions).

## Skillshare boundary

Global harness prompts and skills are owned by the Skillshare source repo.
This repository may inspect the configured source and store its reference
configuration, but it must not synchronize or rewrite global harness files.

## Commits

- Follow Conventional Commits with a scope, for example
  `feat(check): add host capability checks`.
