# サプライチェーン攻撃対策としてロックファイルを常に尊重する。依存を更新する場合のみ
# `env --unset=UV_FROZEN` で一時的に無効化する（`UV_FROZEN=` の空文字代入はuvがエラー扱い）。
export UV_FROZEN := 1
export UV_PROJECT_ENVIRONMENT := $(CURDIR)/.venv

# pytestを個別に起動するtargetの共通の起動形。`-v`でテストごとの成否を出力し、保存した出力を
# 個別テストの合否の根拠に使えるようにする。`-o addopts=''`はpyproject.tomlの並列実行などの設定を外す。
PYTEST_RUN = env --unset=UV_PYTHON UV_NO_SYNC=true uv run pytest -v -o addopts='' -p no:cacheprovider

# CIのpython-lint-otherジョブが使うコンテナーイメージ、`ネイティブ依存インストール`ステップの導入パッケージとPythonのバージョン。
# `ci-deps-check`がこの値でCIの依存導入を再現し、ci_workflow_test.pyが.github/workflows/の定義との一致を確かめる。
CI_CONTAINER_IMAGE := ghcr.io/ak110/pyfltr:latest
CI_NATIVE_PACKAGES := poppler-utils libarchive13
CI_PYTHON_VERSIONS := 3.15

help:
	@cat Makefile

# 依存パッケージをアップグレードし導入とRustを検証
update: check-worktree-venv
	env --unset=UV_FROZEN uv sync --upgrade --reinstall-package pyfltr2 --all-groups --all-extras
	env --unset=UV_FROZEN uv lock --upgrade --script agent-toolkit/scripts/launch.py
	$(MAKE) update-lint-tools
	$(MAKE) ci-deps-check
	mise exec -- prek autoupdate
	$(MAKE) update-mise-locks
	$(MAKE) update-actions
	set -e; for lock in $$(git ls-files -- '*Cargo.lock'); do \
		manifest="$$(dirname "$$lock")/Cargo.toml"; \
		mise exec -- cargo update --manifest-path "$$manifest"; \
		mise exec -- cargo fmt --manifest-path "$$manifest" --check; \
		mise exec -- cargo clippy --manifest-path "$$manifest" --locked --all-targets --all-features -- -D warnings; \
		mise exec -- cargo test --manifest-path "$$manifest" --locked; \
	done

# textlint・markdownlint・oxlintと規則のバージョンを上げ、新しい指摘がないことを確かめる。
# 監査で脆弱性が出たら、直ったバージョンをpnpm-workspace.yamlの`overrides`へ書いて再実行する。
update-lint-tools: check-worktree-venv
	pnpm self-update
	pnpm update --latest
	pnpm audit
	env --unset=UV_PYTHON uv run --frozen pyfltr run --no-fix --commands=textlint,markdownlint,oxlint

# リポジトリ用と配布用のmiseのロックファイルを更新
# rustとdotnetはバージョンを明示指定しており、明示指定したバージョンは`mise lock --bump`が自分自身へ解決して
# 変更しないため、設定ファイルのバージョンを書き換える`mise upgrade --bump`を併せて実行する。
# 配布用設定はGitLabバックエンドの`glab`を含み、トークンのfallbackを設定ファイルで無効化する。
update-mise-locks: check-worktree-venv
	mise upgrade --bump rust
	mise lock --bump --platform linux-x64,windows-x64
	uv run --frozen python scripts/update_global_mise.py

# GitHub Actionsのアクションをハッシュピンで最新化（mise未導入時はスキップ）
update-actions:
	@command -v mise >/dev/null 2>&1 || { echo "mise未検出、スキップ。Actionsの更新が不要なら対応不要です。Linux/macOSは 'curl -fsSL https://mise.run | sh'、Windowsは 'winget install jdx.mise' で導入し、miseをPATHへ加えてmake update-actionsを再実行してください。"; exit 0; }; \
	GITHUB_TOKEN=$$(gh auth token) mise exec -- pinact run --update --min-age=1

# 開発環境のセットアップ
setup: check-worktree-venv
	mise run bootstrap
	$(MAKE) install-plugin-version-hook
	@command -v pwsh >/dev/null 2>&1 || echo "警告: pwsh が未導入。PowerShell スクリプトの検証がスキップされる。Ubuntu/Debian なら 'make setup-pwsh' で一括導入可能"
	@command -v chezmoi >/dev/null 2>&1 || echo "警告: chezmoi が未導入。template 検証がスキップされる可能性あり。mise install chezmoiで導入してください。"

# prekは複数refのプッシュで最初のrefしか検査しないため、Gitの入力を直接読む。
# 本文はupdate-dotfilesの導入（pytools/_internal/setup_commit_hook.py）と共有する。
install-plugin-version-hook:
	@set -eu; \
	hook="$$(git rev-parse --git-path hooks/pre-push)"; \
	content="$$(uv run --frozen python -c 'import sys; from pytools._internal.setup_commit_hook import PRE_PUSH; sys.stdout.write(PRE_PUSH)')"; \
	if test -e "$$hook" || test -L "$$hook"; then \
	    test -f "$$hook" && test ! -L "$$hook" && \
	        printf '%s\n' "$$content" | cmp -s - "$$hook" || \
	        { echo "既存のpre-pushを保持しました: $$hook。バージョン検査を既存のフックへ統合してください。" >&2; exit 1; }; \
	else \
	    mkdir -p "$$(dirname "$$hook")"; \
	    (set -C; printf '%s\n' "$$content" > "$$hook"); \
	    chmod +x "$$hook"; \
	fi

