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
      . "$_dotfiles_functions_dir/_starship.bash" || eval "$(starship init bash)"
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
