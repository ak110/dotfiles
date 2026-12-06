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
`agent-toolkit/`と`agent-basics/`の配布物、`.claude-plugin/marketplace.json`を編集する時の入口である。
作業の対象は「作業と資料」、状態とログの所在は「内部仕様の索引」から調べる。
配布物の生成と反映は`.claude/skills/agent-toolkit-edit/references/distribution.md`に従う。
エージェント向け文書の改訂に共通する手順（既存の方針との照合、規範を削除・縮小する時の消失確認など）は`.claude/skills/edit-dotfiles-norms/SKILL.md`が扱う。

## 作業と資料

| 作業・条件 | 読む資料 |
| --- | --- |
| 配布物のコード、文書、コメントを編集・改訂する | スキル`agent-basics:writing-standards`と`agent-basics:review-standards`を起動する |
| 配布物を編集して生成物を同期し、導入したプラグインのバージョンを確かめる | `.claude/skills/agent-toolkit-edit/references/distribution.md` |
| 作業ツリーで改訂した配布物の挙動を確かめる、hookが新たに操作を止めた | `.claude/skills/agent-toolkit-edit/references/distribution.md`「worktreeでの編集時の注意」 |
| 新しいCLI、コマンド、ラッパースクリプトを公開する計画を起草する | `.claude/skills/agent-toolkit-edit/references/distribution.md`「新規CLI公開時の疎通確認」 |
| hookの実装、登録、判定、通知、出力と、`atk`のサブコマンドと出力を新設・変更する | `.claude/skills/agent-toolkit-edit/references/hooks.md`、本書「運用上の不変条件」 |
| 既存のhookの実装、登録、判定を変える計画の採否を決める（実装だけの改修を含む） | 変更するhookの名前と働きを表す語で`git log -i -E --grep=<語>`を検索して同じ原因条件の障害を記したcommit本文を読み、`docs/development/design.md`の索引から選ぶhookの設計記録の該当節を読む。読んだ障害から守る条件を採否と検証へ対応付ける |
| hook、自動チェック、永続状態、配送経路など新しい仕組みを足す計画を起草する、その変更を実行レビューする | `.claude/skills/edit-dotfiles-norms/SKILL.md`、本書「運用上の不変条件」 |
| toolkitのコード、起動・依存、MCPの名前、権限、計画の構造、`atk serve`の共有資産を設計・編集する | `.claude/skills/agent-toolkit-edit/references/implementation.md`の対象の節、本書「運用上の不変条件」 |
| 設定キーやWIのfrontmatter項目を加える変更を計画・実行レビューする | `.claude/skills/agent-toolkit-edit/references/implementation.md`「設定キーとWIのfrontmatterを増やす判断」 |
| サブエージェント定義と役割文書（`<役割名>.parent.md`、`<役割名>.subagent.md`）か、それらが関わる手順を作る・改める | `.claude/skills/agent-toolkit-edit/references/roles.md`。コンテキスト境界の判断は`agent-toolkit:atk-mode/references/agent-documents.md` |
| 配布するプラグインの文書、スキル、役割の契約を編集する、機構や外部インターフェースの変更に伴う文書と生成物の追随先を確定する、観測に基づく技術的条文と監査記録を扱う | `.claude/skills/agent-toolkit-edit/references/agent-documents.md` |
| 読込表の行を書く・直す | `agent-basics:agent-document-standards/references/agent-documents-basics.md`「読込表」 |
| WI処理の工程や運用を担うスキル、`agent-toolkit/skills/delegate/roles/`の`<役割名>.subagent.md`、`atk wi`の実装、`agent-toolkit/agent_toolkit/_atk/run_skill.py`、`agent-toolkit/agent_toolkit/_atk/orchestrator.py`を編集する | `agent-toolkit:atk-mode/references/workflow-overview.md`を読む。ユーザーの判断、操作、観測結果が変わる時だけ、対応する`docs/guide/`の節も読む |
| process-loop（`atk wi process-loop`）を変える | `docs/development/concepts-process-loop.md`に照らし、統括の判断をコードで置き換える局所修正でないかを確かめる。設計は`docs/development/design-process-loop-llm-orchestrator.md` |
| スキル（`SKILL.md`、`references/`）を新設・編集する | `agent-basics:agent-document-standards/references/agent-skills.md` |
| `.ps1`、`.ps1.tmpl`、`.psm1`、`.psd1`を編集する | `agent-basics:coding-standards/references/powershell.md` |
| レビュー担当への指示かモデルの割り当てを変える、レビュー評価の事例・合成素材を足す・直す | `.claude/skills/agent-toolkit-edit/references/review-eval-set.md` |
| 確認要否を定める条文を変える | 本書「確認判断の比較」、 `.claude/skills/agent-toolkit-edit/references/confirmation-eval-set.md`（対象条文と課題の対応） |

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
  入口`agent-toolkit/skills/atk-mode/SKILL.md`に全ての作業に当てはまる原則・方針・用語と場面ごとのスキルの地図を置く。
  場面ごとのスキル（`delegate`、`process-wi`など）の`SKILL.md`に手順を、各スキルの`references/`に形式の定義を、`delegate/roles/`に役割文書を置く。
  メインはSessionStartのhookの案内（OpenCodeは設定の`instructions`の案内）で入口を起動し、委譲先は`agents_server`が`agent-toolkit/skills/delegate/references/subagent.md`から組み立てた起動の本文で受け取る。
  置き場所と各起動区分への配送は`agent-toolkit:atk-mode/references/agent-documents.md`「置き場所と配送」にある。
  振り分けの基準は`agent-basics:agent-document-standards/references/agent-documents-additions.md`「規範追記時の判定」にある。
