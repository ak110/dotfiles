#!/usr/bin/env bash
# 引数: 制限時間の秒数（0は制限なし）、実行するコマンド。
# `timeout`に割り込みを送った後の動きはGNUとuutils（Ubuntu 26.04の標準）で違い、終わらないことがあるため使わない。
# pyfltr: allow-comment(外部制約)
set -mu
limit=$1
shift
stopping=''
stage=''
stop_stage() {
    stopping=$1
    [[ -z "$stage" ]] || kill -s "$stopping" -- "-$stage" 2>/dev/null || :
}
trap 'stop_stage INT' INT
trap 'stop_stage TERM' TERM

# shellcheck disable=SC2016 # 引数は段の群に入ってから展開する。
bash -c '
    trap "kill -KILL 0" INT TERM
    "$@"; exit $?
' bash "$@" <&0 &
stage=$!
[[ -z "$stopping" ]] || stop_stage "$stopping"
watch=''
# 止めた監視と回収の通知が、コマンドの出力へ混ざらないよう`disown`する。 pyfltr: allow-comment(外部制約)
if ((limit > 0)); then
    (
        trap - INT TERM
        sleep "$limit"
        kill -s TERM "$$"
    ) >/dev/null 2>&1 3>&- &
    watch=$!
    disown "$watch"
fi
code=0
wait "$stage" || code=$?
if [[ -n "$stopping" ]]; then
    trap '' INT TERM
    (
        sleep 10
        kill -s KILL -- "-$stage"
    ) >/dev/null 2>&1 3>&- &
    reaper=$!
    disown "$reaper"
    wait "$stage" 2>/dev/null || :
    kill -s KILL -- "-$reaper" 2>/dev/null || :
fi
[[ -z "$watch" ]] || kill -s KILL -- "-$watch" 2>/dev/null || :
[[ "$stopping" != INT ]] || exit 130
[[ "$stopping" != TERM ]] || exit 124
exit "$code"
