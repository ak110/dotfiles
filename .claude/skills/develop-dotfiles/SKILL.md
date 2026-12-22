---
name: develop-dotfiles
user-invocable: false
description: >
  dotfilesの環境・専用worktree・一時複製・mise状態の準備、変更したatkの起動、依存更新、検証の選定・実行・判定、
  テストの配置・新設・編集・レビュー、テストとCIの所要、統合・公開・push前検証、画面の実描画と実ブラウザー検証に使う。
  makeのupdate・test・format・setup-browser・setup-pwsh・test-browser、pyfltr・pytestの直接起動も含む。
  commit type・メッセージ方針・.gitmessageの編集、Claude Code・Codex・Antigravity本体のバイナリ調査、review-sessionの固有資料の特定、
  dotfilesを含むprocess-wi（all-reposのオーケストレーターを含む）の所要目標と完了条件の適用時にも使う。
---

# dotfilesの開発手順

守る結果: 作業環境と検証を実環境から適切に分離し、必要な検査だけを無駄なく通して変更を壊さずに統合・公開する。

今の作業を下表で選び、操作の前に該当節と条件付きの参照資料を1件ずつ開く（既読の資料は再利用し、リリース運用は`release-dotfiles`、配布元と配布先の対応は`dotfiles-repo-layout`が扱う）。

## 作業と資料

| 作業 | 本書で先に選ぶ節 |
| --- | --- |
| レーンの準備 | 「所要時間と完了条件」「作業ツリーの準備」 |
| 実装とレビュー | 「テスト配置」「変更範囲の検証の値」「検証コマンドの実行」「実行の記録と検証範囲」「テストとCIの所要基準」 |
| 画面・通知の変更 | 「atk serveの画面と実ブラウザー」「レーンのブラウザー受入」 |
| レーンの統合 | 「統合準備での行数検査」「統合の最終検証」。合成・競合解消時は「合成直後の短い検査」も使う |
| 公開 | 「公開前の検証」「push前のチェックとCIだけが実行するチェック」「CI試験の初回結果を確認する」「テストとCIの所要基準」 |
| 条件付きの作業 | 依存更新、ホストの調査、commit、文書の語調、Windowsの更新は該当節を使う |

## 読込表

- 不変条件のテストの検証対象を探索する前に、直接影響の範囲を決めるため `agent-basics:check-execution/references/verification-scope.md` を全文読む。
- `atk` のCLIを変更したら、commit前に実プロセスで確かめるため `.claude/skills/verify/SKILL.md` を使う。
- `/atk-mode review-session` で本リポジトリを振り返るときは、ホストに合う資料を読む。
  Claude Codeでは `~/.claude/docs/session-review-dotfiles.md`、Codexでは `~/.codex/docs/session-review-dotfiles.md` を使う。
  原本は `.chezmoi-source/dot_claude/docs/session-review-dotfiles.md` にある。

## 依存関係の更新

`make update`・`make update-actions` を候補にするときは、先に `.claude/skills/develop-dotfiles/references/dependency-update.md` で対象と手順を確認する。
GitHub Actionsのハッシュピンだけなら `make update-actions` を使い、それ以外はスコープ外の差分混入を防ぐため `Makefile` の `update` と子targetが依頼対象を含むときだけ `make update` を候補にする。
両uvロックの更新後は `ci-deps-check` でコンテナー内の導入を確かめ、`prek autoupdate`、`mise lock`、`pinact` へ進み、Rustのロックは `Cargo.toml` 制約内で更新してfmt・clippy・testを実行する（全体検証範囲は「変更範囲の検証の値」）。

## ホスト本体のバイナリの検索

公式資料と提供元のIssueで判断できない挙動は、実体のバイナリを`rg`の固定文字列検索（件数）とエスケープした正規表現（前後の文）で調べ、出力はmanaged-tempへ保存してから読む。
タイムアウトと該当なしを区別し、文字列テーブルとJavaScriptソースの双方の一致を取りこぼさないため、`-m`で制限せず全件を保存する。
未記載設定の見落としを防ぐため、公式資料の欄一覧に載っていない事実だけではホストがその設定を読まない根拠にせず、機能がないと判断する前に本体の文字列を同じ方法で調べる（Antigravityは一覧外の`disable-model-invocation`を本体で読んでいた）。
Antigravityの観測と再検証は`docs/development/audit-records-antigravity.md`「.claude/skills/develop-dotfiles/SKILL.md：ホスト本体のバイナリの検索：2026年12月8日」にある。
検索例は`.claude/skills/develop-dotfiles/references/host-binaries.md`にあり、結果は`agent-basics:bugfix/SKILL.md`「場面ごとの確かめ方」に沿って公式資料・Issueと合わせて判断する。

## 所要時間と完了条件