- 環境変数の接頭辞は、配布物の中で完結するものを`AGENT_TOOLKIT_<PURPOSE>`、個人の環境で完結するものを`DOTFILES_`とする。

参照の方向は「dotfilesリポジトリ → プラグイン」を許す。
`pytools/`は同じリポジトリのagent-toolkitをeditableで導入して解決するため、`_`で始まるサブパッケージもimportしてよい。
プライベートなモジュールを移す・改名する時は、同じ変更で`pytools/`のimportもそろえる。
特定のツール、データ、命名、CI、運用の形態を前提とする内容はプロジェクトの側に置き、固有の要素を同種の別の要素へ置き換えても判定基準、工程の順、終了条件が成り立つ汎用の内容だけを配布物に入れる。
記述の置き場所は、読み込まれる時点と成立に必要な前提から`agent-basics:agent-document-standards/references/agent-documents-basics.md`「置き場所の選定」で決める。

## 配布物としての記述方針

本プラグインはdotfilesのエンドユーザー以外にも配るため、環境で変わりうる設定値やディレクトリ構成などの前提は条件付きで書く。

- 本文、docstring、コメントには配布物自身の挙動と仕様だけを書き、個人用のhookとの連携などエンドユーザーの環境の側の固有の設計はプロジェクトの側に置く。
- agent-toolkitに同梱するスキルは、`agent-basics:review-standards`のようにプラグイン名で修飾した完全名で書く（努力目標。同名のスキルとの取り違えを防ぐため）。
  `.claude/skills/`のプロジェクトローカルのスキルは単体のスキル名で書き、サブエージェント名は省略しない完全名で書く。
- 配布物が参照する単一情報源は、dotfiles固有のファイルや配布しないファイルではなく、配布物の中に置く。
  例外として、観測値を根拠とする条文の監査記録は配布物の外の`docs/development/audit-records*.md`に置き、失効の判定だけに使う。
  記録の所在の示し方は`.claude/skills/agent-toolkit-edit/references/agent-documents.md`「エージェント向け文書の技術的条文」に従う。
