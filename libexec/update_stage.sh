#!/usr/bin/env bash
set -mu
stopping=''
stop_stage() {
    stopping=$1
    kill -s "$stopping" %+ 2>/dev/null || :
}
trap 'stop_stage INT' INT
trap 'stop_stage TERM' TERM

# shellcheck disable=SC2016 # 引数は段の群に入ってから展開する。
timeout --kill-after=10 0 bash -c '
    trap "kill -KILL 0" INT TERM
    "$@"; exit $?
' bash "$@" <&0 &
stage=$!
[[ -z "$stopping" ]] || stop_stage "$stopping"
code=0
wait "$stage" || code=$?
if [[ -n "$stopping" ]]; then
    trap '' INT TERM
    wait "$stage" 2>/dev/null || :
    [[ "$stopping" != INT ]] || exit 130
    exit 124
fi
exit "$code"
