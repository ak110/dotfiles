---
name: agent-toolkit-edit
user-invocable: false
description: >
  `agent-toolkit/`・`agent-basics/`配下のプラグイン（入口`atk-mode`と手順書を含むスキル・サブエージェント・フックスクリプト・marketplace記述）、
  `.claude-plugin/marketplace.json`を編集するときに使う。
  生成物の同期・marketplace管理、hookと役割文書の規約、内部仕様の資料の索引、レビュー担当の指示・モデル変更時の評価セットの比較と、評価の事例・合成素材の追加を含む。
---

# agent-toolkit（Agent Plugins・Claude Code・Codex・Antigravity）

配布するプラグインを編集する担当が、生成物・配布・hook・役割の規約を外さずに変更し、配布先のユーザー環境へ検証済みのプラグインを届けられるようにする。
エージェント向け文書の改訂に共通する手順（既存の方針との照合、規範を削除・縮小するときの消失確認など）は`.claude/skills/edit-dotfiles-norms/SKILL.md`が扱う。

## 作業と資料

編集する対象と今の工程に当たる行をすべて選び、各判断の前に該当資料を1件ずつ開く。
同じ資料を複数の作業に使う場合は、既読の節を再利用する。
条件に応じて選ぶこの表と、対象の操作前に全文を読む「読込表」を併せて使う。

| 作業・条件 | 読む資料 |
| --- | --- |
| 配布物のコード、文書、コメントを編集・改訂する | スキル`agent-basics:writing-standards`と`agent-basics:review-standards`を起動する |
| 配布時の採番、生成物の同期、導入後の版の確認、報告のいずれかを行う | `.claude/skills/agent-toolkit-conventions/references/distribution.md` の該当する手順と配布経路 |
| 作業ツリーで改訂した配布物の挙動を確かめる、hookが新たに操作を止めた | `.claude/skills/agent-toolkit-conventions/references/distribution.md`「worktreeでの編集時の注意」 |
| 新しいCLI、コマンド、ラッパースクリプトを公開する計画を起草する | `.claude/skills/agent-toolkit-edit/references/implementation.md`「新規CLI公開時の疎通確認」 |
| hookの実装・登録・判定・通知・出力を新設・変更する | `.claude/skills/agent-toolkit-conventions/references/hooks.md` の該当する節と本書「運用上の不変条件」 |
| 既存のhookの実装、登録、判定を変える計画の採否を決める（実装だけの改修を含む） | 変更するhookの名前と働きを表す語で`git log -i -E --grep=<語>`を検索して同じ原因条件の障害を記したcommit本文を読み、`docs/development/design.md`の索引から選ぶhookの設計記録の該当節を読む。読んだ障害から守る条件を採否と検証へ対応付ける |
| hook、自動チェック、永続状態、配送経路など新しい仕組みを足す計画を起草する、その変更を実行レビューする | `.claude/skills/edit-dotfiles-norms/SKILL.md`、本書「運用上の不変条件」 |
| `atk`のサブコマンドや出力を新設・変更する、またはtoolkitのコード、起動・配布処理・依存、MCPの名前、権限、計画の構造、`atk serve`の共有資産を設計・編集する | `.claude/skills/agent-toolkit-edit/references/implementation.md` の配置と層、出力など対象の節、本書「運用上の不変条件」 |
| 設定キーやWIのfrontmatter項目を加える変更を計画・実行レビューする | `.claude/skills/agent-toolkit-edit/references/implementation.md`「設定キーとWIのfrontmatterを増やす判断」 |
| サブエージェント定義と役割文書（`<役割名>.parent.md`、`<役割名>.subagent.md`）か、それらが関わる手順を作る・改める | `.claude/skills/agent-toolkit-conventions/references/roles.md` の宣言・接続と入出力の契約。コンテキスト境界の判断は`agent-toolkit:atk-mode/references/agent-documents.md` |
| 配布するプラグインの文書、スキル、役割の契約を編集する、機構や外部インターフェースの変更に伴う文書と生成物の追随先を確定する、観測に基づく技術的条文と監査記録を扱う | `.claude/skills/agent-toolkit-edit/references/documents.md` の付帯作業と対象の節 |
| 読込表の行を書く・直す | `agent-basics:agent-document-standards/SKILL.md`「読込表」 |
| 文書や役割の本文・読込表に実行例、説明用のパス、別プラグインの資料への参照を書く、hook登録の`command`を編集する、MCP定義をCodex向けに変換する | `.claude/skills/agent-toolkit-edit/references/implementation.md`「プラグイン内リソースの参照書式」 |
| WI処理の工程や運用を担うスキル、`agent-toolkit/skills/delegate/roles/`の`<役割名>.subagent.md`、`atk wi`の実装、`agent-toolkit/agent_toolkit/_atk/run_skill.py`、`agent-toolkit/agent_toolkit/_atk/orchestrator.py`を編集する | `agent-toolkit:atk-mode/references/workflow-overview.md`を読む。ユーザーの判断、操作、観測結果が変わるときだけ、対応する`docs/guide/`の節も読む |
| process-loop（`atk wi process-loop`）を変える | `docs/development/design-process-loop-llm-orchestrator.md`「判断とコードの分担」に照らし、オーケストレーターの判断をコードへ置き換える局所修正を避ける。ユーザーが決めた目的と制約は`docs/development/concepts-process-loop.md` |
| スキル（`SKILL.md`、`references/`）を新設・編集する | `agent-basics:agent-document-standards/references/agent-skills.md` |
| `.ps1`、`.ps1.tmpl`、`.psm1`、`.psd1`を編集する | `agent-basics:shell-ci-coding-standards/references/powershell.md` |
| レビュー担当への指示かモデルの割り当てを変える、レビュー評価の事例・合成素材を足す・直す | `.claude/skills/agent-toolkit-eval-sets/references/review-eval-set.md` の事例対応と評価の手順 |
| 確認要否を定める条文を変える | `.claude/skills/agent-toolkit-eval-sets/references/confirmation-eval-set.md` の対象条文、課題と比較手順 |

## 内部仕様の索引

`agents_server`の共有状態、hookが共有するセッション状態、委譲先の調査の手順、環境変数の一覧は、実装者向けの資料として`docs/development/`にある。
状態の保存先、更新する主体、状態ファイルの構成、ログの所在、診断項目、環境変数を変える変更では、同じ変更でその資料も直す。

| 作業・条件 | 読む資料 |
| --- | --- |
| `agents_server`の実装と、共有状態の読み書き、保存先、更新主体、利用関係を変更・調査する | `docs/development/internals.md`「共有状態」 |
| セッション状態ファイルと内部フラグを設計・変更・調査する | `docs/development/internals.md`「セッション状態」 |
| `agents_server`が起動した委譲先が動かない事象（起動失敗、初期化未到達、無応答、結果の欠落）を調べる | `docs/development/internals.md`「委譲先の調査」 |
| 環境変数を新設・変更する、既存の環境変数の名前、用途、参照主体を確かめる | `docs/development/internals.md`「環境変数」 |

## ファイル構成と参照方向

- `agent-toolkit/`: Agent Plugins、Claude Code、Codexが共有するプラグインのroot。
- `agent-basics/`: 成果物の品質のスキルを独立して配るプラグインのroot。
  toolkitからbasicsへの一方向の依存とする。
- `agent-toolkit/skills/`: エージェントへ届ける規範の原本の置き場所。
  入口`agent-toolkit/skills/atk-mode/SKILL.md`にすべての作業に当てはまる原則・方針・用語と場面ごとのスキルの地図を置く。
  場面ごとのスキル（`delegate`、`process-wi`など）の`SKILL.md`に手順を、各スキルの`references/`に形式の定義を、`delegate/roles/`に役割文書を置く。
  メインはSessionStartのhookの案内（OpenCodeは設定の`instructions`の案内）で入口を起動し、委譲先は`agents_server`が`agent-toolkit/skills/delegate/references/subagent.md`から組み立てた起動の本文で受け取る。
  置き場所と各起動区分への配送は`agent-toolkit:atk-mode/references/agent-documents.md`「置き場所と配送」にある。
  振り分けの基準は`agent-basics:agent-document-standards/SKILL.md`「規範追記時の判定」にある。
- 環境変数の接頭辞は、配布物の中で完結するものを`AGENT_TOOLKIT_<PURPOSE>`、個人の環境で完結するものを`DOTFILES_`とする。

参照の方向は「dotfilesリポジトリ → プラグイン」を許す。
`pytools/`は同じリポジトリのagent-toolkitをeditableで導入して解決するため、`_`で始まるサブパッケージもimportしてよい。
プライベートなモジュールを移す・改名するときは、同じ変更で`pytools/`のimportもそろえる。
特定のツール、データ、命名、CI、運用の形態を前提とする内容はプロジェクトの側に置き、固有の要素を同種の別の要素へ置き換えても判定基準、工程の順、終了条件が成り立つ汎用の内容だけを配布物に入れる。
記述の置き場所は、読み込まれる時点と成立に必要な前提から`agent-basics:agent-document-standards/SKILL.md`「置き場所の選定」で決める。

## 配布物としての記述方針

本プラグインはdotfilesのエンドユーザー以外にも配るため、環境で変わりうる設定値やディレクトリ構成などの前提は条件付きで書く。
agent-basicsは分野やプロジェクトの種類も限らずに配る汎用の品質基準であり、dotfilesや姉妹プロジェクトで扱うかどうかで内容の採否を決めない（前提を持つ内容の置き場所は前節の末尾に従う）。

- 本文、docstring、コメントには配布物自身の挙動と仕様だけを書き、個人用のhookとの連携などエンドユーザーの環境の側の固有の設計はプロジェクトの側に置く。
- agent-toolkitに同梱するスキルは、`agent-basics:review-standards`のようにプラグイン名で修飾した完全名で書く（努力目標。同名のスキルとの取り違えを防ぐため）。
  `.claude/skills/`のプロジェクトローカルのスキルは単体のスキル名で書き、サブエージェント名は省略しない完全名で書く。
- 配布物が参照する単一情報源は、dotfiles固有のファイルや配布しないファイルではなく、配布物の中に置く。
  例外として、観測値を根拠とする条文の監査記録は配布物の外の`docs/development/audit-records*.md`に置き、失効の判定だけに使う。
  記録の所在の示し方は`.claude/skills/agent-toolkit-edit/references/documents.md`「エージェント向け文書の技術的条文」に従う。
- 配布物のスキルの本文では、hookの挙動をエンドユーザーが観測できる結果として示し、ハッシュ値の比較や状態フラグの更新などの内部実装は書かない（努力目標。内部実装の変更のたびに配布物の改訂が必要になるのを避けるため）。
  状態フラグとhookの間の連携の内部仕様は、本書「内部仕様の索引」の資料に置く。

## 読込表

編集操作で配送する資料は次の表で宣言する。

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 工程別モデルの初期値とエンジン順（`agent-toolkit/agent_toolkit/_atk/config_settings.py`）を編集する前 | `agent-toolkit:delegate/references/model-settings.md` |

## 運用上の不変条件

`.claude/skills/agent-toolkit-edit/references/operational-invariants.md` の同名節を参照する。

## 確認判断の比較

`.claude/skills/agent-toolkit-eval-sets/references/confirmation-eval-set.md` の同名節を参照する。

## 付帯作業の扱い

`.claude/skills/agent-toolkit-edit/references/documents.md` の同名節を参照する。

## スキルとサブエージェントの編集

`.claude/skills/agent-toolkit-edit/references/documents.md` の同名節を参照する。

## 同期先ドキュメント

`.claude/skills/agent-toolkit-edit/references/documents.md` の同名節を参照する。

## agent-basicsとの責務境界

`.claude/skills/agent-toolkit-edit/references/documents.md` の同名節を参照する。

## エージェント向け文書の技術的条文

`.claude/skills/agent-toolkit-edit/references/documents.md` の同名節を参照する。

## 配布時の採番

`.claude/skills/agent-toolkit-conventions/references/distribution.md` の同名節を参照する。

## 新規CLI公開時の疎通確認

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## worktreeでの編集時の注意

`.claude/skills/agent-toolkit-conventions/references/distribution.md` の同名節を参照する。

