---
name: develop-dotfiles
user-invocable: false
description: >
  dotfilesの環境・専用worktree・一時複製・mise状態の準備、変更したatkの起動、依存更新、検証の選定・実行・判定、
  テストの配置・新設・編集・レビュー、テストとCIの所要、取り込み・公開・公開前チェック、画面の実描画と実ブラウザー検証に使う。
  makeのupdate・test・format・setup-browser・setup-pwsh・test-browser、pyfltr・pytestの直接起動も含む。
  コミットの種別・メッセージ方針・.gitmessageの編集、Claude Code・Codex・Antigravity本体のバイナリ調査、review-sessionの固有資料の特定、
  dotfilesを含むprocess-wi（all-reposのオーケストレーターを含む）の所要目標と完成条件の適用時にも使う。
---

# dotfilesの開発手順

守る結果: 作業環境と検証を実環境から適切に分離し、必要なチェックとテストだけを無駄なく通して変更を壊さずに取り込み・公開する。

今の作業を下表で選び、操作の前に該当節を1件ずつ開く（既読の資料は再利用し、リリース運用は`release-dotfiles`、配布元と配布先の対応は`dotfiles-repo-layout`が扱う）。

## 作業と資料

| 作業 | 読む節 |
| --- | --- |
| 検証と公開（どの作業でも） | 本書「検証で守ること」 |
| レーンの準備 | 本書「所要時間と完成条件」「作業ツリーの準備」 |
| テストの作成とレビュー | `.claude/skills/develop-dotfiles/references/verification.md`「テスト配置」 |
| 実装とレビュー | `.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」、`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」「実行の記録と検証範囲」「テストとCIの所要基準」 |
| 画面・通知の設計、委譲、レビュー、実ブラウザーでの検証 | `.claude/skills/develop-dotfiles/references/browser.md`「atk serveの画面と実ブラウザー」 |
| レーンの取り込み | `.claude/skills/develop-dotfiles/references/verification-integration.md`「統合時の検証」。合成・競合解消の直後は「合成直後の短いチェック」も使う |
| 公開 | `.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開前の検証」「公開前チェックとCIだけが実行するチェック」「CI試験の初回結果を確認する」「一時ブランチの片付け」 |
| 公開した変更でCIが失敗したか、反映したホストが止まった時の復旧 | `.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開した変更でCIが失敗したとき」 |
| Windowsでの更新全体の試行 | `.claude/skills/develop-dotfiles/references/worktree.md`「Windowsの更新を最後まで試す」 |
| 依存更新、ホストの調査、コミット、文書の語調 | 本書の該当節 |
| チェックや試験の仕組みの不足を探す点検 | `docs/development/audit-records-agent-readiness.md`「8層の判定と観測した根拠：2026年12月24日」（前回の判定と再点検の手順） |

## 検証で守ること

コマンドと細目は上の表の資料にある。
チェックと検証は、行う時で次の名前に分ける。

- **レビュー前チェック**: 初回の`実行レビュー`の前に通す`--review-static`。
- **候補のCI**: 取り込みの前のブランチか候補に対して動くCI。
- **統合時の検証**: 取り込みの時に、統合先と合わせた先端で行う検証。
- **公開前チェック**: 公開担当がプッシュの前に実行する`make sync`・`function-hooks-types`・`claude-plugin-validate`の3つ。

守ることは次のとおり。

- 手元の試験は、変更が壊しうると分かっている試験だけを`--no-always-targets`を付けて実行する。
  広い範囲の試験（`make test`など）と試験が6件以上になる画面の試験のファイル指定は手元で実行せず、候補のCIに任せる（画面は`.claude/skills/develop-dotfiles/references/browser.md`「レーンのブラウザー受入」）。
  候補のCI全体は、`実行レビュー`の結果を待つ間は始めない（例外は`.claude/skills/develop-dotfiles/references/verification-execution.md`「実行の記録と検証範囲」）。
  共通設定・`conftest.py`・依存を変えて全テストが対象になる時も、手元は代表の試験に絞る。
