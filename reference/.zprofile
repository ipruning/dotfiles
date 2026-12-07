# .zprofile is login-shell only. Do not duplicate the PATH list here: `.zshenv`
# owns it so non-login shells used by agents and scripts get the same baseline.
# macOS may run /etc/zprofile/path_helper after `.zshenv`, so re-assert the
# shared ordering for login shells if the helper function is available.
(( $+functions[_dotfiles_core_path] )) && _dotfiles_core_path

# SSH logins do not unlock the login keychain, so gh cannot read its tokens.
# Prompt for the password once when the keychain is still locked.
if [[ -n $SSH_CONNECTION && -t 0 ]] && ! security show-keychain-info ~/Library/Keychains/login.keychain-db 2>/dev/null; then
    security unlock-keychain ~/Library/Keychains/login.keychain-db
fi

# Skip macOS `/etc/zshrc` now that `/etc/zprofile` has run; `.zshrc` mirrors
# its defaults in pure Zsh and restores `global_rcs` before `/etc/zlogin`.
if [[ ${OSTYPE:-} == darwin* && -o interactive && -o global_rcs && -r ${ZDOTDIR:-$HOME}/.zshrc ]]; then
    _dotfiles_skipped_global_zshrc=1
    setopt no_global_rcs
fi
