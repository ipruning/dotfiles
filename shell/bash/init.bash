# Minimal Bash integration for Linux hosts.

_dotfiles_init_source=${BASH_SOURCE[0]}
case "$_dotfiles_init_source" in
  */*) _dotfiles_init_dir=${_dotfiles_init_source%/*} ;;
  *) _dotfiles_init_dir=. ;;
esac
_dotfiles_repo_root=$(cd "$_dotfiles_init_dir/../.." && pwd -P)
_dotfiles_functions_dir="$_dotfiles_repo_root/generated/functions"

_dotfiles_prepend_path() {
  _dotfiles_candidate="$1"
  if [ -d "$_dotfiles_candidate" ]; then
    case ":$PATH:" in
      *":$_dotfiles_candidate:"*) ;;
      *) PATH="$_dotfiles_candidate:$PATH" ;;
    esac
  fi
}

_dotfiles_prepend_path "$HOME/.bun/bin"
_dotfiles_prepend_path "$HOME/.local/bin"
export PATH

case $- in
  *i*)
    if command -v starship >/dev/null 2>&1 && [ -f "$_dotfiles_functions_dir/_starship.bash" ]; then
      # shellcheck source=/dev/null
      . "$_dotfiles_functions_dir/_starship.bash" || eval "$(starship init bash)"
      _dotfiles_refresh_prompt_env() {
        local dir="$PWD" in_repo=0
        local hosts_file host found line u modal_file sec act menv k v note
        while true; do
          if [ -e "$dir/.git" ]; then
            in_repo=1
            break
          fi
          case "$dir" in
            ""|/) break ;;
          esac
          dir="${dir%/*}"
          [ -z "$dir" ] && dir="/"
        done

        if [ "$in_repo" -eq 1 ]; then
          case "$PWD/" in
            "$HOME/Developer/jihuanshe/"*)
              export DOTFILES_GH_USER="alex-jhs"
              ;;
            *)
              hosts_file="$HOME/.config/gh/hosts.yml"
              host="${GH_HOST:-github.com}:"
              u=""
              if [ -r "$hosts_file" ]; then
                found=0
                while IFS= read -r line; do
                  case "$line" in
                    "$host"|"$host"[[:space:]]*) found=1 ;;
                    ""|\#*) ;;
                    [[:space:]]*user:*)
                      if [ "$found" -eq 1 ]; then
                        u="${line#*user:}"
                        u="${u#"${u%%[![:space:]]*}"}"
                        u="${u%"${u##*[![:space:]]}"}"
                        break
                      fi
                      ;;
                    [[:space:]]*) ;;
                    *) found=0 ;;
                  esac
                done < "$hosts_file"
              fi
              if [ -n "$u" ]; then
                export DOTFILES_GH_USER="$u"
              else
                unset DOTFILES_GH_USER
              fi
              ;;
          esac

          modal_file="$HOME/.modal.toml"
          sec=""
          act=""
          menv=""
          u=""
          if [ -r "$modal_file" ]; then
            while IFS= read -r line || [ -n "$line" ]; do
              case "$line" in
                "["*"]")
                  if [ -n "$sec" ] && [ "$act" = "true" ]; then
                    u="${sec}${menv:+ $menv}"
                    break
                  fi
                  sec="${line#\[}"
                  sec="${sec%\]}"
                  act=""
                  menv=""
                  ;;
                *"="*)
                  k="${line%%=*}"
                  k="${k#"${k%%[![:space:]]*}"}"
                  k="${k%"${k##*[![:space:]]}"}"
                  if [ "$k" = "active" ]; then
                    v="${line#*=}"
                    v="${v#"${v%%[![:space:]]*}"}"
                    v="${v%"${v##*[![:space:]]}"}"
                    [ "$v" = "true" ] && act="true"
                  elif [ "$k" = "environment" ]; then
                    v="${line#*=}"
                    v="${v#"${v%%[![:space:]]*}"}"
                    v="${v%"${v##*[![:space:]]}"}"
                    v="${v#\"}"
                    v="${v%\"}"
                    menv="$v"
                  fi
                  ;;
              esac
            done < "$modal_file"
            if [ -z "$u" ] && [ -n "$sec" ] && [ "$act" = "true" ]; then
              u="${sec}${menv:+ $menv}"
            fi
          fi
          if [ -n "$u" ]; then
            export DOTFILES_MODAL_PROFILE="$u"
          else
            unset DOTFILES_MODAL_PROFILE
          fi
        else
          unset DOTFILES_GH_USER DOTFILES_MODAL_PROFILE
        fi

        if [ -r "$HOME/.sticky_note" ]; then
          IFS= read -r note < "$HOME/.sticky_note" || true
          if [ -n "$note" ]; then
            export DOTFILES_STICKY_NOTE="$note"
          else
            unset DOTFILES_STICKY_NOTE
          fi
        else
          unset DOTFILES_STICKY_NOTE
        fi
      }
      # shellcheck disable=SC2034
      starship_precmd_user_func="_dotfiles_refresh_prompt_env"
    fi
    alias ..='cd ..'
    alias ...='cd ../..'
    alias rxs='/usr/bin/python3 "${XDG_CONFIG_HOME:-$HOME/.config}/rex/osc7501-wrap.py"'
    if command -v atuin >/dev/null 2>&1 && [ -f "$_dotfiles_functions_dir/_atuin.bash" ]; then
      . "$_dotfiles_functions_dir/_atuin.bash"
      # Later startup files such as Omarchy may initialize FZF. Its empty
      # history command keeps Ctrl-R with Atuin while retaining other bindings.
      export FZF_CTRL_R_COMMAND=
    fi
    if command -v zoxide >/dev/null 2>&1 && [ -f "$_dotfiles_functions_dir/_zoxide.bash" ]; then
      . "$_dotfiles_functions_dir/_zoxide.bash"
    fi
    # Activate mise after integrations that rewrite PROMPT_COMMAND so its
    # dynamic environment hook remains installed.
    if [ -r "$_dotfiles_functions_dir/_mise.bash" ] && \
      . "$_dotfiles_functions_dir/_mise.bash"; then
      :
    else
      # Keep mise shims available when activation is unavailable or fails.
      _dotfiles_prepend_path "$HOME/.local/share/mise/shims"
    fi
    bind '"\C-w": "\e\C-?"'
    ;;
  *)
    # Interactive Bash uses mise activation; non-interactive Bash keeps the
    # shim path for commands launched without a shell hook.
    _dotfiles_prepend_path "$HOME/.local/share/mise/shims"
    export PATH
    ;;
esac

unset _dotfiles_candidate
unset _dotfiles_functions_dir _dotfiles_repo_root _dotfiles_init_source _dotfiles_init_dir
unset -f _dotfiles_prepend_path