- 初回の`実行レビュー`の前に、未コミットの差分がない状態で`uv run --frozen python scripts/pyfltr_precommit.py --review-static <着手時の基点>`の`レビュー前チェック`を実行し、成功記録をレビューへ渡す。
  変えた試験と全部の`*_invariant_test.py`も動き、件数と合否が短い要約で出るため、出力は直接読み、同じHEADでそれらを手動の`pytest`で重ねない。
  レーン内で実装を分担する時は、分担先は担当範囲の検証に絞り、レーン担当が全員の変更をまとめた先端で初回の`レビュー前チェック`を1回実行する。
  このチェックは、別のチェックや別のHEADの成功では代えられず、依頼文が`全体検証`をCIに任せていても省けない。
  レビュー指摘か試験の失敗を直した後は、同じコマンドが、前の実行の後に変えたファイルのlintと、変わった試験と前に失敗した試験だけを調べる。
  前の実行の後にファイルの追加・削除か統合先の取り込みもあれば、コマンドが自動で全部を調べ直す。
  `再レビュー`にはこの結果を渡し、直しに関係する試験のうち、このコマンドで動かなかったものだけを足す。
  統合先を取り込んだだけで直しがなければ、実行しない。
  Pythonか役割文書などを変えた候補は、CIの成功も待つ（条件は`scripts/ci_candidate.py`の`required_reasons`と`platform_reasons`にある）。
  CIを待つ候補では、同じHEADで横断テストの全部に合格した記録があれば、`atk lane submit`は横断テストをやり直さずにCIへ進む。
  直した後に対象を絞って合格しただけの候補などでは、`scripts/merge_queue_verify.py`の`_CROSS_FILE_TESTS`と、変えたPythonファイルの`ruff check`だけをCIの前に動かし、全体の型チェックとほかの横断テストはCIまで動かない。
  直しが変えていない利用先を壊しうる時は、当たる横断テストと、全体の型チェック（`uv run --frozen pyfltr ci --commands=ty`）を先に動かす。
  プッシュの前のフックが成功記録を求める一時ブランチ（`.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開前フックの仕様」）を自分で送る時だけ、送るHEADで`--whole`を足して全部を実行し直す。
- 公開担当は、プッシュの前に`公開前チェック`を実行する。
  CIのpyfltrがこのチェックを無効にしており、欠陥がCIを通ってホストへ届くため、候補のCIや`統合時の検証`の合格では代えられない。
  同じツリーでそのチェック自身が成功した記録があれば省ける（`publish-candidate`で必要な記録は`.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開前チェックとCIだけが実行するチェック」に従う）。
  `function-hooks-types`は、記録にあるバージョンが今の`claude --version`とも同じ時に限る。

## 読込表

- `atk` のCLIを変更したら、コミット前に実プロセスで確かめるため `.claude/skills/verify/SKILL.md` を使う。
- `/atk-mode review-session` で本リポジトリを振り返るときは、ホストに合う資料を読む。
  Claude Codeでは `~/.claude/docs/session-review-dotfiles.md`、Codexでは `~/.codex/docs/session-review-dotfiles.md` を使う。
  直す時は、どちらも直接編集せず `.chezmoi-source/dot_claude/docs/session-review-dotfiles.md` を編集する。

## 依存関係の更新

`make update` の主な対象は `uv.lock`、`agent-toolkit/scripts/launch.py.lock`（`uv lock --upgrade --script`）、`pnpm-lock.yaml`、Git管理下のすべての `Cargo.lock` である。
`pnpm-lock.yaml`はtextlint・markdownlint・oxlintのバージョンを固定し、`make update-lint-tools`だけでも更新できる。
新しいバージョンが文書へ新しい指摘を出したら、同じ変更で直す。
公開から日の浅いバージョンを採用しない方針は`docs/development/development.md`「サプライチェーン攻撃対策」にある。
期間（`exclude-newer`）と除外（`exclude-newer-package`）は2か所にある。
プロジェクトの解決では`pyproject.toml`の`[tool.uv]`、ランチャーの解決では`agent-toolkit/scripts/launch.py`冒頭の`[tool.uv]`が別々に定める。
公開直後の自作パッケージのバージョンへ上げるときは、両方の除外を確かめる。
日々の一括更新は、process-loopの定期の仕事が`make update`で行い、合格した差分をマージキューへ渡す（`operate-ak110-projects`「依存の一括更新」）。
担当が依存を名指しして更新する時は、関係のない差分を混ぜないよう、対象を含む最も小さい`Makefile`のターゲットを選ぶ（GitHub Actionsのハッシュピンだけなら`make update-actions`）。
更新の対象に含まれないロックファイルの日付だけを理由に`make update`を実行しない。
両uvロックの更新後は `ci-deps-check` でコンテナー内の導入を確かめ、`prek autoupdate`、`mise lock`、`pinact` へ進み、Rustのロックは `Cargo.toml` 制約内で更新してfmt・clippy・testを実行する。
通信・通知・認証・保存を任せる依存のメジャーバージョンを上げる時は、既定の時限の変化で処理が止まるのを防ぐため、使用箇所と既定値を比べ直す。
比べる一覧は`docs/development/audit-records-dependencies.md`「実行時の動きを任せる仕組みと公式ガイドの比較：2026年12月24日」にある。
`全体検証`の範囲は`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」に従う。

## ホスト本体のバイナリの検索

公式資料と提供元のIssueで判断できない挙動は、実体のバイナリを`rg`の固定文字列検索（件数）とエスケープした正規表現（前後の文）で調べ、出力はmanaged-tempへ保存してから読む。
タイムアウトと該当なしを区別し、文字列テーブルとJavaScriptソースの双方の一致を取りこぼさないため、`-m`で制限せず全件を保存する。
未記載設定を見逃さないよう、公式資料の欄一覧に載っていない事実だけではホストがその設定を読まない根拠にせず、機能がないと判断する前に本体の文字列を同じ方法で調べる（Antigravityは一覧外の`disable-model-invocation`を本体で読んでいた）。
Antigravityの観測と再検証は`docs/development/audit-records-antigravity.md`「.claude/skills/develop-dotfiles/SKILL.md：ホスト本体のバイナリの検索：2026年12月8日」にある。
結果は`agent-basics:bugfix/references/diagnosis.md`「場面ごとの確かめ方」に沿って公式資料・Issueと合わせて判断する。

| 対象 | パス・コマンド |
| --- | --- |
| 実体 | `B=$(readlink -f "$(command -v claude)")`、 `C=$(readlink -f "$(command -v codex)")`、 `A=$(readlink -f "$(command -v agy)")`（バージョンは`agy --version`） |
| 特定のバージョンのClaude Code | `~/.local/share/claude/versions/<バージョン>` |
| 件数 | `timeout 60 rg -a -c -F -- '<検索文字列>' "$B"` |
| 前後の文 | `timeout 60 rg -a -o -- '.{0,200}<正規表現にエスケープした検索文字列>.{0,200}' "$B"` |

正規表現の `.` は改行や不正なUTF-8シーケンスで止まるため、前後の文は指定より短いことがある。
観測は`docs/development/audit-records-project-environment.md`「develop-dotfiles：ホスト本体のバイナリの検索：2026年10月4日」にある。

## 所要時間と完成条件

本リポジトリのWIは、選定から、そのWIを含む公開のCI・反映の検収までを180分以内に終えることを目安にする（エージェントが決めた値で、別cwdのall-reposのオーケストレーターも同じ）。
目安を超えた時は長くかかった工程を確かめ、繰り返す遅れや削れる負担の改善策は、既存WIへ追記するか`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」に従って登録する。