# ChromiumとLinuxのシステム依存を初期環境へ導入
setup-browser: check-worktree-venv
	uv run playwright install --with-deps chromium

# Ubuntu/Debian へ pwsh + PSScriptAnalyzer を一括インストールする。
# pyfltrのPSScriptAnalyzerとchezmoiテンプレート検査を
# ローカルでも実行可能にするための開発者向けターゲット。
setup-pwsh:
	sudo apt-get update
	sudo apt-get install --yes wget
	. /etc/os-release && \
	    wget --quiet "https://packages.microsoft.com/config/$$ID/$$VERSION_ID/packages-microsoft-prod.deb" && \
	    sudo dpkg --install packages-microsoft-prod.deb && \
	    rm packages-microsoft-prod.deb
	sudo apt-get update
	sudo apt-get install --yes powershell
	pwsh -NoProfile -Command "Install-Module -Name PSScriptAnalyzer -Scope CurrentUser -Force -SkipPublisherCheck"

# リポジトリ直下の仮想環境を、ロックファイルが選ぶパッケージ集合とCIの基準Pythonのバージョンへそろえる。
# agent-toolkitの開発・検証もこの1つの仮想環境を使い、配布ルートの`agent-toolkit/`には仮想環境を作らない。
# `uv sync`は余分なパッケージを除き、`--python`はバージョンの異なる既存の仮想環境を削除して指定のバージョンで構築する。
# `uv run`の自動同期は余分なパッケージを残すため、この同期に代えない。
# `UV_PYTHON`などで別のバージョンを指定した環境でも、既存の仮想環境のPythonのバージョンを保つ（uv 0.13.1で確認）。
check-worktree-venv:
	@env --unset=UV_FROZEN --unset=UV_PYTHON uv run --no-project --no-config python pytools/_internal/verify_worktree_venv.py "$$PWD" "$$UV_PROJECT_ENVIRONMENT"

SYNC_VENV = uv sync --all-groups --all-extras --python "$$(cat .python-version)"

# 旧pyfltr・pytilpackと、同じ場所を使うpyfltr2・pytilpack2が共存すると、旧バージョンの除去で新バージョンのファイルも消える。
sync: check-worktree-venv
	$(SYNC_VENV)
	@( cd "$$UV_PROJECT_ENVIRONMENT" 2>/dev/null && { test -x bin/pyfltr || test -x Scripts/pyfltr.exe; } && \
		{ test -e lib/python*/site-packages/pytilpack/__init__.py || test -e Lib/site-packages/pytilpack/__init__.py; } ) || \
		$(SYNC_VENV) --reinstall-package pyfltr2 --reinstall-package pytilpack2

# CIのコンテナージョブと同じイメージの中で、CIと同じ依存導入と各Pythonのバージョンの`uv sync`を実行する。
# 作業ツリーは読み取り専用でマウントし、コンテナー内へ仮想環境とビルド生成物を除いて複製してから同期する。
# 書込みマウントで同期すると、コンテナー内のrootユーザーが作業ツリーの所有者を書き換えるためである。
ci-deps-check:
	docker run --rm --user root --entrypoint bash --volume "$(CURDIR):/src:ro" --env UV_FROZEN=1 \
		"$(CI_CONTAINER_IMAGE)" -euo pipefail -c '\
		apt-get update; \
		apt-get install -y --no-install-recommends $(CI_NATIVE_PACKAGES); \
		for version in $(CI_PYTHON_VERSIONS); do \
			rm -rf /work; mkdir /work; \
			tar -C /src --exclude=.venv --exclude=node_modules --exclude=target -cf - . | tar -C /work -xf -; \
			echo "uv sync: Python $$version"; \
			(cd /work && UV_PYTHON=$$version uv sync --all-groups --all-extras); \
		done'

# `format`と`test`は`UV_PYTHON`を外してpyfltrを起動する。`sync`の`--python`は後続のuv起動へ引き継がれず、
# `UV_PYTHON`を継承するとpyfltr本体と、pyfltrがPython系ツールを起動する`uv run`がそのバージョンで仮想環境を再作成するため。

# フォーマット + 軽量lint（開発時の手動実行用。自動修正あり）
format: sync
	env --unset=UV_PYTHON UV_NO_SYNC=true uv run --frozen pyfltr fast

# 全チェック実行（これを通過すればコミット可能）
# `--no-fix`はリンターの自動修正段を抑止する。コミット可否を判定するゲートが判定対象の作業ツリーを
# 書き換えないようにし、担当範囲外のファイルへ差分が出ないようにする。
# 自動修正が必要な場合は`make format`を使う。
test: sync
	env --unset=UV_PYTHON UV_NO_SYNC=true uv run --frozen pyfltr run --no-fix

# 実ブラウザーテストを日常実行
test-browser: sync
	env --unset=UV_PYTHON UV_NO_SYNC=true uv run playwright install chromium
	# CIと同じ開発モードで、監視スレッドの異常などを公開前にも検出する。
	# addoptsの解除後も、共有ブラウザーと失敗証拠の寿命を管理するプラグインは登録する。
	PYTHONDEVMODE=1 $(PYTEST_RUN) -p agent_toolkit._testing.pytest_plugin -m browser agent-toolkit/agent_toolkit/_atk/serve

.PHONY: help update update-lint-tools update-mise-locks update-actions setup install-plugin-version-hook setup-browser setup-pwsh check-worktree-venv sync ci-deps-check format test test-browser
