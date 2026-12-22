# shellcheck shell=bash
unset BASH_ENV
if [[ -n ${BASH_EXECUTION_STRING+set} ]] && setpriv --pdeathsig clear true 2>/dev/null; then
    if shopt -q login_shell; then
        exec setpriv --pdeathsig clear "$BASH" -lc "$BASH_EXECUTION_STRING" "$0" "$@"
    fi
    exec setpriv --pdeathsig clear "$BASH" -c "$BASH_EXECUTION_STRING" "$0" "$@"
fi
