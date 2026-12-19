# dotfiles

Personal configuration references and maintenance tasks for macOS and Linux hosts. The repository reports drift and missing capabilities; it never overwrites `$HOME` or rebuilds a machine on its own.

Repository layout, Conventional Commits for commits and PR titles, and agent rules live in [AGENTS.md](AGENTS.md). Independent macOS commands live in [commands/README.md](commands/README.md); macOS services live in [Services](#services).

## Daily maintenance

| Intent | Preview | Apply |
| --- | --- | --- |
| Inspect this host | `mise run check` | read-only |
| Compare reference and live configuration | `mise run diff` | read-only |
| Update host tools, installed locked mise tools, and generated shell state | `mise run update` | `mise run update -- --apply` |
| Advance shared mise and Yazi baselines (maintenance host) | `mise run upgrade-tools` | `mise run upgrade-tools -- --apply` |
| Upgrade everything and verify | `mise run upgrade-all` | `mise run upgrade-all -- --apply` |
| Link mise config and install missing baseline tools | `mise run mise-sync` | `mise run mise-sync -- --apply` |
| Regenerate `generated/` | `mise run generate` | `mise run generate -- --apply` |
| Pull and verify configured remote hosts | `mise run rollout` | `mise run rollout -- --apply` |
| Diagnose failures | `mise run doctor` | read-only |
| Audit locked tool/package CVEs | `mise run audit` | read-only |

Every mutating task previews by default and writes only with `--apply`; pass task flags after `--` (for example `mise run update -- --apply`). Commands own their own CLI flags.

- `upgrade-all` with `--apply` updates mise itself, advances the shared mise and Yazi baselines, updates Homebrew formulae/casks and other host tools, runs `mise run verify` (even if an independent host updater fails), and reports remaining manual updates (`mas`, repository `mise.toml` pins, and `uv.lock`). It does not commit or push repository changes.
- `rollout` checks `hetzner-hio1-ccx23`, `hetzner-hel1-ex63`, `mac-mini`, and `ser9pro` (`audit-only`) in parallel; pass `--host <alias>` (repeatable) to filter. With `--apply`, it runs `git pull --ff-only`, `mise exec -- uv sync --locked`, `mise run generate -- --offline --apply` (skipped on `audit-only` hosts), `prek install`, `check`, `verify`, and `diff`.
- Baseline updates are single-writer: advance in one checkout, verify and commit, then pull on other hosts and run `mise run update -- --apply`.

## Start

Git and mise are the only bootstrap requirements. Bootstrap a managed host with:

```bash
curl -fsSL https://mise.run | MISE_SELF_UPDATE_MINIMUM_RELEASE_AGE=0s sh
export PATH="$HOME/.local/bin:$PATH"
git clone https://github.com/ipruning/dotfiles.git ~/dotfiles
cd ~/dotfiles
mise trust
mise install --locked actionlint gitleaks prek python rumdl shellcheck stylua tombi uv zizmor
mise exec -- uv sync --locked
mise run mise-sync
mise run mise-sync -- --apply
```

- Keep the standalone binary at `~/.local/bin/mise` as the single owner (it supports `mise self-update`; `min_version = 2026.11.15` in both mise configs is only a compatibility floor for version-5 lockfiles and sidecars). A second copy from Homebrew or apt can bind shell activation to the wrong binary.
- Name repository tools explicitly; a bare `mise install --locked` also loads the global configuration and installs every host-wide tool.
- On macOS, `reference/.zshenv` adds `~/dotfiles/commands` to `PATH` when present.

### Host-local ownership policy

When the operating system or another platform owns mise or global configuration, create untracked `~/.config/dotfiles/policy.toml` before running tasks and skip `mise run mise-sync -- --apply`:

```toml
mode = "audit-only"
mise_path = "/usr/bin/mise"
```

`audit-only` keeps read-only tasks and previews working, and blocks `--apply` on local mutating tasks before anything is written. `mise_path` overrides `~/.local/bin/mise` as the canonical mise binary for shim checks and skips `mise self-update`. Under `audit-only`, `check` skips optional-tool warnings and `generated/functions` checks while still checking required executables, canonical mise and shims, private Git config and permissions, dangling repo links, and Skillshare config. Invalid policies fail closed. The policy does not govern `rollout` or `commands/`.

## Development checks

`mise run verify` is the gate for local work and GitHub Actions (Linux x64 and macOS ARM64): `format` (check-only: Ruff across all tracked Python files, StyLua, tombi, rumdl), `lint`, `secrets` (`gitleaks`), `shell`, `typecheck` (`ty`), `test` (`pytest`), and `workflows` (`actionlint`, `zizmor`). CI installs `luajit` for Rex Lua behavioral tests (skipped locally when `luajit`/`lua` is absent) and fails if verification changes any file. Amp Orbs provision through `.agents/setup` and check offline with `.agents/resume`; they never apply host configuration.

- `lint` inspects repository paths, `manifest.toml`, mise alias uniqueness, and dangling symlinks with the same result on every host.
- `secrets` scans every tracked working-tree file via `gitleaks dir` in an isolated temp directory; GitHub Actions also scans the PR/push commit range with `gitleaks git`.
- `shell` runs `bash -n`, `sh -n`, and ShellCheck on Bash/POSIX shell files, and `zsh -n` where zsh is installed.

### Television TUI acceptance

Cable changes need an interactive Rex check because shell syntax checks cannot catch Television template rendering failures. Use an isolated session and exercise the same trigger a user types, then inspect both the terminal capture and the rendered app screen.

```bash
created=$(rex new tv-cable-e2e -c "$HOME" --window terminal --interactive --json -- zsh -i)
session=$(printf '%s' "$created" | jq -er '.session_id')
block=$(printf '%s' "$created" | jq -er '.initial_windows[0].block_ids[0]')
rex send -s "$session" -b "$block" 'ssh '
rex send-key -s "$session" -b "$block" ctrl+t
rex capture -s "$session" -b "$block" --trim --unwrap
rex -C macbook do session.select session_id="$session"
screencapture -x .amp/in/artifacts/tv-cable-e2e.png
```

Check that the expected channel opens, candidates from included SSH files appear, the preview renders host details, and the action reaches the expected shell or remote prompt. Inspect the screenshot with the media viewer, run `mise run verify`, then close the isolated session with `rex kill "$session"`.

## Configuration drift

`diff` compares paths under `reference/` with their `$HOME` counterparts using `manifest.toml`. It reports locations and file kinds and compares the bytes of matching regular files. Drift exits 0; an incomplete inspection exits non-zero. On Linux, `diff` selects `linux_lite = true` entries by default; pass `--all` to audit every stored reference.

```bash
mise run diff
mise run diff -- git
mise run diff -- --require-links
```

`restore` and `adopt` are application-scoped mirrors; there is no restore-all:

- `mise run restore -- <app> --apply` moves each changed live path into `~/.local/state/dotfiles/restore-backups/` and links it to the reference.
- `mise run adopt -- <app> --apply` copies live files into `reference/` (removing deleted files inside mapped directories; remove deleted top-level entries from `manifest.toml` instead). It writes only inside the repository and refuses while affected reference paths have uncommitted changes or ignored data. Never commit secrets.

Applications that save by atomic replace (LinearMouse, btop) turn a link back into a file or write through it; reconcile with `restore` or `adopt`. Host-specific environment belongs in `~/.zshenv.private.zsh`, which the reference `.zshenv` sources.

## Linux Lite

```bash
mise run setup-linux-lite
mise run setup-linux-lite -- --apply
exec bash
```

This adds one marked block to `~/.bashrc` (before Ubuntu's non-interactive early return) that loads `shell/bash/init.bash`, and adds `~/.private.gitconfig` to Git's includes; re-running rewrites the block in place. The Bash module prepends `~/.local/bin` and `~/.bun/bin`, activates mise in interactive shells (falling back to shims in non-interactive shells), guards Starship, Atuin (`Ctrl-R`), and Zoxide (`j`), and provides `..`, `...`, `rxs`, and path-segment `Ctrl-W`. It does not create an identity, install tools, clone private repositories, sync Skillshare, or expose `commands/`.

The Linux Lite profile covers Git, mise, Rex, Amp, Atuin, and btop, and reports missing optional capabilities as warnings.

The full Zsh reference is safe on Linux (`mise run restore -- zsh --apply`): `.zshrc` loads `shell/zsh/` and generated completions on every platform, while `.zshenv` adds `commands/` to `PATH` only on macOS, so repository commands never shadow Linux system tools. Optional integrations degrade when their tools are absent.

## Global mise baseline

`reference/.config/mise/config.toml` and its multi-platform `mise.lock` define the shared personal toolset wanted on every personal host. Project tools belong in that project's mise config; services use a distribution package or `<canonical-mise> -C <project> exec -- <tool>`, never global shims.

`mise-sync` with `--apply` backs up and links the live config to the reference, installs locked Go, Node, Ruby, and Rust runtimes first (so `cargo:` builds do not race an older compiler), installs the full locked baseline, and rebuilds shims with `~/.local/bin` first on `PATH`. A tool declared only in the live config blocks apply until you move it into the baseline, move it to its project, or remove it. On an `audit-only` host, preview is a counterfactual comparison.

`update` installs locked versions of tools already present. `upgrade-tools` refreshes the shared lock on every configured platform with `mise lock --global --bump` (including tools absent on the maintenance host, while keeping exact pins and refs fixed), and runs `ya pkg upgrade` when `~/.config/yazi/package.toml` links to this checkout:

```bash
mise run upgrade-tools -- --apply
mise run update -- --apply
mise run verify
git diff -- reference/.config/mise reference/.config/yazi/package.toml
```

Commit referenced `reference/.config/mise/locks/` sidecars with the lock and drop unreferenced sidecars. Artifact-capable backends lock by platform URL and checksum; `npm:` (`aube`) and `pypi:` (`uv`) lock dependency graphs via sidecars; `core:rust`, `cargo:`, `gem:`, and `go:` lock by version or revision.

Tool owners:

| Tool | Owner |
| --- | --- |
| GitHub CLI, Hunk, Lazygit, Lazydocker, Starship, Zoxide, Skillshare | shared mise baseline on every platform; GitHub CLI runs through its shim so directory `[env]` values such as `GH_TOKEN` apply |
| Atuin | shared baseline, compiled per host from the pinned fork revision; only `config.toml` is restored |
| btop | Homebrew on macOS; shared baseline on Linux (Debian's 1.2/1.3 rewrite the linked config) |
| Pi | official installer under `~/.pi/agent/install` (`curl -fsSL https://pi.dev/install.sh \| sh`) |
| Codex | host package manager (Homebrew, APT, Omarchy); version differences are not drift |

## Host health and doctor

- `check` reports required executables (`git`, `mise`, `uv`, `python`), canonical mise and shim targets, private Git identity and permissions, dangling repo links, Skillshare YAML, and (on managed hosts) optional tools and `generated/functions`.
- `doctor` adds `lint`, `diff`, `rex` config diagnostics when `rex` is installed, and external read-only probes (`mise doctor`, `brew doctor`, `gh auth status`); it skips `skillshare doctor`, which can write.
- `audit` runs on-demand online vulnerability checks (`mise audit --json`, `uv audit --locked`) as non-blocking warnings.
- `clean` previews `mise prune`, `brew autoremove`, and `brew cleanup`, and runs them only with `--apply`.

## Host updates

`update` with `--apply` runs, in order and independently of earlier failures:

- `brew update`, `brew upgrade --formula`, and `brew upgrade --cask` (no sudo);
- `mise self-update` (standalone owner only), `mise install --locked` for already-installed shared tools, and `mise reshim --force`;
- `bun update -g` (when `~/.bun/install/global/package.json` exists), `uv tool upgrade --all`, `tldr --update`, `ya pkg install --discard`, and `gh extension upgrade --all`;
- native self-updaters (`sprite`, `amp`, `agy`, `claude`, `tigris`, `pi` plus `pi update --extensions`, `codex`, `droid`, `grok`, `claude-science`, `ntn`, `rotom`, `jh`) only when the executable lives in its own install root (mise, Homebrew, and unknown owners are skipped; `jh upgrade` requires an active `jh auth login --remote` session);
- `mise run generate -- --offline --apply`.

`update` never changes the shared declaration, installs missing tools, restores configuration, pulls Git, cleans versions, or restarts services or shells. A live declaration that differs from the reference makes the mise step report the conflict.

## Generated state

`generated/` is an ignored local cache (`fd -HI generated` to inspect); shell startup only loads it.

`generate` writes shell integrations and completions with the host's mise and restores pinned Zsh plugins. Unchanged outputs report `unchanged`; clean plugins at their pinned commit skip fetching; dirty plugin checkouts are reported, not reset; generator errors keep existing files. `--offline` skips network plugin refreshes, so a first setup needs an online `generate`. Open a new shell after files change.

Generated Atuin and Zoxide integrations for Zsh and Bash call the shared mise binaries directly to bypass shims; set `DOTFILES_ATUIN_USE_SHIM=1` or `DOTFILES_ZOXIDE_USE_SHIM=1` if a shell needs a project's mise version or `[env]` values.

## Host inventory

`mise run inventory -- --apply` writes `inventory/<host>/` snapshots of installed software (Brewfile, applications, gh extensions, Setapp). A failed collector or an invalid empty result leaves the snapshot untouched.

## Services

`ipruning/ops` owns the macOS launchd services (`macos-session-health`, `cursoruiviewservice-watchdog`, `rex-watch`, maxfiles, and net sysctl tuning); install, check, and remove them with [hosts/macbook/README.md](https://github.com/ipruning/ops/blob/main/hosts/macbook/README.md).

## Skillshare

`ipruning/ops` (`skills/`) owns global harness prompts, skills, and sync workflows (`mise run skills:sync`, `mise run skills:update-jihuanshe`). This repository stores only the portable configuration (`reference/.config/skillshare/config.yaml`, restored via `mise run restore -- skillshare --apply`).

Before running manual `skillshare sync`, preview without `--force` (`--force` plans pruning external symlinks such as Surge or Omarchy built-in skills):

```bash
skillshare sync --all --global --dry-run --json
```

Targets merge, so `local > 0` with `pruned == 0` keeps local entries; only `pruned > 0` plans deletion and requires explicit confirmation. In `skillshare diff --json`, `action: remove` with `is_sync: false` describes direction, not a planned deletion. A failed preview means inspection is incomplete.

## License

See `LICENSE`.