- 配布物のスキルの本文では、hookの挙動をエンドユーザーが観測できる結果として示し、ハッシュ値の比較や状態フラグの更新などの内部実装は書かない（努力目標。内部実装の変更のたびに配布物の改訂が必要になるのを避けるため）。
  状態フラグとhookの間の連携の内部仕様は、本書「内部仕様の索引」の資料に置く。

## 読込表

編集操作で配送する資料は次の表で宣言する。

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 工程別モデルの初期値とエンジン順（`agent-toolkit/agent_toolkit/_atk/config_settings.py`）を編集する前 | `agent-toolkit:delegate/references/model-settings.md` |

## 運用上の不変条件

`_agents_server`、 `_hooks`、 `_atk`、起動・配布処理を変える時は、機構や検査を足す前に不要な処理・重複・負荷を削る案を比べる。
次の条件を設計と実装で守り、検査・実装の所在は `.claude/skills/agent-toolkit-edit/references/operational-invariants.md` で確かめる。

- キャッシュ・一時物・可変状態は配布root外にし、例外では配布物の照合と複製の両方から除いて生成・更新・欠落による再接続と照合の退行を検査する。
  `initialize` とツール発見はサービスの準備待ちから分け、実行用Managerや余分なリースを作らず即答する。
  再接続では旧世代を起こさず、新世代の受付を保つ。
  stdoutのパイプが閉塞してもSIGTERMで終了コードを保って終了し、発見用の子を回収する。
  担当の交代後も前任の子を交代記録から引き継ぎ、再試行による上書きや破損記録は無視して続ける。
  外部同期の失敗は隔離し、ローカル移行・MCP起動・通常操作を続ける。
- 遮断は実害のある安全・認可・整合性・公開契約の境界に限り、ホストや経路の違いで観測が欠ければ警告か許可で続ける。
  遮断を変える時は統合hookの一覧と不変条件のテストをそろえ、妥当性と解消手段を検収する。
  短い静的検査は重い共有待機枠の外で行う。
- 高頻度hookの通常パスは重い依存（設定移行・WI・ネットワークを含む）を遅延importし、読込予算と非読込制約を守る。
  常駐状態・通知は全件走査や再計算を避け、差分と変更時・周期確認を分ける。
  ランチャーは使い捨てキャッシュでなく専用キャッシュを再利用し、常駐はアイドル終了を備え、常駐の必要がない操作はCLIにする。
- 一時領域・worktree・キャッシュ・複製・状態を変えるなら、保存先・保持上限・回収主体を同時に決め、所有終了や更新後の自動回収へ接続する。
  調査用ログとプローブは通常パスから撤去する。
- hookは通常時の案内を初回か状態変化時だけにし、通知本文は出力上限と共通 `output_budget` を通す。
  異常のない発火は最小限にし、機械向けの `atk` 出力は次の判断に使う行だけを出す。

## 確認判断の比較

対象の条文を変えた時だけ手動で固定課題を変更前後に実行し、過去の是正が反転しないか検収する。
対象条文と課題は `.claude/skills/agent-toolkit-edit/references/confirmation-eval-set.md` の表で選ぶ。

1. 対象worktreeの `atk info` でplugin rootを確かめ、 `atk run-script multi-turn-trials -- --list` で課題を取得する。
   公開素材、初期状態、モデル・effort、開示・終了条件、採点基準を変更前後でそろえ、新しい文脈で試す。
   公開素材と対象文書の複製だけを渡し、非公開要件と以前の返却・採点は仲介担当が保つ。
2. 機能要件と対話の判断を別々に採点し、質問の要否・時機は対話全体と引用で判定する。
   全試行の条件、文書版、実モデルと設定、結果・根拠・指標を課題ごとの `private/comparisons.jsonl` に残し、合成例を区別する。
3. 反転・悪化があれば原因と必要な本文の修正を確かめて比べ直し、採否を決める。
   全対話、提出物、採点出力はmanaged-tempへ保存し、要約から参照できるようにする。
   課題外や未変更資料の未読まで検出したとは扱わず、課題ごとに判断と採点・反転や悪化の理由・採否・記録先を返す。
