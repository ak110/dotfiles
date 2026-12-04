#!/bin/bash
# install-claude.sh - dotfiles 全体を導入できない環境へ agent-basics を導入・更新する。
#
# 会社マシンなど dotfiles 全体を導入できない環境向け。Claude Code と Codex へ agent-basics プラグインを導入・更新する。
# agent-toolkit はローカルでは dotfiles と一緒に使う前提のため、このスクリプトでは導入しない。
# そのため `--basics-only` が必須であり、無しで呼ぶと何も変更せず終了コード2で終わる。
# 黙って agent-basics だけを入れると、agent-toolkit も更新されたと誤解するためである。
# Claude Code クラウドは install-claude-cloud.sh、claude.ai・Cowork は公開 marketplace を使う。
#
# 使い方: Claude Code、Codex、python3 をインストールしたあとで以下を実行する。
#   curl -fsSL https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude.sh | bash -s -- --basics-only
#
# テスト時は DOTFILES_RAW_BASE_URL 環境変数でリポジトリのファイルの取得元を差し替え可能。

set -euo pipefail

RAW_BASE_URL="${DOTFILES_RAW_BASE_URL:-https://raw.githubusercontent.com/ak110/dotfiles/master}"
BASICS_PLUGIN_ID="agent-basics@ak110-dotfiles"
CODEX_JSON_PYTHON=(python3)
CODEX_HOME_DIR="${CODEX_HOME:-$HOME/.codex}"
CODEX_PLUGIN_CACHE_ROOT="$CODEX_HOME_DIR/plugins/cache/ak110-dotfiles/agent-basics"
CODEX_SAVED_ROOT="$CODEX_HOME_DIR/.dotfiles-plugin-cache-saved/ak110-dotfiles/agent-basics"

CODEX_MARKETPLACE_READY=0
CODEX_SAVED_CACHE_RETRY="次回の実行が退避先から戻します。解消しない場合は退避先を変更せず、表示された内容とパスをdotfilesの作者へ報告してください。"

_require_command() {
    local command_name="$1"
    local product_name="$2"
    local install_url="$3"
    if ! command -v "$command_name" >/dev/null 2>&1; then
        echo "$product_name ($command_name CLI) が見つかりません。" >&2
        echo "$install_url を参照して先にインストールしてください。" >&2
        return 1
    fi
}

# 失敗すると導入を続けられない Claude CLI の更新を実行する。
# 成功時は標準出力を抑える。CLI が失敗診断を標準出力へ書く場合があるため、失敗時は捕捉した標準出力も表示する。
# 標準エラーは捕捉せずそのまま出力し、成功時の警告表示を従来どおり保つ。
_run_required_claude() {
    local output=""
    local status=0
    output=$(claude "$@") || status=$?
    if [ "$status" -eq 0 ]; then
        return 0
    fi
    if [ -n "$output" ]; then
        printf '%s\n' "$output" >&2
    fi
    echo "失敗したコマンド: claude $*（終了コード: $status）" >&2
    echo "次の操作: 上の診断から原因を解消し、失敗したコマンドを再実行して成功を確認してから、install-claude.shを再実行してください。解消できない場合は、表示された診断と失敗したコマンドをdotfilesの作者へ報告してください。" >&2
    return "$status"
}

_install_agent_basics() {
    echo "agent-basics プラグインを user scope にインストール・更新します..."
    claude plugin marketplace add ak110/dotfiles --scope=user >/dev/null 2>&1 || true
    _run_required_claude plugin marketplace update ak110-dotfiles
    claude plugin install "$BASICS_PLUGIN_ID" --scope=user >/dev/null 2>&1 || true
    _run_required_claude plugin update "$BASICS_PLUGIN_ID" --scope=user
}

_codex_plugin_state() {
    local plugin_json
    if ! plugin_json=$(codex plugin list --json --marketplace ak110-dotfiles); then
        return 1
    fi
    "${CODEX_JSON_PYTHON[@]}" - "$BASICS_PLUGIN_ID" "$plugin_json" <<'PY'
import json
import sys

plugin_id = sys.argv[1]
try:
    data = json.loads(sys.argv[2])
    installed = data["installed"]
except (json.JSONDecodeError, KeyError, TypeError):
    raise SystemExit(1)
if not isinstance(installed, list):
    raise SystemExit(1)
plugin = None
for item in installed:
    if not isinstance(item, dict) or not isinstance(item.get("pluginId"), str):
        raise SystemExit(1)
    if item["pluginId"] != plugin_id:
        continue
    version = item.get("version")
    enabled = item.get("enabled")
    if not isinstance(version, str) or not isinstance(enabled, bool):
        raise SystemExit(1)
    if plugin is None:
        plugin = {"enabled": enabled, "present": True, "version": version}
if plugin is None:
    print('{"present": false}')
else:
    print(json.dumps(plugin, sort_keys=True))
PY
}

_codex_state_value() {
    local state="$1"
    local key="$2"
    "${CODEX_JSON_PYTHON[@]}" - "$key" "$state" <<'PY'
import json
import sys

value = json.loads(sys.argv[2]).get(sys.argv[1])
if isinstance(value, bool):
    print(str(value).lower())
elif value is not None:
    print(value)
PY
}

_codex_expected_plugin_version() {
    local marketplace_json
    if ! marketplace_json=$(codex plugin marketplace list --json); then
        return 1
    fi
    "${CODEX_JSON_PYTHON[@]}" - "$marketplace_json" agent-basics <<'PY'
import json
import pathlib
import sys

try:
    data = json.loads(sys.argv[1])
    marketplaces = data["marketplaces"]
except (json.JSONDecodeError, KeyError, TypeError):
    raise SystemExit(1)
for item in marketplaces:
    if isinstance(item, dict) and item.get("name") == "ak110-dotfiles" and isinstance(item.get("root"), str):
        try:
            root = pathlib.Path(item["root"]).resolve()
            marketplace = json.loads((root / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
            entry = next(plugin for plugin in marketplace["plugins"] if plugin.get("name") == sys.argv[2])
            source = entry["source"]
            if not isinstance(source, str):
                raise ValueError
            plugin_root = (root / source).resolve()
            plugin_root.relative_to(root)
            manifest = plugin_root / ".codex-plugin/plugin.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if data["name"] != sys.argv[2]:
                raise ValueError
            version = data["version"]
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, StopIteration, TypeError, ValueError):
            raise SystemExit(1)
        if not isinstance(version, str):
            raise SystemExit(1)
        print(version)
        raise SystemExit(0)
raise SystemExit(1)
PY
}

_prepare_codex_marketplace() {
    local migration status
    [ "$CODEX_MARKETPLACE_READY" -eq 0 ] || return 0
    if ! codex plugin marketplace add ak110/dotfiles --sparse .claude-plugin --sparse agent-toolkit --sparse agent-basics --json >/dev/null; then
        migration=$(mktemp) || return 1
        status=0
        curl -fsSL "$RAW_BASE_URL/libexec/install_codex_marketplace.py" -o "$migration" &&
            "${CODEX_JSON_PYTHON[@]}" "$migration" || status=$?
        rm -f -- "$migration"
        [ "$status" -eq 0 ] || return "$status"
    fi
    _upgrade_codex_marketplace || return $?
    CODEX_MARKETPLACE_READY=1
}

# marketplace upgrade は同じmarketplaceの全プラグインのcacheを入れ替える。
# agent-toolkitを導入済みの端末（dotfiles全体を入れた端末）では、起動中のセッションが旧versionのパスを参照し続けるため、
# このインストーラーが更新しないagent-toolkitのcacheも更新前後で退避・復元する。
# _restore_codex_plugin_caches・_snapshot_codex_plugin_cachesは大域変数を読むため、関数内のlocalで対象を切り替える。
_with_codex_marketplace_plugin() {
    local plugin="$1"
    local CODEX_PLUGIN_CACHE_ROOT="${CODEX_PLUGIN_CACHE_ROOT%/*}/$plugin"
    local CODEX_SAVED_ROOT="${CODEX_SAVED_ROOT%/*}/$plugin"
    shift
    "$@"
}

_with_each_codex_marketplace_plugin() {
    local plugin status=0
    for plugin in agent-basics agent-toolkit; do
        _with_codex_marketplace_plugin "$plugin" "$@" || status=1
    done
    return "$status"
}

_restore_marketplace_plugin_cache() {
    if ! _restore_codex_plugin_caches "$CODEX_SAVED_ROOT" "" 0; then
        echo "$CODEX_SAVED_CACHE_RETRY 退避先: $CODEX_SAVED_ROOT" >&2
        return 1
    fi
}

_snapshot_marketplace_plugin_cache() {
    if ! _snapshot_codex_plugin_caches "$CODEX_SAVED_ROOT" "" 1; then
        echo "マーケットプレイス更新前の旧cacheを退避できませんでした: $CODEX_SAVED_ROOT" >&2
        return 1
    fi
}

_upgrade_codex_marketplace() {
    local status=0
    _with_each_codex_marketplace_plugin _restore_marketplace_plugin_cache || return 1
    _with_each_codex_marketplace_plugin _snapshot_marketplace_plugin_cache || status=1
    if [ "$status" -eq 0 ]; then
        codex plugin marketplace upgrade ak110-dotfiles --json >/dev/null || status=$?
    fi
    _with_each_codex_marketplace_plugin _restore_marketplace_plugin_cache || status=1
    return "$status"
}

# 旧versionはCODEX_HOME直下の固定の退避先へ移動する。別ボリュームではmvが複製する。
# 中断した実行が残した退避は、次回の実行が_restore_codex_plugin_cachesで戻す。
# 目標versionはCLIが置き換えるため元の場所に残して複製し、plugin addの失敗時に戻せるようにする。
# 移動できない旧versionも元の場所に残して複製し、CLIが途中まで消した場合に復元で補えるよう~copiedの印を付ける。
_snapshot_codex_plugin_caches() {
    local destination="$1"
    local target_version="$2"
    local copy_only="${3:-0}"
    local cache=""
    [ -d "$CODEX_PLUGIN_CACHE_ROOT" ] || return 0
    mkdir -p "$destination" || return 1
    for cache in "$CODEX_PLUGIN_CACHE_ROOT"/*; do
        [ -d "$cache" ] && [ ! -L "$cache" ] || continue
        # 復元途中の複製（~restoring）など、バージョン番号でない名前は退避しない。
        case "${cache##*/}" in *'~'*) continue ;; esac
        if [ "${cache##*/}" != "$target_version" ]; then
            if [ "$copy_only" -eq 0 ]; then mv "$cache" "$destination/" 2>/dev/null || true; fi
            if [ -e "$cache" ]; then
                : >"$destination/${cache##*/}~copied" || return 1
            fi
        fi
        if [ -e "$cache" ]; then
            cp -a "$cache" "$destination/" || return 1
        fi
    done
}

# 退避したキャッシュにあって元のパスに無いファイルとディレクトリを補う。
# 元のパスに残るファイルはCLIが消せなかった使用中のファイルであり、置き換えずに残す。
# 各ファイルは隣で複製を仕上げてから名前の変更で置き、途中で止まっても欠けたファイルを元の名前で残さない。
_complete_codex_plugin_cache() {
    local saved="$1"
    local destination="$2"
    (cd "$saved" && find . -mindepth 1 -type d) | while IFS= read -r item; do
        mkdir -p "$destination/$item" || exit 1
    done || return 1
    (cd "$saved" && find . ! -type d) | while IFS= read -r item; do
        if [ -e "$destination/$item" ] || [ -L "$destination/$item" ]; then
            continue
        fi
        rm -f "$destination/$item~restoring" || exit 1
        cp -a "$saved/$item" "$destination/$item~restoring" || exit 1
        mv "$destination/$item~restoring" "$destination/$item" || exit 1
    done
}

_path_device() {
    stat -L -c %d -- "$1" 2>/dev/null || stat -L -f %d -- "$1"
}

_restore_codex_plugin_caches() {
    local saved_root="$1"
    local installed_version="$2"
    local replace_existing="$3"
    local saved=""
    local version=""
    local destination=""
    local replace_marker=""
    local copied_marker=""
    local staging=""
    local same_volume=0
    [ -d "$saved_root" ] || return 0
    mkdir -p "$CODEX_PLUGIN_CACHE_ROOT" || return 1
    if [ "$(_path_device "$saved_root")" = "$(_path_device "$CODEX_PLUGIN_CACHE_ROOT")" ]; then
        same_volume=1
    fi
    for saved in "$saved_root"/*; do
        [ -d "$saved" ] || continue
        version=${saved##*/}
        destination="$CODEX_PLUGIN_CACHE_ROOT/$version"
        # キャッシュの置き換えに失敗した場合は印を残し、次回の実行も途中まで消えた元のパスより退避した内容を優先する。
        replace_marker="$saved_root/$version~replace"
        # 複製で退避した使用中のプラグインキャッシュは使用中のファイルが残って置き換えられないため、元のパスに無いファイルだけを補う。
        copied_marker="$saved_root/$version~copied"
        staging="$destination~restoring"
        rm -rf "$staging" || return 1
        if { [ "$replace_existing" -eq 1 ] || [ -e "$replace_marker" ]; } && [ ! -e "$copied_marker" ] && { [ -e "$destination" ] || [ -L "$destination" ]; }; then
            : >"$replace_marker" || return 1
            rm -rf "$destination" || return 1
        fi
        if [ "$version" = "$installed_version" ] || [ -e "$destination" ] || [ -L "$destination" ]; then
            if [ -e "$copied_marker" ] && [ "$version" != "$installed_version" ]; then
                _complete_codex_plugin_cache "$saved" "$destination" || return 1
            fi
            rm -f "$replace_marker" "$copied_marker" || return 1
            rm -rf "$saved" || return 1
            continue
        fi
        if [ "$same_volume" -eq 1 ]; then
            mv "$saved" "$destination" || return 1
            rm -f "$replace_marker" "$copied_marker" || return 1
        else
            # 別ボリュームのmvは複製と削除を兼ね、途中の失敗で元のパスに不完全なキャッシュが残り得るため、
            # 複製を仕上げてから元のパスへ置き、その後に退避を削除する。
            cp -a "$saved" "$staging" || return 1
            mv "$staging" "$destination" || return 1
            rm -f "$replace_marker" "$copied_marker" || return 1
            rm -rf "$saved" || return 1
        fi
    done
    # プラグインキャッシュを元のパスへ戻した直後に中断すると、対応する退避の無い印だけが残る。
    rm -f "$saved_root"/*~replace "$saved_root"/*~copied || return 1
    rmdir "$saved_root" || return 1
    rmdir "${saved_root%/*}" "${saved_root%/*/*}" 2>/dev/null || true
}

# 期待するバージョンはGitHubのmarketplace（ak110/dotfiles）を登録したCodexが取得したmanifestから読む。
# dotfilesのpost-applyはローカルの作業ツリーをmarketplaceとして登録し、そのバージョンを期待値にする。
# 単体インストーラーは作業ツリーを前提にできないため、配布元の違いをそのまま残す。
# 旧versionのcacheを退避して復元するのは、起動中のCodexのセッションが旧versionのskillsを参照し続けるためである。
_install_codex_basics() {
    local expected_version=""
    local before_state=""
    local before_enabled=""
    local after_state=""
    local after_present="false"
    local after_version=""
    local after_enabled="false"
    local post_add_error=""
    local skill=""
    local skills_present=0
    echo "Codex側のagent-basics プラグインを設定します..."
    if ! _restore_codex_plugin_caches "$CODEX_SAVED_ROOT" "" 0; then
        echo "前回の実行が退避した旧cacheの復旧に失敗しました。退避先を保持します: $CODEX_SAVED_ROOT" >&2
        echo "$CODEX_SAVED_CACHE_RETRY" >&2
        return 1
    fi
    _prepare_codex_marketplace
    if ! before_state=$(_codex_plugin_state); then
        echo "Codex plugin更新前の状態を確認できません。" >&2
        return 1
    fi
    before_enabled=$(_codex_state_value "$before_state" enabled) || return 1
    if [ "$before_enabled" = "false" ]; then
        echo "Codex側のagent-basics は無効に設定されているため、更新しません。"
        return 0
    fi
    expected_version=$(_codex_expected_plugin_version)
    if ! _snapshot_codex_plugin_caches "$CODEX_SAVED_ROOT" "$expected_version"; then
        echo "Codex plugin更新前の旧cacheを退避できませんでした。" >&2
        _restore_codex_plugin_caches "$CODEX_SAVED_ROOT" "" 0 || echo "$CODEX_SAVED_CACHE_RETRY 退避先: $CODEX_SAVED_ROOT" >&2
        return 1
    fi
    if ! codex plugin add "$BASICS_PLUGIN_ID" --json >/dev/null; then
        if ! _restore_codex_plugin_caches "$CODEX_SAVED_ROOT" "" 1; then
            echo "Codex plugin addと旧cacheの復旧に失敗しました。退避先を保持します: $CODEX_SAVED_ROOT" >&2
            echo "$CODEX_SAVED_CACHE_RETRY" >&2
        fi
        return 1
    fi
    if ! after_state=$(_codex_plugin_state); then
        post_add_error="Codex plugin更新後の状態を確認できません。"
    else
        after_present=$(_codex_state_value "$after_state" present)
        after_version=$(_codex_state_value "$after_state" version)
        after_enabled=$(_codex_state_value "$after_state" enabled)
        if [ "$after_present" != "true" ] || [ "$after_enabled" != "true" ] || [ "$after_version" != "$expected_version" ]; then
            post_add_error="Codex plugin更新後の状態が期待値と一致しません。"
        else
            for skill in "$CODEX_PLUGIN_CACHE_ROOT/$expected_version/skills"/*/SKILL.md; do
                if [ -f "$skill" ]; then
                    skills_present=1
                    break
                fi
            done
            if [ "$skills_present" -eq 0 ]; then
                post_add_error="Codex plugin更新後のskills実体を確認できません。"
            fi
        fi
    fi
    # 既存セッションが参照する全旧パスを関数の終了時に成立させるため、復旧は保護区間の終端で行う。
    if ! _restore_codex_plugin_caches "$CODEX_SAVED_ROOT" "$expected_version" 0; then
        echo "Codex plugin更新後の旧cache復旧に失敗しました。退避先を保持します: $CODEX_SAVED_ROOT" >&2
        echo "$CODEX_SAVED_CACHE_RETRY" >&2
        return 1
    fi
    if [ -n "$post_add_error" ]; then
        echo "$post_add_error" >&2
        return 1
    fi
    echo "Codex側のagent-basics プラグインを設定しました。"
}

main() {
    if [ "${1:-}" != "--basics-only" ]; then
        echo "install-claude.shはagent-basicsだけを導入します。--basics-only を付けて実行してください。" >&2
        echo "agent-toolkitはローカルではdotfilesと一緒に導入します（docs/guide/claude-code-installation.md）。" >&2
        return 2
    fi
    _require_command claude "Claude Code" "https://docs.anthropic.com/ja/docs/claude-code/overview"
    _require_command codex "Codex" "https://developers.openai.com/codex/cli/"
    _require_command python3 "Python 3" "https://www.python.org/downloads/"
    _install_agent_basics
    _install_codex_basics
    echo "Claude Code・Codexのagent-basics設定が完了しました。"
}

main "$@"
