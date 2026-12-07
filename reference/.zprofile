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

# Skip macOS `/etc/zshrc` now that `/etc/zprofile` has run when `.zshrc` and
# the verified `/etc/zshrc` stamp match; `.zshrc` restores `global_rcs`.
if (( $+functions[_dotfiles_should_skip_global_zshrc] )); then
    if _dotfiles_should_skip_global_zshrc; then
        _dotfiles_skipped_global_zshrc=1
        setopt no_global_rcs
    fi
    unfunction _dotfiles_should_skip_global_zshrc
    unset _dotfiles_zshenv_src _dotfiles_zshenv_dir
fi