1レーンの件数と費用の要件は`agent-toolkit:process-wi/references/selection.md`「レーン分けと配分」に従い、その枠内で配分・順序・共有検証と成功の再利用を比べる。
別セッションの計測はその担当と合意した空き時間で行う。
マシン飽和を防ぐため内部担当の同時数は委譲先上限（`atk config`の`agents_concurrency`、初期値は論理CPU数×1.5）以下で見込む。
計測範囲は`.chezmoi-source/dot_claude/docs/session-review-dotfiles.md`「セッションの所要時間目標」、比較の基準値は`docs/development/design-session-review.md`「所要分析の基準値」に従う。

## コミットメッセージ方針

コミットのtypeを判定するときは `docs/development/commit-types.md` の判定例を使う。
共通のメッセージ方針を変えるときは、`<plugin root>/skills/commit-changes/SKILL.md`、`<plugin root>/skills/process-wi/references/lane.md`「実装」、`.gitmessage`（Gitで入力する人が読む）へ反映する。

更新の後に、普段の`update-dotfiles`以外の操作が要る環境がある変更では、コミットの本文に次の段落を書く。
公開担当が、その変更を含む便のリリースPRの冒頭に載せる。

```text
リリース案内: <対象の環境と、更新の後に行う操作。手順の文書があればmaster上のURL>
```

段落の文はPRにそのまま載るので、読む人に向けた完成した文にする。
この段落を含むコミットを取り消す時は、本文に`This reverts commit <元のコミットの完全OID>.`の行を置く（`git revert`の初期の本文にある）。
この行がないと、取り消した変更の案内が載る。

## 文書の語調の診断

`agent-doc-tone`（`make test`とコミット時に動き、単独では`uv run --frozen pyfltr run --commands=agent-doc-tone`）は、エージェントが実行時に読むMarkdownを判定する。
`_DENIED_PATTERNS`に一致した説明文だけが失敗になり、`_CAUTION_PATTERNS`と密度の超過は終了0の警告で、書き直すかは文脈で決める（指標と閾値は`scripts/check_agent_doc_tone.py`の定数）。
警告では、曖昧な指示語を具体名へ変えて害のない否定を肯定形へ直す。
実害を防ぐ禁止、専門用語、正式名称、引用、検出データと保存形式名は用途を区別して保つ。

## 作業ツリーの準備

dotfilesの`develop`向けの新しいレーンは、取得した`origin/develop`の先端から始める。
`atk lane create`は手元の`develop`を使うので、遅れていれば`git merge --ff-only origin/develop`で進めてから作る。
手元が先行している時は、未プッシュの取り込みを失わないよう戻さず、その先端から作る。
CIの結果は待たず、失敗が分かっている時だけ、不具合を並行作業へ広げないよう通常の新規作業を保留する。
既存のレーンは作り直さず独立した作業を続け、オーケストレーターは公開や復旧と結果確認を先に進める。

環境を作る前、変更した `atk` を起動する前、試行を回収する前に、作業場所に応じた準備と後始末を `.claude/skills/develop-dotfiles/references/worktree.md`「作業ツリーの準備」で確認する。
