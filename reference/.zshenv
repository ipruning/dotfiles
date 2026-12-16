# .zshenv is read by every zsh: login, interactive, scripts, and `zsh -c`.
# Keep it silent and cheap. Do not run `mise activate`, `brew shellenv`,
# compinit, prompts, plugins, network calls, or anything that can print output.

typeset -U path

# Single source of truth for the base executable path.
#
# Why here instead of `.zprofile`: many agents, IDEs, and automations execute
# non-login zsh commands, so `.zprofile` is never read. Every zsh, interactive
# or not, resolves mise tools through shims: agents snapshot the interactive
# PATH once per session, and shims pick up upgrades and per-directory versions
# at each call, while `mise activate` would pin version directories into PATH.
_dotfiles_core_path() {
  if [[ ${OSTYPE:-} == darwin* ]]; then
    # Rex's macOS bundle keeps its CLI under Application Support (Versions/Current)
    # or inside /Applications/Rex.app's helper bundle, and only adds REX_BIN_DIR
    # inside Rex-hosted shells. Expose it here so IDE terminals and inbound SSH
    # sessions can invoke `rex` too.
    local rex_bin="$HOME/Library/Application Support/com.superlogical.rex/RexServer/Versions/Current/Rex Server.app/Contents/MacOS"
    local rex_app_bin="/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS"
    if [[ -d "$rex_bin" ]]; then
      path=("$rex_bin" $path)
    elif [[ -d "$rex_app_bin" ]]; then
      path=("$rex_app_bin" $path)
    fi
    # Intel Homebrew, Apple Silicon Homebrew. Add bin and sbin when present so
    # restored dotfiles work across Macs without conditional edits.
    [[ -d /usr/local/sbin ]] && path=(/usr/local/sbin $path)
    [[ -d /usr/local/bin ]] && path=(/usr/local/bin $path)
    [[ -d /opt/homebrew/sbin ]] && path=(/opt/homebrew/sbin $path)
    [[ -d /opt/homebrew/bin ]] && path=(/opt/homebrew/bin $path)
    # Repository commands are a macOS-only surface. Keeping them out of the
    # cross-platform mise [env] config means restoring that config on Linux can
    # never shadow system tools.
    [[ -d "$HOME/dotfiles/commands" ]] && path=("$HOME/dotfiles/commands" $path)
  fi

  # Global packages from `bun add -g`. The global mise `[env] _.path` entry for
  # this directory reaches only mise-launched processes, not the zsh PATH.
  [[ -d "$HOME/.bun/bin" ]] && path=("$HOME/.bun/bin" $path)

  # mise's installer and other per-user executables use this cross-platform
  # location. It must be available before interactive initialization so a
  # direct Linux Zsh session can discover mise without first passing through Bash.
  [[ -d "$HOME/.local/bin" ]] && path=("$HOME/.local/bin" $path)

  # Static equivalent of `mise activate zsh --shims`. Prefer this over calling
  # `mise` here because this file must also bootstrap shells where `mise` is not
  # on PATH yet.
  [[ -d "$HOME/.local/share/mise/shims" ]] && path=("$HOME/.local/share/mise/shims" $path)

  # OrbStack CLI tools (appended, matching ~/.orbstack/shell/init.zsh).
  [[ -d "$HOME/.orbstack/bin" ]] && path+=("$HOME/.orbstack/bin")

  export PATH
}

_dotfiles_core_path

# Non-interactive tools read these too; on macOS, tools that honor XDG would
# otherwise fall back to ~/Library/Application Support.
export XDG_CONFIG_HOME="$HOME/.config"
export HOMEBREW_NO_ANALYTICS=1

# Optional machine/private environment. Materialize it deliberately from
# `reference/.zshenv.private.tpl.zsh`; repository tasks never inject secrets.
# Missing private env must not break PATH bootstrap or non-interactive shells.
[[ -r "$HOME/.zshenv.private.zsh" ]] && source "$HOME/.zshenv.private.zsh"

# Amp already gets these instructions from its workspace, user and local settings.
_dotfiles_amp_guidance() {
  local shared="$HOME/Developer/ipruning/ops/skills/extras/shared/AGENTS.md" file
  [[ -f $shared ]] || shared="$HOME/.config/skillshare/skills/extras/shared/AGENTS.md"
  [[ -f $shared ]] || return 0
  local -aU ignored
  ignored=(${(s.:.)AMP_IGNORE_GUIDANCE_FILES} "$shared")
  for file in "$HOME"/{.codex/AGENTS.md,.claude/CLAUDE.md,.pi/agent/AGENTS.md,.gemini/config/AGENTS.md}; do
    [[ -L $file && $file -ef $shared ]] && ignored+=("$file")
  done
  export AMP_IGNORE_GUIDANCE_FILES="${(j.:.)ignored}"
}

_dotfiles_amp_guidance
