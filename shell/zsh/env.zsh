if [[ -n ${DOTFILES_ROOT:-} ]]; then
  if [[ ! -d $DOTFILES_ROOT || ! -r $DOTFILES_ROOT/shell/zsh/env.zsh ]]; then
    print -u2 -- "DOTFILES_ROOT is invalid: $DOTFILES_ROOT (expected shell/zsh/env.zsh)"
    return 1
  fi
  DOTFILES_ROOT=${DOTFILES_ROOT:A}
else
  DOTFILES_ROOT=${${(%):-%N}:A:h:h:h}
fi
typeset -gx DOTFILES_ROOT

GENERATED_FUNCTIONS_DIR="$DOTFILES_ROOT/generated/functions"

# 👇 zsh Theme
if command -v starship >/dev/null 2>&1 && [[ -f "$GENERATED_FUNCTIONS_DIR/_starship.zsh" ]]; then
  source "$GENERATED_FUNCTIONS_DIR/_starship.zsh" || eval "$(starship init zsh)"
  # Skip spawning a second `starship prompt --right` on every prompt unless opted in.
  [[ -z ${DOTFILES_STARSHIP_RPROMPT:-} ]] && unset RPROMPT

  # Populate Starship env_var modules in pure Zsh (zero forks per prompt).
  zmodload -F zsh/stat b:zstat 2>/dev/null
  typeset -g _dotfiles_gh_hosts_key="" _dotfiles_gh_default_user=""
  typeset -g _dotfiles_modal_mtime="" _dotfiles_modal_cached=""
  _dotfiles_refresh_prompt_env() {
    local dir="$PWD" in_repo=0
    local hosts_file mtime host found line u
    local modal_file mmtime sec act menv k v note
    local -a st mst
    while true; do
      if [[ -e "$dir/.git" ]]; then
        in_repo=1
        break
      fi
      [[ "$dir" == "/" || -z "$dir" ]] && break
      dir="${dir:h}"
    done

    if (( in_repo )); then
      if [[ "$PWD/" == "$HOME/Developer/jihuanshe/"* ]]; then
        export DOTFILES_GH_USER="alex-jhs"
      else
        hosts_file="$HOME/.config/gh/hosts.yml"
        mtime=""
        host="${GH_HOST:-github.com}:"
        if [[ -r "$hosts_file" ]]; then
          st=()
          zstat -A st +mtime -- "$hosts_file" 2>/dev/null && mtime="${st[1]}"
          if [[ -z "$mtime" || "${mtime}:${host}" != "$_dotfiles_gh_hosts_key" ]]; then
            _dotfiles_gh_hosts_key="${mtime}:${host}"
            _dotfiles_gh_default_user=""
            found=0
            line=""
            u=""
            while IFS= read -r line; do
              if [[ "$line" == "$host" || "$line" == "${host}"[[:space:]]* ]]; then
                found=1
              elif [[ "$line" != [[:space:]]* && -n "$line" && "$line" != \#* ]]; then
                found=0
              elif (( found )) && [[ "$line" == [[:space:]]*user:* ]]; then
                u="${line#*user:}"
                u="${u#"${u%%[![:space:]]*}"}"
                u="${u%"${u##*[![:space:]]}"}"
                _dotfiles_gh_default_user="$u"
                break
              fi
            done < "$hosts_file"
          fi
        else
          _dotfiles_gh_hosts_key=""
          _dotfiles_gh_default_user=""
        fi
        if [[ -n "$_dotfiles_gh_default_user" ]]; then
          export DOTFILES_GH_USER="$_dotfiles_gh_default_user"
        else
          unset DOTFILES_GH_USER
        fi
      fi

      modal_file="$HOME/.modal.toml"
      mmtime=""
      if [[ -r "$modal_file" ]]; then
        mst=()
        zstat -A mst +mtime -- "$modal_file" 2>/dev/null && mmtime="${mst[1]}"
        if [[ -z "$mmtime" || "$mmtime" != "$_dotfiles_modal_mtime" ]]; then
          _dotfiles_modal_mtime="$mmtime"
          _dotfiles_modal_cached=""
          line=""
          sec=""
          act=""
          menv=""
          k=""
          v=""
          while IFS= read -r line || [[ -n "$line" ]]; do
            if [[ "$line" == '['*']' ]]; then
              if [[ -n "$sec" && "$act" == true ]]; then
                _dotfiles_modal_cached="${sec}${menv:+ $menv}"
                break
              fi
              sec="${line#\[}"
              sec="${sec%\]}"
              act=""
              menv=""
            elif [[ "$line" == *"="* ]]; then
              k="${line%%=*}"
              k="${k#"${k%%[![:space:]]*}"}"
              k="${k%"${k##*[![:space:]]}"}"
              if [[ "$k" == active ]]; then
                v="${line#*=}"
                v="${v#"${v%%[![:space:]]*}"}"
                v="${v%"${v##*[![:space:]]}"}"
                [[ "$v" == true ]] && act=true
              elif [[ "$k" == environment ]]; then
                v="${line#*=}"
                v="${v#"${v%%[![:space:]]*}"}"
                v="${v%"${v##*[![:space:]]}"}"
                v="${v#\"}"
                v="${v%\"}"
                menv="$v"
              fi
            fi
          done < "$modal_file"
          if [[ -z "$_dotfiles_modal_cached" && -n "$sec" && "$act" == true ]]; then
            _dotfiles_modal_cached="${sec}${menv:+ $menv}"
          fi
        fi
      else
        _dotfiles_modal_mtime=""
        _dotfiles_modal_cached=""
      fi
      if [[ -n "$_dotfiles_modal_cached" ]]; then
        export DOTFILES_MODAL_PROFILE="$_dotfiles_modal_cached"
      else
        unset DOTFILES_MODAL_PROFILE
      fi
    else
      unset DOTFILES_GH_USER DOTFILES_MODAL_PROFILE
    fi

    if [[ -r "$HOME/.sticky_note" ]]; then
      note="$(<"$HOME/.sticky_note")"
      note="${note%$'\n'}"
      if [[ -n "$note" ]]; then
        export DOTFILES_STICKY_NOTE="$note"
      else
        unset DOTFILES_STICKY_NOTE
      fi
    else
      unset DOTFILES_STICKY_NOTE
    fi
  }
  autoload -Uz add-zsh-hook
  add-zsh-hook precmd _dotfiles_refresh_prompt_env
fi

# 👇 zsh options
setopt interactivecomments

# 👇 Editor (resolve via $path without triggering full hash-table rehash)
_dotfiles_find_bin() {
  local dir
  for dir in $path; do
    if [[ -x "$dir/$1" && ! -d "$dir/$1" ]]; then
      REPLY="$dir/$1"
      return 0
    fi
  done
  return 1
}

if [[ "$TERM_PROGRAM" == "vscode" ]] && _dotfiles_find_bin cursor; then
  export EDITOR="$REPLY --wait"
  export VISUAL="$EDITOR"
elif [[ "$TERM_PROGRAM" == "zed" || "$TERM_PROGRAM" == "ghostty" || "$TERM_PROGRAM" == "rex" ]] && _dotfiles_find_bin zed; then
  export EDITOR="$REPLY --wait"
  export VISUAL="$EDITOR"
elif [[ -z ${EDITOR:-} ]]; then
  for _editor in nvim vim vi; do
    if _dotfiles_find_bin "$_editor"; then
      export EDITOR="$REPLY"
      export VISUAL="${VISUAL:-$EDITOR}"
      break
    fi
  done
  unset _editor
fi
unfunction _dotfiles_find_bin
unset REPLY

# Assigning a vi-like EDITOR/VISUAL switches Zsh to viins unless emacs mode is
# re-asserted before plugins and tools bind keys on the main keymap.
bindkey -e

# 👇 Functions
if [[ "$OSTYPE" == darwin* ]]; then
  source "$DOTFILES_ROOT/shell/zsh/macos.zsh"
  source "$DOTFILES_ROOT/shell/zsh/surge.zsh"
fi

# 👇 1Password Environment Loader
_openv_resolve_op_env_bin() {
  local override="${OPENV_OP_ENV_BIN:-}"
  if [[ -n "$override" ]]; then
    if [[ ! -x "$override" ]]; then
      echo "OPENV_OP_ENV_BIN is not executable: $override" >&2
      return 1
    fi
    echo "$override"
    return
  fi

  if command -v op >/dev/null 2>&1; then
    command -v op
    return
  fi

  echo "op CLI not found in PATH" >&2
  return 1
}

openv() {
  local id="${1:-}"
  local op_env_bin output

  if [[ -z "$id" ]]; then
    echo "Usage: openv <1password-environment-id>" >&2
    return 2
  fi

  if ! op_env_bin="$(_openv_resolve_op_env_bin)"; then
    return 1
  fi

  if output="$("$op_env_bin" environment read "$id" 2>&1)"; then
    while IFS= read -r line; do
      [[ -n "$line" ]] && export "$line"
    done <<< "$output"
    return 0
  fi

  echo "$output" >&2
  return 1
}

openv-longbridge() {
  openv qikdfxnulzghidg6iu7jf3sboq
}

# 👇 OrbStack
if [[ -f "$HOME/.orbstack/shell/init.zsh" ]]; then
  source "$HOME/.orbstack/shell/init.zsh"
  # OrbStack appends with scalar PATH/fpath assignments, so reassign the tied
  # unique arrays once to collapse entries inherited from the parent process.
  path=("${path[@]}")
  fpath=("${fpath[@]}")
fi

# 👇 zoxide
if command -v zoxide >/dev/null 2>&1 && [[ -f "$GENERATED_FUNCTIONS_DIR/_zoxide.zsh" ]]; then
  source "$GENERATED_FUNCTIONS_DIR/_zoxide.zsh"
fi

# 👇 tv
if command -v tv >/dev/null 2>&1 && [[ -f "$GENERATED_FUNCTIONS_DIR/_tv.zsh" ]]; then
  source "$GENERATED_FUNCTIONS_DIR/_tv.zsh"
fi

# 👇 fzf
if command -v fd >/dev/null 2>&1; then
  export FZF_DEFAULT_COMMAND="fd"
else
  unset FZF_DEFAULT_COMMAND
fi

export FZF_DEFAULT_OPTS=" \
--multi \
--style minimal \
--bind 'ctrl-y:accept' \
--color=base16,fg:-1,bg:-1,fg+:-1,bg+:0,selected-bg:8 \
--color=hl:1,hl+:1,header:1,info:5,prompt:5,spinner:5,pointer:5,marker:4"

# 👇 Interactive ZLE plugins (loaded on first zle-line-init so non-TTY `zsh -i -c`
# skips them and interactive terminals paint the first prompt immediately)
if [[ -o zle && -t 0 && -t 1 ]]; then
  autoload -Uz add-zle-hook-widget
  _dotfiles_load_zle_plugins() {
    add-zle-hook-widget -d zle-line-init _dotfiles_load_zle_plugins
    unfunction _dotfiles_load_zle_plugins
    (( $+functions[_dotfiles_init_compinit] )) && _dotfiles_init_compinit
    local plugins_dir="$DOTFILES_ROOT/generated/plugins"
    if [[ -f "$plugins_dir/fzf-tab/fzf-tab.plugin.zsh" ]]; then
      source "$plugins_dir/fzf-tab/fzf-tab.plugin.zsh"
    fi
    if [[ -f "$plugins_dir/zsh-autosuggestions/zsh-autosuggestions.zsh" ]]; then
      source "$plugins_dir/zsh-autosuggestions/zsh-autosuggestions.zsh"
    fi
    if [[ -f "$plugins_dir/fast-syntax-highlighting/fast-syntax-highlighting.plugin.zsh" ]]; then
      typeset -gx FAST_WORK_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/fsh"
      [[ -d "$FAST_WORK_DIR" ]] || mkdir -p "$FAST_WORK_DIR"
      source "$plugins_dir/fast-syntax-highlighting/fast-syntax-highlighting.plugin.zsh"
    fi
    (( $+functions[_zsh_autosuggest_start] )) && _zsh_autosuggest_start
    if (( $+functions[_dotfiles_atuin_prepare_search_index] )); then
      _dotfiles_atuin_prepare_search_index
      unfunction _dotfiles_atuin_prepare_search_index
    fi
  }
  add-zle-hook-widget zle-line-init _dotfiles_load_zle_plugins
fi

# 👇 try-rs
if command -v try-rs >/dev/null 2>&1 && [[ -f "$GENERATED_FUNCTIONS_DIR/_try-rs.zsh" ]]; then
  source "$GENERATED_FUNCTIONS_DIR/_try-rs.zsh"
fi

# 👇 atuin
if command -v atuin >/dev/null 2>&1 && [[ -f "$GENERATED_FUNCTIONS_DIR/_atuin.zsh" ]]; then
  if [[ -z ${ATUIN_SESSION:-} || ${ATUIN_SHLVL:-} != "$SHLVL" ]]; then
    () {
      # Read bytes, not characters, so each one maps to two hex digits.
      setopt local_options no_multibyte
      local random_bytes random_hex byte
      zmodload zsh/datetime zsh/system 2>/dev/null || return 0
      sysread -s 10 random_bytes </dev/urandom 2>/dev/null || return 0
      (( ${#random_bytes} == 10 )) || return 0
      for byte in "${(@s::)random_bytes}"; do
        random_hex+=${(L)${(l:2::0:)$(( [##16] #byte ))}}
      done
      [[ ${#random_hex} == 20 && $random_hex != *[^0-9a-f]* ]] || return 0
      # UUIDv7 uses 48 bits of Unix milliseconds, followed by random bits
      # with the version and variant set. Atuin reads the session timestamp.
      local -i unix_ms=$(( EPOCHREALTIME * 1000 ))
      printf -v ATUIN_SESSION '%012x7%s%x%s' "$unix_ms" "$random_hex[1,3]" \
        "$(( (16#${random_hex[4]} & 3) | 8 ))" "$random_hex[5,19]"
      export ATUIN_SESSION ATUIN_SHLVL="$SHLVL"
    }
  fi
  source "$GENERATED_FUNCTIONS_DIR/_atuin.zsh"
fi

unset GENERATED_FUNCTIONS_DIR
