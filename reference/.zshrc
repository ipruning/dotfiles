if [[ -n $ZSH_TRACE_STARTUP ]]; then
  zmodload zsh/datetime
  exec 2>"${ZSH_TRACE_FILE:-/tmp/zsh_profile_$$.log}"
  setopt xtrace prompt_subst
  PS4='+$EPOCHREALTIME> '
fi

typeset -U path
typeset -U fpath

if [[ -n ${DOTFILES_ROOT:-} ]]; then
  if [[ ! -d $DOTFILES_ROOT || ! -r $DOTFILES_ROOT/shell/zsh/env.zsh ]]; then
    print -u2 -- "DOTFILES_ROOT is invalid: $DOTFILES_ROOT (expected shell/zsh/env.zsh)"
    return 1
  fi
  DOTFILES_ROOT=${DOTFILES_ROOT:A}
else
  DOTFILES_ROOT=${${(%):-%N}:A:h:h}
fi
typeset -gx DOTFILES_ROOT

# .zshrc is interactive-only. Base PATH belongs in `.zshenv`; do not call
# path_helper here because it can reorder PATH after our non-interactive-safe
# setup. Keep Homebrew metadata and completion paths here for interactive use.
if [[ ${OSTYPE:-} == darwin* ]]; then
  if [[ -d /opt/homebrew ]]; then
    export HOMEBREW_PREFIX="/opt/homebrew"
    export HOMEBREW_CELLAR="/opt/homebrew/Cellar"
    export HOMEBREW_REPOSITORY="/opt/homebrew"

    [[ -d /opt/homebrew/share/zsh/site-functions ]] && \
      fpath=(/opt/homebrew/share/zsh/site-functions $fpath)
    export INFOPATH="/opt/homebrew/share/info:${INFOPATH:-}"
  elif [[ -d /usr/local/Homebrew ]]; then
    export HOMEBREW_PREFIX="/usr/local"
    export HOMEBREW_CELLAR="/usr/local/Cellar"
    export HOMEBREW_REPOSITORY="/usr/local/Homebrew"

    [[ -d /usr/local/share/zsh/site-functions ]] && \
      fpath=(/usr/local/share/zsh/site-functions $fpath)
    export INFOPATH="/usr/local/share/info:${INFOPATH:-}"
  fi
fi

GENERATED_COMPLETIONS_DIR="$DOTFILES_ROOT/generated/completions"

[[ -d "$GENERATED_COMPLETIONS_DIR" ]] && fpath=("$GENERATED_COMPLETIONS_DIR" $fpath)
[[ -d "$HOME/.orbstack/shell/completions/zsh" ]] && fpath+=("$HOME/.orbstack/shell/completions/zsh")

# Defer compinit until first zle-line-init so non-TTY `zsh -i -c` skips it and
# interactive terminals paint the first prompt before building completions.
typeset -ga _dotfiles_compdef_queue=()
compdef() {
  _dotfiles_compdef_queue+=("${(pj:\0:)@}")
}
_dotfiles_init_compinit() {
  (( $+functions[compdef] )) && unfunction compdef
  autoload -Uz compinit
  local -a stale_compdumps
  stale_compdumps=( ~/.zcompdump(N.mh+24) )
  if [[ ! -s ~/.zcompdump ]] || (( ${#stale_compdumps} )); then
    compinit -i
    [[ -s ~/.zcompdump ]] && zcompile ~/.zcompdump
  else
    compinit -i -C
    [[ -s ~/.zcompdump && ( ! -s ~/.zcompdump.zwc || ~/.zcompdump -nt ~/.zcompdump.zwc ) ]] && zcompile ~/.zcompdump
  fi
  local entry
  for entry in "${_dotfiles_compdef_queue[@]}"; do
    compdef "${(@0)entry}"
  done
  unset _dotfiles_compdef_queue
  unfunction _dotfiles_init_compinit
}

ZSH_SHELL_DIR="$DOTFILES_ROOT/shell/zsh"

[[ -d "$ZSH_SHELL_DIR" ]] && {
  config_files=(
    "$ZSH_SHELL_DIR/aliases.zsh"
    "$ZSH_SHELL_DIR/zle.zsh"
    "$ZSH_SHELL_DIR/env.zsh"
    "$ZSH_SHELL_DIR/env.private.zsh"
    "$ZSH_SHELL_DIR/completions.zsh"  # after env.zsh so fzf-tab plugin is loaded first
  )
  for file in "${config_files[@]}"; do
    if [[ -e "$file" ]]; then
      if [[ "$file" == *.private.zsh && -o xtrace ]]; then
        setopt no_xtrace
        builtin source "$file"
        setopt xtrace
      else
        builtin source "$file"
      fi
    fi
  done
}

unset GENERATED_COMPLETIONS_DIR ZSH_SHELL_DIR config_files file

[[ -n $ZSH_TRACE_STARTUP ]] && setopt no_xtrace

:
