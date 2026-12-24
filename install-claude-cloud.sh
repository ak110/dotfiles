#!/bin/bash

set -euo pipefail

REPO_URL="${DOTFILES_REPO_URL:-https://github.com/ak110/dotfiles.git}"
BRANCH="${DOTFILES_BRANCH:-master}"
SRC_DIR="${AGENT_TOOLKIT_CLOUD_SRC:-/opt/agent-toolkit-src}"
RUNTIME_DATA="${AGENT_TOOLKIT_RUNTIME_DATA:-/opt/agent-toolkit-data}"

_fail() {
    echo "install-claude-cloud: $1" >&2
    exit 1
}

_require_command() {
    command -v "$1" >/dev/null 2>&1 || _fail "$1が見つかりません。$2"
}

_install_git() {
    local codename keyring=/etc/apt/keyrings/git-core-ppa.asc
    local key=F911AB184317630C59970973E363C90F8F1B6217
    codename="$(sed -n 's/^VERSION_CODENAME=//p' /etc/os-release)" &&
        curl -fsSL "https://keyserver.ubuntu.com/pks/lookup?op=get&options=mr&search=0x$key" -o "$keyring" &&
        chmod 644 "$keyring" &&
        echo "deb [signed-by=$keyring] http://ppa.launchpad.net/git-core/ppa/ubuntu $codename main" \
            >/etc/apt/sources.list.d/git-core-ppa.list &&
        apt-get update -qq &&
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git
}

_ensure_git() {
    local version major minor
    version="$(git version | cut -d ' ' -f 3)"
    IFS=. read -r major minor _ <<<"$version"
    if [ "$major" -gt 2 ] || { [ "$major" -eq 2 ] && [ "$minor" -ge 47 ]; }; then
        return
    fi
    echo "gitの更新: ${version}は2.47より古いため、新しいgitを入れます"
    _install_git ||
        echo "install-claude-cloud: 新しいgitを入れられませんでした。git ${version}のまま続けるため、一部の操作が失敗することがあります。" >&2
}

main() {
    _require_command git "クラウド環境のイメージにgitがあることを確認してください。"
    _ensure_git
    _require_command uv "クラウド環境のイメージにuvがあることを確認し、無ければセットアップでuvを導入してから再実行してください。"

    if [ -d "$SRC_DIR/.git" ]; then
        echo "更新: $SRC_DIR"
        git -C "$SRC_DIR" fetch --quiet --depth 1 origin "$BRANCH" ||
            _fail "$REPO_URL のbranch $BRANCH を取得できませんでした。ネットワーク設定（GitHubへの接続）を確認してください。"
        git -C "$SRC_DIR" reset --quiet --hard FETCH_HEAD ||
            _fail "$SRC_DIR を取得したコミットへ更新できませんでした。$SRC_DIR を削除してから再実行してください。"
    else
        echo "取得: $REPO_URL ($BRANCH) -> $SRC_DIR"
        git clone --quiet --depth 1 --branch "$BRANCH" "$REPO_URL" "$SRC_DIR" ||
            _fail "$REPO_URL のbranch $BRANCH をcloneできませんでした。ネットワーク設定（GitHubへの接続）と取得先の書込権限を確認してください。"
    fi

    echo "依存の準備: $RUNTIME_DATA"
    AGENT_TOOLKIT_RUNTIME_DATA="$RUNTIME_DATA" uv run --no-cache --no-config --no-project --python 3.15 python \
        "$SRC_DIR/agent-toolkit/scripts/launch.py" --prepare-if-missing agent_toolkit/agents_server_mcp.py --check-dependencies ||
        _fail "agents_serverの依存を準備できませんでした。Python 3.15とPythonパッケージ配布先へのネットワーク接続を確認してください。"

    echo "準備が完了しました。環境の「Environment variables」欄へ次の2行を保存してください。"
    echo "CLAUDE_CODE_PLUGIN_DIRS=$SRC_DIR/agent-toolkit"
    echo "AGENT_TOOLKIT_RUNTIME_DATA=$RUNTIME_DATA"
}

main "$@"
