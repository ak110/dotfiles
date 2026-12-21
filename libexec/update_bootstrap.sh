#!/usr/bin/env bash
# 管理Python自身を起動する前に、ランタイムの更新を試みる。
set -euo pipefail
uv_path=$1
root=${BASH_SOURCE[0]%/*}
# shellcheck source=libexec/uv_output.sh
# shellcheck disable=SC1091 # 検査は各ファイルを個別の入力として起動する。
source "$root/uv_output.sh"
export UPDATE_DOTFILES_BOOTSTRAP_FAILURES=''
# bashだけでは孫まで安全に回収できないため、coreutilsの`timeout --kill-after`を前提にし、無ければ上限なしで更新を始めない。  pyfltr: allow-comment
if ! command -v timeout >/dev/null; then
    printf '%s\n' 'timeoutが見つからないため更新を開始できません。coreutilsを導入して再実行してください。' >&2
    exit 127
fi
# 外側は端末の前景でCtrl+Cと期限を内側へ渡す。内側のtimeoutは段専用の
# プロセス群を作り、応答しない子には10秒後にKILLを送る。
# waitを担当する段が子孫を止めて戻るまで、呼出し元は終了しない。
bootstrap_interrupted=0
trap 'bootstrap_interrupted=1' INT
timed_stage() {
    local name=$1 limit=$2
    shift 2
    local wait_hint=''
    case "$name" in 管理Pythonの更新 | 管理Pythonの導入) wait_hint='uvキャッシュの整理中は待つ場合があります。' ;; esac
    printf '%s: %sCtrl+Cで中断できます。\n' "$name" "$wait_hint" >&2
    local code=0
    ((bootstrap_interrupted == 0)) || return 130
    stage_command() {
        if [[ "$name" == '管理Pythonの検索' ]]; then
            # stdoutはpython_pathの値として呼出し元へ返す。
            timeout --foreground "$limit" bash "$root/update_stage.sh" "$@" >&3
        else
            timeout --foreground "$limit" bash "$root/update_stage.sh" "$@"
        fi
    }
    stage_attempt() {
        if [[ "$name" != 'uvの自己更新' ]]; then
            capture_uv_command stage_command "$@"
            return
        fi
        # shellcheck disable=SC2034 # capture_uv_commandが呼出し側の値を読む。
        local match_text='but the standalone installer was used to install uv to' matched=0
        local deadline=$((SECONDS + limit)) status=0
        capture_uv_command stage_command "$@" || status=$?
        ((status != 130)) || return 130
        ((status != 0)) || return 0
        ((status != 124)) || return 124
        ((matched)) || return 1
        # uvと修復installerで元の段の時間上限を共有する。
        limit=$((deadline - SECONDS))
        ((limit > 0)) || return 124
        capture_uv_command printf '%s\n' 'uvの導入先の記録を現在の実体へそろえるため、公式installerで再導入する。'
        capture_uv_command stage_command bash "$root/update_uv.sh" "$uv_path"
    }
    if [[ "${uv_defer_summary:-0}" == 1 ]]; then
        uv_saved=$(with_uv_output "$name" stage_attempt "$@") || code=$?
    else
        with_uv_output "$name" stage_attempt "$@" 3>&1 || code=$?
    fi
    ((bootstrap_interrupted == 0)) || return 130
    return "$code"
}
report_deferred_bootstrap() {
    local entry name
    while IFS= read -r entry; do
        if [[ "$entry" == *$'\t''saved' ]]; then
            name=${entry%%: *}
            printf '%s (詳細: %s)\n' "${entry%$'\t'saved}" "${XDG_STATE_HOME:-$HOME/.local/state}/agent-toolkit/uv-$name-failed.log" >&2
        fi
    done <<<"$UPDATE_DOTFILES_BOOTSTRAP_FAILURES"
}
bootstrap_abort() {
    report_deferred_bootstrap
    exit "$1"
}
run_stage() {
    local name=$1 classification=$2 limit=$3
    shift 3
    local code=0 uv_saved=''
    local uv_defer_summary=0
    if [[ "$classification" == continue && "$name" != "uvの自己更新" ]]; then uv_defer_summary=1; fi
    timed_stage "$name" "$limit" "$@" || code=$?
    ((code != 130)) || bootstrap_abort 130
    if ((code != 0)); then
        UPDATE_DOTFILES_BOOTSTRAP_FAILURES+="$name: exit=$code"
        if [[ "$uv_saved" == saved ]]; then UPDATE_DOTFILES_BOOTSTRAP_FAILURES+=$'\t''saved'; fi
        UPDATE_DOTFILES_BOOTSTRAP_FAILURES+=$'\n'
        if [[ "$name" == 'uvの自己更新' ]]; then
            printf '%s\n' 'uvの自己更新に失敗しました。既存のuvでdotfiles更新を実行し、次回のupdate-dotfiles起動時に自己更新を再試行します。対応不要（dotfilesの更新処理は継続しました）。' >&2
        else
            printf '%s\n' "$name に失敗しました（exit=$code）。導入済みのツールで更新を続け、次回起動時に再試行します。" >&2
        fi
        [[ "$classification" != abort ]] || return "$code"
    fi
}
if [[ ! -x "$uv_path" ]]; then
    # インストーラーの取得・実行は既存のupdate_uv.shと同じ公式経路を使う。
    install_uv() {
        set -o pipefail
        export UV_INSTALL_DIR="${uv_path%/*}" UV_NO_MODIFY_PATH=1
        unset UV_UNMANAGED_INSTALL
        curl --fail --silent --show-error --location --max-time 120 https://astral.sh/uv/install.sh | sh
    }
    export -f install_uv
    export uv_path
    if ! run_stage 'uvの導入' abort 300 bash -c install_uv; then
        run_stage 'uvの導入' abort 300 bash -c install_uv || true
    fi
    if [[ ! -x "$uv_path" ]]; then
        printf '%s\n' 'uvを導入できません。https://docs.astral.sh/uv/getting-started/installation/ の公式手順で導入しupdate-dotfilesを再実行してください。' >&2
        exit 127
    fi
fi
update_managed_python() {
    local uv=$1 candidate installed key patch
    local -a list=(python list cpython-3.15 --managed-python --no-cache --color never)
    candidate=$("$uv" "${list[@]}" --only-downloads) || return "$?"
    if [[ "$candidate" == *$'\n'* || ! "$candidate" =~ ^cpython-3\.15\.([0-9]+)-[^[:space:]]+ ]]; then
        printf '%s\n' '管理Python 3.15の更新候補を特定できません。' >&2
        return 1
    fi
    patch=${BASH_REMATCH[1]}
    installed=$("$uv" "${list[@]}" --only-installed) || return "$?"
    while read -r key _; do
        if [[ "$key" =~ ^cpython-3\.15\.([0-9]+)- ]] && ((10#${BASH_REMATCH[1]} >= 10#$patch)); then
            return 0
        fi
    done <<<"$installed"
    "$uv" python install "cpython-3.15.$patch"
}
if [[ "${AGENT_TOOLKIT_PROCESS_LOOP_SESSION:-}" != 1 ]]; then
    run_stage 'uvの自己更新' continue 300 "$uv_path" self update
    export -f update_managed_python
    run_stage '管理Pythonの更新' continue 900 update_managed_python "$uv_path"
    export -n -f update_managed_python
fi
# 前回の更新が始めたuvの整理がキャッシュを排他している間も待たないよう、キャッシュを使わずに解決する。
find_python() {
    timed_stage '管理Pythonの検索' 60 "$uv_path" python find --no-cache 3.15
}
python_path="$(find_python)" || {
    [[ $? != 130 ]] || bootstrap_abort 130
    run_stage '管理Pythonの導入' abort 900 "$uv_path" python install 3.15 ||
        run_stage '管理Pythonの導入' abort 900 "$uv_path" python install 3.15 || bootstrap_abort "$?"
    python_path="$(find_python)" || bootstrap_abort "$?"
}
if [[ "$UPDATE_DOTFILES_BOOTSTRAP_FAILURES" == *'管理Pythonの更新'* && "$python_path" =~ 3\.15\.[0-9]+(a|b|rc)[0-9]+ ]]; then
    printf '%s\n' "残った管理Pythonはpre-releaseです: $python_path。次回起動時に更新を再試行します。" >&2
fi
trap - INT
((bootstrap_interrupted == 0)) || bootstrap_abort 130