本リポジトリのWIは、選定から、そのWIを含む公開のCI・反映の検収までを原則180分以内に収める（別cwdのall-reposのオーケストレーターも同じ。見直しは`agent-basics:quality-principles/references/qcd.md`の原則2）。
目標と実績を比べて超過した工程と原因を記録し、繰り返す遅れや削れる負担の改善策は、既存WIへ追記するか`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」に従って登録する。

レーン数の上限と費用の要件は`agent-toolkit:process-wi/SKILL.md`「レーン分けと配分」に従い、その枠内で配分・順序・共有検証と成功の再利用を比べる。
共有実行枠の競合遅延を防ぐため方式・性能の全量比較計測は必須検証と重ならない時間へ置き（本書「検証コマンドの実行」）、別セッションの計測はその担当と合意した空き時間で行う。
マシン飽和を防ぐため内部担当の同時数は委譲先上限（`atk config`の`agents_concurrency`、初期値は論理CPU数×1.5）以下で見込む。
計測範囲は`.chezmoi-source/dot_claude/docs/session-review-dotfiles.md`「セッションの所要時間目標」、比較の基準値は`docs/development/design-session-review.md`「所要分析の基準値」に従う。

## コミットメッセージ方針

commitのtypeを判定するときは `docs/development/commit-types.md` の判定例を使う。
共通のメッセージ方針を変えるときはエージェント向け方針とGit入力時案内の両方へ反映する（対応は `.claude/skills/develop-dotfiles/references/commit-message.md`）。

## atk serveの画面と実ブラウザー

画面や通知を設計・委譲・レビューする前と、実ブラウザーで検証する前に、表示方針・隔離・停止と失敗時調査を `.claude/skills/develop-dotfiles/references/browser.md`「atk serveの画面と実ブラウザー」で確認する。

## 文書の語調の診断

`agent-doc-tone` の報告では `.claude/skills/develop-dotfiles/references/verification-values-tone.md` の終了状態と閾値を参照し、曖昧な指示語を具体名へ変えて害のない否定を肯定形へ直す。
実害を防ぐ禁止、専門用語、正式名称、引用、検出データと保存形式名は用途を区別して保つ。

## 作業ツリーの準備

並行作業へ不具合を広げないため、dotfilesの`develop`向けの新規レーンは原則として公開CIに通った`origin/develop`から始める。
`atk lane create`は手元の`develop`を使うので、オーケストレーターは作成前に取得した`origin/develop`と手元の先端が一致し、そのOIDへのpushのCIが成功したことを確かめる。
作成後も作業開始前にレーンのHEADとそのOIDを比べる。
不一致・未公開・CI待ち・失敗・照会不能なら、通常の新規作業は保留する。
既存のレーンは作り直さず独立した作業を続け、オーケストレーターは公開や復旧と結果確認を先に進める。
復旧担当は失敗した版を調べて直せる（`.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開した変更でCIが失敗したとき」）。

環境を作る前、変更した `atk` を起動する前、試行を回収する前に、作業場所に応じた準備と後始末を `.claude/skills/develop-dotfiles/references/worktree.md`「作業ツリーの準備」で確認する。

## テスト配置

テストを作成・変更・レビューする前に、配置と隔離、実環境を使える条件を `.claude/skills/develop-dotfiles/references/verification.md`「テスト配置」で確認する。

## 変更範囲の検証の値

検証を選ぶ前に、変更箇所と利用側に必要な試験、例外とCIの担当範囲を `.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」で確認する。

### pytest分割の所要記録更新

試験の分割や所要の偏りを直すときに、更新条件と計測例を `.claude/skills/develop-dotfiles/references/verification.md`「pytest分割の所要記録更新」で確認する。

## 検証コマンドの実行

検証を起動する前に、共有枠の扱いと実行できない場合の対応を `.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」で確認する。

### 短い検証を共有枠の外で進める

試験や静的検査の対象を限定するときに、共有枠を使わない条件と引数を `.claude/skills/develop-dotfiles/references/verification-execution.md`「短い検証を共有枠の外で進める」で確認する。

### 実行の記録と検証範囲

実装からレビューに進むときに、整形・検査・commitの順序、失敗の調査と渡す記録を `.claude/skills/develop-dotfiles/references/verification-execution.md`「実行の記録と検証範囲」で確認する。

### レーンのブラウザー受入

画面の変更を統合準備へ渡す前に、受入の対象と収集・実行の方法を `.claude/skills/develop-dotfiles/references/browser.md`「レーンのブラウザー受入」で確認する。

## テストとCIの所要基準

試験の設計・レビューやCIの所要を判断するときに、計測条件と改善の基準を `.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」で確認する。

## 統合準備での行数検査

マージする候補を確定する前に、行数検査と成功記録の受理条件を `.claude/skills/develop-dotfiles/references/verification-integration.md`「統合準備での行数検査」で確認する。

## 統合の最終検証

統合を準備・実行する前に、候補CIの要否、レーン固有と統合時の検証、報告と再開の条件を `.claude/skills/develop-dotfiles/references/verification-integration.md`「統合の最終検証」で確認する。

### 合成直後の短い検査

レーンの合成や競合解消の直後に、広い検証に進む前の検査を `.claude/skills/develop-dotfiles/references/verification-integration.md`「合成直後の短い検査」で確認する。

## 公開前の検証

公開の前に、リリース方式、フックの導入と検証の順序を `.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開前の検証」で確認する。

## push前のチェックとCIだけが実行するチェック

push前に、手元で必要な検査とCIに任せる検査、失敗時の対応を `.claude/skills/develop-dotfiles/references/verification-publishing.md`「push前のチェックとCIだけが実行するチェック」で確認する。

## CI試験の初回結果を確認する

CIの結果を受け取るときに、初回の失敗を調査・記録する条件を `.claude/skills/develop-dotfiles/references/verification-publishing.md`「CI試験の初回結果を確認する」で確認する。

## Windowsの更新を最後まで試す

Windowsで更新全体を試す前に、使い捨て環境の条件と判断できる範囲を `.claude/skills/develop-dotfiles/references/worktree.md`「Windowsの更新を最後まで試す」で確認する。
