# shellcheck shell=bash
unset BASH_ENV
if [[ -n ${BASH_EXECUTION_STRING+set} ]] && setpriv --pdeathsig clear true 2>/dev/null; then
    # SHELLOPTSには無効にした設定とshoptの指定が入らないため、起動時の引数を使う。 pyfltr: allow-comment(判断の理由)
    if mapfile -d '' -t args < /proc/self/cmdline && (( ${#args[@]} > 1 )); then
        if [[ $# == 0 && $0 == "${args[0]}" && ${args[-1]} == "$BASH_EXECUTION_STRING" ]]; then
            args+=("$0")
        fi
        if [[ ${args[0]} == -* ]]; then
            exec setpriv --pdeathsig clear "$BASH" --login "${args[@]:1}"
        fi
        exec setpriv --pdeathsig clear "$BASH" "${args[@]:1}"
    fi
    if shopt -q login_shell; then
        exec setpriv --pdeathsig clear "$BASH" -lc "$BASH_EXECUTION_STRING" "$0" "$@"
    fi
    exec setpriv --pdeathsig clear "$BASH" -c "$BASH_EXECUTION_STRING" "$0" "$@"
fi
