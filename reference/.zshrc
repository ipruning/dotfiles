if [[ -n $ZSH_TRACE_STARTUP ]]; then
  zmodload zsh/datetime
  exec 2>"${ZSH_TRACE_FILE:-/tmp/zsh_profile_$$.log}"
  setopt xtrace prompt_subst
  PS4='+$EPOCHREALTIME> '
fi

(( $+functions[_dotfiles_maybe_skip_global_zshrc] )) && unfunction _dotfiles_maybe_skip_global_zshrc
unset _dotfiles_zshenv_src _dotfiles_zshenv_dir

# Pure-Zsh mirror of macOS `/etc/zshrc` when `.zshenv` or `.zprofile` skipped
# it to avoid the per-start `$(locale LC_CTYPE)` subprocess fork. Drift against
# `/etc/zshrc` invalidates `generated/macos-etc-zshrc.stamp` (falling back to
# native `/etc/zshrc`) and is flagged via `MACOS_ETC_ZSHRC_SHA256` in `scripts/common.py`.
if (( ${+_dotfiles_skipped_global_zshrc} )); then
  unset _dotfiles_skipped_global_zshrc
  setopt global_rcs
  # Fast-path only exported locale setups known to match macOS `/usr/bin/locale LC_CTYPE`;
  # fall back to `/usr/bin/locale` when any locale parameter is unexported, `PATH_LOCALE`
  # is set, or values are outside the known-good set (e.g. `LANG=UTF-8`).
  if [[ ! -x /usr/bin/locale ]]; then
    setopt COMBINING_CHARS
  else
    () {
      local v
      for v in LC_ALL LC_CTYPE LANG LC_COLLATE LC_MONETARY LC_NUMERIC LC_TIME LC_MESSAGES; do
        if (( ${(P)+v} )) && [[ ${(Pt)v} != *export* ]]; then
          [[ $(/usr/bin/locale LC_CTYPE) == UTF-8 ]] && setopt COMBINING_CHARS
          return
        fi
      done
      if [[ -n ${PATH_LOCALE:-} ]]; then
        [[ $(/usr/bin/locale LC_CTYPE) == UTF-8 ]] && setopt COMBINING_CHARS
      elif [[ -n ${LC_ALL:-} ]]; then
        if [[ $LC_ALL == (C|en_US|en_GB|zh_CN|zh_TW|ja_JP).UTF-8 && -f /usr/share/locale/$LC_ALL/LC_CTYPE ]]; then
          setopt COMBINING_CHARS
        elif [[ $LC_ALL != (C|POSIX) && $(/usr/bin/locale LC_CTYPE) == UTF-8 ]]; then
          setopt COMBINING_CHARS
        fi
      elif [[ -z ${LC_COLLATE:-}${LC_MONETARY:-}${LC_NUMERIC:-}${LC_TIME:-}${LC_MESSAGES:-} ]]; then
        if [[ -z ${LC_CTYPE:-} ]]; then
          if [[ ${LANG:-} == (C|en_US|en_GB|zh_CN|zh_TW|ja_JP).UTF-8 && -f /usr/share/locale/$LANG/LC_CTYPE ]]; then
            setopt COMBINING_CHARS
          elif [[ -n ${LANG:-} && $LANG != (C|POSIX) && $(/usr/bin/locale LC_CTYPE) == UTF-8 ]]; then
            setopt COMBINING_CHARS
          fi
        elif [[ ( $LC_CTYPE == UTF-8 || $LC_CTYPE == (C|en_US|en_GB|zh_CN|zh_TW|ja_JP).UTF-8 ) \
             && -f /usr/share/locale/$LC_CTYPE/LC_CTYPE \
             && ( -z ${LANG:-} || $LANG == (C|POSIX) || ( $LANG == (C|en_US|en_GB|zh_CN|zh_TW|ja_JP).UTF-8 && -f /usr/share/locale/$LANG/LC_CTYPE ) ) ]]; then
          setopt COMBINING_CHARS
        elif [[ $(/usr/bin/locale LC_CTYPE) == UTF-8 ]]; then
          setopt COMBINING_CHARS
        fi
      elif [[ $(/usr/bin/locale LC_CTYPE) == UTF-8 ]]; then
        setopt COMBINING_CHARS
      fi
    }
  fi
  disable log
  HISTFILE=${ZDOTDIR:-$HOME}/.zsh_history
  HISTSIZE=2000
  SAVEHIST=1000
  setopt BEEP
  if [[ -r ${ZDOTDIR:-$HOME}/.zkbd/${TERM}-${VENDOR} ]]; then
    source "${ZDOTDIR:-$HOME}/.zkbd/${TERM}-${VENDOR}"
  else
    typeset -g -A key
    () {
      local cap name
      for cap name in \
        kf1 F1 kf2 F2 kf3 F3 kf4 F4 kf5 F5 \
        kf6 F6 kf7 F7 kf8 F8 kf9 F9 kf10 F10 \
        kf11 F11 kf12 F12 kf13 F13 kf14 F14 kf15 F15 \
        kf16 F16 kf17 F17 kf18 F18 kf19 F19 kf20 F20 \
        kbs Backspace kich1 Insert kdch1 Delete khome Home kend End \
        kpp PageUp knp PageDown kcuu1 Up kcub1 Left kcud1 Down kcuf1 Right
      do
        [[ -n ${terminfo[$cap]:-} ]] && key[$name]=$terminfo[$cap]
      done
    }
  fi
  [[ -n ${key[Delete]:-} ]] && bindkey "${key[Delete]}" delete-char
  [[ -n ${key[Home]:-} ]] && bindkey "${key[Home]}" beginning-of-line
  [[ -n ${key[End]:-} ]] && bindkey "${key[End]}" end-of-line
  [[ -n ${key[Up]:-} ]] && bindkey "${key[Up]}" up-line-or-search
  [[ -n ${key[Down]:-} ]] && bindkey "${key[Down]}" down-line-or-search
  PS1="%n@%m %1~ %# "
  [[ -n ${TERM_PROGRAM:-} && -r "/etc/zshrc_$TERM_PROGRAM" ]] && source "/etc/zshrc_$TERM_PROGRAM"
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