## 生成物の同期

`.claude/skills/agent-toolkit-conventions/references/distribution.md` の同名節を参照する。

## marketplace管理

`.claude/skills/agent-toolkit-conventions/references/distribution.md` の同名節を参照する。

### Codex導入後のrootの再確認

`.claude/skills/agent-toolkit-conventions/references/distribution.md` の同名節を参照する。

## 配布の報告

`.claude/skills/agent-toolkit-conventions/references/distribution.md` の同名節を参照する。

## 同期hookの所要

`.claude/skills/agent-toolkit-conventions/references/hooks.md` の同名節を参照する。

## フック実装の配置先（個人フックと配布物）

`.claude/skills/agent-toolkit-conventions/references/hooks.md` の同名節を参照する。

## agents_serverのツール呼び出しを判定するhook

`.claude/skills/agent-toolkit-conventions/references/hooks.md` の同名節を参照する。

## 複数hook共存時の識別子

`.claude/skills/agent-toolkit-conventions/references/hooks.md` の同名節を参照する。

## 遮断と警告の選択

`.claude/skills/agent-toolkit-conventions/references/hooks.md` の同名節を参照する。

## 通知本文の整形

`.claude/skills/agent-toolkit-conventions/references/hooks.md` の同名節を参照する。

## 出力フィールドの使い分け

`.claude/skills/agent-toolkit-conventions/references/hooks.md` の同名節を参照する。

### UserPromptSubmit

`.claude/skills/agent-toolkit-conventions/references/hooks.md` の同名節を参照する。

### 委譲先で配送本文を検証する

`.claude/skills/agent-toolkit-conventions/references/hooks.md` の同名節を参照する。

## atkの実行結果出力

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## agent_toolkitパッケージの配置と層

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## 設定キーとWIのfrontmatterを増やす判断

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## 起動と依存の準備

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## 常駐CLIと自動起動の判定入力

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## MCPサーバー識別子とホスト別ツール名

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## プラグイン内リソースの参照書式

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## 権限設定の配置

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## 構造定数の追随

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## atk serveの静的資産

`.claude/skills/agent-toolkit-edit/references/implementation.md` の同名節を参照する。

## 役割の宣言と接続

`.claude/skills/agent-toolkit-conventions/references/roles.md` の同名節を参照する。

## `<役割名>.parent.md`と`<役割名>.subagent.md`の構成

`.claude/skills/agent-toolkit-conventions/references/roles.md` の同名節を参照する。

## 返却形式の設計

`.claude/skills/agent-toolkit-conventions/references/roles.md` の同名節を参照する。

## agents_serverのfrontmatter

`.claude/skills/agent-toolkit-conventions/references/roles.md` の同名節を参照する。

### 入力の宣言

`.claude/skills/agent-toolkit-conventions/references/roles.md` の同名節を参照する。

### 書込主体の判定

`.claude/skills/agent-toolkit-conventions/references/roles.md` の同名節を参照する。

### 継続の宣言

`.claude/skills/agent-toolkit-conventions/references/roles.md` の同名節を参照する。

## 起動対象と入力の案内

`.claude/skills/agent-toolkit-conventions/references/roles.md` の同名節を参照する。

## レビュー役割の評価

`.claude/skills/agent-toolkit-eval-sets/references/review-eval-set.md` の同名節を参照する。

## 評価の手順

`.claude/skills/agent-toolkit-eval-sets/references/review-eval-set.md` の同名節を参照する。

### 事例の追加

`.claude/skills/agent-toolkit-eval-sets/references/review-eval-set.md` の同名節を参照する。

## 比べる事例の選び方

`.claude/skills/agent-toolkit-eval-sets/references/review-eval-set.md` の同名節を参照する。

## 小さい事例

`.claude/skills/agent-toolkit-eval-sets/references/review-eval-set.md` の同名節を参照する。

## 投入前レビューの評価

`.claude/skills/agent-toolkit-eval-sets/references/review-eval-set.md` の同名節を参照する。

## 評価の報告

`.claude/skills/agent-toolkit-eval-sets/references/review-eval-set.md` の同名節を参照する。
