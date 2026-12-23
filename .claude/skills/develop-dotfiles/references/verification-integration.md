# レーンの統合と検証

守る結果: 実行レビュー済みの候補と合成後の組み合わせを確実に検証し、他レーンの変更との衝突や未検証コードの混入を防ぐ。

## 統合準備での行数検査

マージするレーンの担当は、統合準備の報告の前に、候補の作業ツリーで次の成功記録を用意し、`record_path`を受理する担当へ渡す（HEAD・比較先・引数が一致する成功記録があれば使う）。
受理する担当は、原本のHEADと比較先が今の統合入力と統合先に一致し、作業ツリーがcleanで、終了コードが0であることを確かめる。
合成後の検査の代わりにはしない。

```sh
uv run --frozen python -m agent_toolkit._atk.run_command -- uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
```

## 統合の最終検証

統合時とpush前に手元で回す検証は、`agent-toolkit:publish-changes/SKILL.md`「検証とCI」手順3の比較で選ぶ。
本節と`.claude/skills/develop-dotfiles/references/verification-publishing.md`の公開前の手順は、dotfilesでその比較に使う事実と、既定の選択を示す。

どのレーンも、差分が`.claude/skills/*/SKILL.md`のfrontmatterの`verifies`に当たれば、先に記録を更新する。
そのスキルの網羅検査を再実行し、`uv run --frozen pyfltr verification-sync --update <スキルのパス>`で記録を更新してcommitし、`--review-static`で照合する。

`atk lane handoff`で公開担当へ渡すレーンは、レーン固有の検証だけを行う（CI全体は`atk lane handoff`が一時ブランチで通す）。
ほかのレーンは、実行レビューが収束した後に次の順で進める。
変更モジュールを使う試験は候補のCIが実行するため、手元では実行しない。

1. レーン固有の検証（受入の操作、候補のCIを通さない変更での画面試験、`make`・`tmux`・Codex CLIなどが無いCIで省かれる試験の変更など、統合時の検証も候補のCIも覆わないもの。なければ変更ファイルに当てる最も軽い検査）を実行する。
2. レーンの作業ツリーで候補をCI全体に通す。

   ```sh
   uv run --frozen python scripts/ci_candidate.py
   ```

   - 終了0: 成功したか、CI全体が要らない変更である。
     成功したら、順番を持ったまま手順4まで続けて進める。
   - 終了2: 順番かCIの判定がまだ来ていないか、統合先が進んでいる。
     出力の`次の操作`に従い、同じ引数で再実行する（統合先を取り込んだら、先に本書「合成直後の短い検査」と`--review-static`を通す）。
   - ほか: CIが失敗したか、結果を照会できない。
     失敗は、直してcommitし、実行レビューを受けてから同じコマンドで並び直す。
3. 統合の入力を`atk lane integrate --check-only`で確かめる。
   `project_verification`が空でなければ、そのargvを実行レビュー済みのHEADの作業ツリーで実行する。
   HEADそのものがCI全体に成功していれば数秒で終わり、成功後に統合先を取り込んだHEADでは、lintと試験が動く（本書「統合時の検証の実装と観測」）。
   `target_contained`が`false`なら、`project_verification`が空でも検証が不要とは限らないので、`next_action`に従って統合先を取り込み、確かめ直す。
4. レーン固有の検証、候補のCI、統合時の検証の成功を`integration_ready`の`verification`へ含めて報告し、`atk lane integrate`で統合する。
   統合先が進んで止まった時は、出力の`next_action`に従う。

統合時の検証を手元で再実行させる`--run-verification`は既定で付けず、生成物・設定・`verification-sync`のように合成で初めて失敗しうる対象を変えた候補だけに付ける（レーン固有の検証もmanifestの`verification`へ入れる）。

- 画面試験（`browser`の印）は既定の選択から外れるため、操作例5（`.claude/skills/develop-dotfiles/references/verification-execution.md`）の引数で渡す（manifestの配列では引用符を除き`-o`、`addopts=`と書く）。
  先に`--collect-only`で1件以上選ばれることを確かめる。
- 更新経路（`update_dotfiles`系、`.chezmoiroot`、`.chezmoi-source/`直下の`.chezmoi*`と`run_*`など）の修正は、候補のCIの`test-linux (upgrade)`と`update-dotfiles-upgrade (windows)`で確かめる。
  手元の実環境を汚さないため、`scripts/check_update_dotfiles_upgrade.py`は手元で実行しない。
- `atk run-script lane-run`のレーンでは、`scripts/lane_candidate.py --integration`が`--review-static`と手順2をまとめて実行する。
- 統合の後に`develop`へpushしたcommitのCIが失敗したら、他のレーンへ取り込まず、`.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開した変更でCIが失敗したとき」に従う。

### 合成直後の短い検査

レーン担当が統合先をレーンへ手動で取り込んだ直後（mergeの後か、競合を解いた後）、統合時の検証の前に次を実行する。
失敗したら統合時の検証を始めずに直す。

```sh
uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
uv run --frozen python -E scripts/sync_generated_files.py && git diff --exit-code
uv run --frozen python scripts/removed_paths_check.py <統合先の完全OID>
uv run --frozen python scripts/removed_names_check.py <統合先の完全OID>
uv run --frozen pytest -q -n 4 skill_reference_form_invariant_test.py agent_toolkit_reference_invariant_test.py agent_toolkit_reference_headings_invariant_test.py agent-toolkit/agent_toolkit/_hooks
```

合成後はcommitのhookを通らず、一方のレーンが消した・改名したファイル・定義・見出しを他方が参照する不整合は、各レーンの検証では見つからないためである。

## 統合時の検証の実装と観測

統合時の検証は、`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`が指す`scripts/pyfltr_precommit.py --integration <統合先の完全OID>`である。

次の全部を満たすHEADでは、使った成功記録を1行で示し、CIが実行しない検査だけを確かめて終わる。

- HEADそのものに、候補のCI全体の成功記録がある（取り込み前のHEADから引き継いだ成功は当たらない）。
- HEADが、指定した統合先のcommitを含む。
- 作業ツリーに、未追跡のファイルを含む未commitの変更がない。

このとき確かめるのは、`rust/claude-statusline/`に差分がある時の版の検査と、CIのどのjobも実行しない印付きの試験（`pytools/dirsize_browser_test.py`）の変更である。

上の3条件のどれかを欠くHEADのうち、Pythonファイルか役割文書の変更があり、HEADそのものの成功記録も、取り込み前から引き継げる成功記録もないものは、検査を始めずに不合格にする。
ほかのHEADは、変わったファイルのlint、変わった試験と常時対象の試験、印付きの試験の順に実行し、どれかが失敗したら後を起動しない。
選ぶ規則は`scripts/_pyfltr_precommit_selection.py`、失敗後の再実行を絞る条件は`scripts/_pyfltr_precommit_rerun.py`にある。
選ぶ規則はimport構造から導く単一の規則に保ち、事象ごとの手書き規則を足さない。

試験を変わったものに絞っているのは暫定で、範囲を戻す条件は`docs/development/design-release.md`「統合時の検証の試験の範囲」にある。
manifestの`verification_timeout`は既定の検証にも掛かるため、実行側に上限のない検証を含む時だけ、両方の所要を覆う値で渡す。
自分で`verify-command`から実行し直す時は、前回の失敗した実行の`record_path`を環境変数`AGENT_TOOLKIT_PREVIOUS_VERIFICATION_RECORD`で渡すと、範囲が絞られる。
