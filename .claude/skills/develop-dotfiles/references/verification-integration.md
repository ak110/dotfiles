# レーンの取り込みと検証

守る結果: `実行レビュー`済みの候補と合成後の組み合わせを確実に検証し、他レーンの変更との衝突や未検証コードの混入を防ぐ。

## 統合時の検証

取り込み時とプッシュ前に手元で回す検証は、`agent-toolkit:publish-changes/SKILL.md`「検証とCI」手順3の比較で選ぶ。
本節と`.claude/skills/develop-dotfiles/references/verification-publishing.md`の公開前の手順は、dotfilesでその比較に使う事実と、既定の選択を示す。

レーンは、`実行レビュー`が収束したら次の2つだけを行い、`develop`へ自分で取り込まない。
変更モジュールを使う試験はCIが実行するため、手元では実行しない。

1. レーン固有の検証（受入の操作、CIが動かさない画面試験、`make`・`tmux`・Codex CLIなどが無いCIで省かれる試験の変更など、列の検証コマンドが覆わないもの。なければ変更ファイルに当てる最も軽いチェック）を実行する。
2. `atk lane submit --result <検証とレビューの結果のファイル>`で渡す。
   ブランチを送る前に、マージキューと同じ検証コマンド（`scripts/merge_queue_verify.py --lane`。ファイルの行数などの短いチェック、CIが動かさないチェック、条件に当たる候補だけCI）で、レーンの先端を確かめる。
   CIのうちWindows・更新・導入のジョブが動く条件は、`.claude/skills/develop-dotfiles/references/verification-publishing.md`「CIで持つ検証」にある。
   落ちたら直してコミットし、`実行レビュー`を受けて渡し直す。

渡した後は、マージキュー担当が`.claude/skills/develop-dotfiles/references/merge-queue.md`に従って、最新の`develop`の上でまとめて検証し、入れる。
落ちた変更は、理由を付けて`high`で戻る。

ブランチで渡すため、`atk lane submit`の`--run-verification`は使えない（付けると止まる）。

- `agent-toolkit/agent_toolkit/_atk/serve/`の画面試験（`browser`の印）は、手順2の中で動くCIが確かめるので、手順1では実行しない。
  ほかの場所の画面試験（`pytools/dirsize_browser_test.py`）を変えた時は、`統合時の検証`が手元で動かす。
- 更新の処理（`update_dotfiles`系、`.chezmoiroot`、`.chezmoi-source/`直下の`.chezmoi*`と`run_*`など）の修正は、候補のCIの`test-linux`と`update-dotfiles-upgrade (windows)`で確かめる。
  手元の実環境を汚さないため、`scripts/check_update_dotfiles_upgrade.py`は手元で実行しない。
- 取り込みの後に`develop`へプッシュしたコミットのCIが失敗したら、他のレーンへ取り込まず、`.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開した変更でCIが失敗したとき」に従う。

### 合成直後の短いチェック

レーン担当が統合先をレーンへ手動で取り込んだ直後（マージの後か、競合を解いた後）、`統合時の検証`の前に次を実行する。
失敗したら`統合時の検証`を始めずに直す。
`<取り込み前の共通祖先の完全OID>`は、マージコミットなら`git merge-base HEAD^1 HEAD^2`で得る（統合先のOIDを渡すと、統合先側が消した・改名したファイルと定義の検出が抜ける）。

```sh
uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
uv run --frozen python -E scripts/sync_generated_files.py && git diff --exit-code
uv run --frozen python scripts/removed_paths_check.py <取り込み前の共通祖先の完全OID>
uv run --frozen python scripts/removed_names_check.py <取り込み前の共通祖先の完全OID>
uv run --frozen pytest -q -n 4 skill_reference_form_invariant_test.py agent_toolkit_reference_invariant_test.py agent_toolkit_reference_headings_invariant_test.py
```

合成後はコミットのフックを通らず、一方のレーンが消した・改名したファイル・定義・見出しを他方が参照する不整合は、各レーンの検証では見つからないためである。
通知本文と試験の期待値のずれは、`atk lane submit`が動かす候補のCIで検出する。

## 統合時の検証の実装と観測

`統合時の検証`は、`scripts/pyfltr_precommit.py --integration <統合先の完全OID>`である。
通常は、マージキューの検証（`scripts/merge_queue_verify.py`）が最後に呼ぶ。
`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`は、マージキューの設定を外してレーンがその場で取り込む時だけ使う。

次の全部を満たすHEADでは、使った成功記録を1行で示し、CIが実行しないチェックだけを確かめて終わる。

- HEADそのものに、候補のCIの成功記録がある（取り込み前のHEADから引き継いだ成功は当たらない）。
- HEADが、指定した統合先のコミットを含む。
- 作業ツリーに、未追跡のファイルを含む未コミットの変更がない。

このとき確かめるのは、CIのどのジョブも実行しない印付きの試験（`pytools/dirsize_browser_test.py`）の変更だけである。

上の3条件のどれかを欠くHEADのうち、Pythonファイル・役割文書・画面の資産（`_atk/serve/static/`）のどれかの変更があり、HEADそのものの成功記録も、取り込み前から引き継げる成功記録もないものは、チェックを始めずに不合格にする。
ほかのHEADは、変わったファイルのlint、変わった試験と常時対象の試験、印付きの試験の順に実行し、どれかが失敗したら後を起動しない。
選ぶ規則は`scripts/_pyfltr_precommit_selection.py`、失敗後の再実行を絞る条件は`scripts/_pyfltr_precommit_rerun.py`にある。
選ぶ規則はインポート構造から導く単一の規則に保ち、事象ごとの手書き規則を足さない。

試験を変わったものに絞っているのは暫定で、範囲を戻す条件は`docs/development/design-release.md`「統合時の検証の試験の範囲」にある。
自分で`verify-command`から実行し直す時は、前回の失敗した実行の`record_path`を環境変数`AGENT_TOOLKIT_PREVIOUS_VERIFICATION_RECORD`で渡すと、範囲が絞られる。
