---
name: agent-toolkit-edit
user-invocable: false
description: >
  `agent-toolkit/`・`agent-basics/`配下のプラグイン（入口`atk-mode`と手順書を含むスキル・サブエージェント・フックスクリプト・marketplace記述）、
  `.claude-plugin/marketplace.json`を編集するときに使う。
  配布時の採番・生成物同期・marketplace管理・worktree検証、hookと役割文書の規約、パッケージ実装と権限設定、内部仕様の索引、
  レビュー担当の指示・モデル変更時の評価セット比較、評価の事例・合成素材の追加、確認判断の比較を含む。
---

# agent-toolkit（Agent Plugins・Claude Code・Codex・Antigravity）

守る結果: 配布するプラグインの生成物・配布・hook・役割・性能の規約を保ち、配布先のユーザー環境へ検証済みのプラグインを壊さずに届ける。

エージェント向け文書の改訂に共通する基準（既存方針との照合、削除・縮小時の消失確認、品質基準の追従など）は`.claude/skills/edit-dotfiles-norms/SKILL.md`が扱う。

## 作業と資料

編集する対象と今の工程に当たる行を選び、各判断の前に該当資料を1件ずつ開く（既読の節は再利用し、「読込表」も併せて使う）。

| 作業・条件 | 読む資料 |
| --- | --- |
| 配布物のコード、文書、コメントを編集・改訂する | スキル`agent-basics:writing-standards`と`agent-basics:review-standards`を起動する |
| 配布時の採番、生成物の同期、導入後の版の確認、報告のいずれかを行う | `.claude/skills/agent-toolkit-edit/references/distribution.md` の該当する手順と配布経路 |
| 作業ツリーで改訂した配布物の挙動を確かめる、hookが新たに操作を止めた | `.claude/skills/agent-toolkit-edit/references/distribution.md`「worktreeでの編集時の注意」 |
| 新しいCLI、コマンド、ラッパースクリプトを公開する計画を起草する | `.claude/skills/agent-toolkit-edit/references/implementation.md`「新規CLI公開時の疎通確認」 |
| hookの実装・登録・判定・通知・出力を新設・変更する | `.claude/skills/agent-toolkit-edit/references/hooks.md` の該当する節と本書「運用上の不変条件」 |
| 既存のhookの実装、登録、判定を変える計画の採否を決める（実装だけの改修を含む） | 変更するhookの名前と働きを表す語で`git log -i -E --grep=<語>`を検索して同じ原因条件の障害を記したcommit本文を読み、`docs/development/design.md`の索引から選ぶhookの設計記録の該当節を読んで守る条件を採否と検証へ対応付ける |
| hook、自動チェック、永続状態、配送経路など新しい仕組みを足す計画を起草する、その変更を実行レビューする | `.claude/skills/edit-dotfiles-norms/SKILL.md`、本書「運用上の不変条件」 |
| `atk`のサブコマンドや出力を新設・変更する、またはtoolkitのコード、起動・配布処理・依存、MCPの名前、権限、計画の構造、`atk serve`の共有資産を設計・編集する | `.claude/skills/agent-toolkit-edit/references/implementation.md` の配置と層、出力など対象の節、本書「運用上の不変条件」 |
| 設定キーやWIのfrontmatter項目を加える変更を計画・実行レビューする | `.claude/skills/agent-toolkit-edit/references/implementation.md`「設定キーとWIのfrontmatterを増やす判断」 |
| サブエージェント定義と役割文書（`<役割名>.parent.md`、`<役割名>.subagent.md`）か、それらが関わる手順を作る・改める | `.claude/skills/agent-toolkit-edit/references/roles.md` の宣言・接続と入出力の契約。コンテキスト境界の判断は`agent-toolkit:atk-mode/references/agent-documents.md` |
| 配布するプラグインの文書、スキル、役割の契約を編集する、機構や外部インターフェースの変更に伴う文書と生成物の追随先を確定する、観測に基づく技術的条文と監査記録を扱う | `.claude/skills/agent-toolkit-edit/references/documents.md` の付帯作業と対象の節 |
| 読込表の行を書く・直す | `agent-basics:agent-document-standards/SKILL.md`「読込表」 |
| 文書や役割の本文・読込表に実行例、説明用のパス、別プラグインの資料への参照を書く、hook登録の`command`を編集する、MCP定義をCodex向けに変換する | `.claude/skills/agent-toolkit-edit/references/implementation.md`「プラグイン内リソースの参照書式」 |
| WI処理の工程や運用を担うスキル、`agent-toolkit/skills/delegate/roles/`の`<役割名>.subagent.md`、`atk wi`の実装、`agent-toolkit/agent_toolkit/_atk/run_skill.py`、`agent-toolkit/agent_toolkit/_atk/orchestrator.py`を編集する | `agent-toolkit:atk-mode/references/workflow-overview.md`を読む。ユーザーの判断、操作、観測結果が変わるときだけ対応する`docs/guide/`の節も読む |
| process-loop（`atk wi process-loop`）を変える | `docs/development/design-process-loop-llm-orchestrator.md`「判断とコードの分担」に照らし、オーケストレーターの判断をコードへ置き換える局所修正を避ける。ユーザーが決めた目的と制約は`docs/development/concepts-process-loop.md` |
| スキル（`SKILL.md`、`references/`）を新設・編集する | `agent-basics:agent-document-standards/references/agent-skills.md` |
| `.ps1`、`.ps1.tmpl`、`.psm1`、`.psd1`を編集する | `agent-basics:coding-standards/references/powershell.md` |
| レビュー担当への指示かモデルの割り当てを変える、レビュー評価の事例・合成素材を足す・直す | `.claude/skills/agent-toolkit-edit/references/review-eval-set.md` の事例対応と評価の手順 |
| 週次の指示の削減の試行（`review-session`の`ablation`）を行う | `.claude/skills/agent-toolkit-edit/references/ablation.md` |
| 確認要否を定める条文を変える | `.claude/skills/agent-toolkit-edit/references/confirmation-eval-set.md` の対象条文、課題と比較手順 |

## 内部仕様の索引

`agents_server`の共有状態、hookが共有するセッション状態、環境変数はコードから読む。
委譲先の調査の手順だけは`docs/development/`にある。

| 作業・条件 | 読む所 |
| --- | --- |
| `agents_server`の実装と、共有状態の読み書き、保存先、更新主体、利用関係を変更・調査する | `agent-toolkit/agent_toolkit/agents_server_mcp.py`と`agent-toolkit/agent_toolkit/_agents_server/`。statuslineは`rust/claude-statusline/src/agents_server.rs`と`rust/claude-statusline/src/agents_server/` |
| セッション状態ファイルと内部フラグを設計・変更・調査する | `agent-toolkit/agent_toolkit/_common/session_state.py`と、フラグを読み書きする`agent-toolkit/agent_toolkit/_hooks/`の各モジュール |
| `agents_server`が起動した委譲先が動かない事象（起動失敗、初期化未到達、無応答、結果の欠落）を調べる | `docs/development/operations-agents-server.md`の手順 |
| 環境変数を新設・変更する、既存の環境変数の名前、用途、参照主体を確かめる | `agent-toolkit/agent_toolkit/`を変数名で検索する。private-notesの解決は`_common/private_notes.py`、委譲先の印と委譲元の識別子は`_common/delegated_session.py` |

## ファイル構成と参照方向

- `agent-toolkit/`: Agent Plugins、Claude Code、Codexが共有するプラグインのroot。
- `agent-basics/`: 成果物の品質のスキルを独立して配るプラグインのroot。
  単体配布を壊さないためtoolkitからbasicsへの一方向の依存とし、basicsからtoolkitへは依存させない。
- `agent-toolkit/skills/`: エージェントへ届ける規範の原本の置き場所。
  入口`agent-toolkit/skills/atk-mode/SKILL.md`にすべての作業に当てはまる原則・方針・用語と場面ごとのスキルの地図を置く。
  場面ごとのスキル（`delegate`、`process-wi`など）の`SKILL.md`に起動時の判断基準と手順を、各スキルの`references/`に条件付きの細則と形式定義を、`delegate/roles/`に役割文書を置く。
  メインはSessionStartのhookの案内（OpenCodeは設定の`instructions`の案内）で入口を起動し、委譲先は`agents_server`が`agent-toolkit/skills/delegate/references/subagent.md`から組み立てた起動の本文で受け取る。
  置き場所と各起動区分への配送は`agent-toolkit:atk-mode/references/agent-documents.md`「置き場所と配送」、振り分けの基準は`agent-basics:agent-document-standards/SKILL.md`「規範追記時の判定」にある。
- 環境変数の接頭辞は、配布物の中で完結するものを`AGENT_TOOLKIT_<PURPOSE>`、個人の環境で完結するものを`DOTFILES_`とする。

配布物単体での解決破綻を防ぐため、参照の方向はdotfilesリポジトリからプラグインへの一方向だけを許し、プラグインからリポジトリ固有ファイルへは参照させない。
`pytools/`は同じリポジトリのagent-toolkitをeditableで導入して解決するため、`_`で始まるサブパッケージもimportしてよく、プライベートなモジュールを移す・改名するときは同じ変更で`pytools/`のimportもそろえる。
特定のツール、データ、命名、CI、運用の形態を前提とする内容はプロジェクトの側に置き、固有の要素を同種の別の要素へ置き換えても判定基準、工程の順、終了条件が成り立つ汎用の内容だけを配布物に入れる。
記述の置き場所は、読み込まれる時点と成立に必要な前提から`agent-basics:agent-document-standards/SKILL.md`「置き場所の選定」で決める。

## 配布物としての記述方針

本プラグインはdotfilesのエンドユーザー以外にも配るため、環境で変わりうる設定値やディレクトリ構成などの前提は条件付きで書く。
agent-basicsは分野やプロジェクトの種類も限らずに配る汎用の品質基準であり、汎用性を損なわないためdotfilesや姉妹プロジェクトで扱うかどうかで内容の採否を決めない（前提を持つ内容の置き場所は前節の末尾に従う）。

- 本文、docstring、コメントには配布物自身の挙動と仕様だけを書き、個人用のhookとの連携などエンドユーザーの環境の側の固有の設計はプロジェクトの側に置く。
- agent-toolkitに同梱するスキルは、`agent-basics:review-standards`のようにプラグイン名で修飾した完全名で書く（努力目標。同名のスキルとの取り違えを防ぐため）。
  `.claude/skills/`のプロジェクトローカルのスキルは単体のスキル名で書き、サブエージェント名は省略しない完全名で書く。
- 単体配布先でのリンク切れを防ぐため、配布物が参照する単一情報源はdotfiles固有のファイルや配布しないファイルではなく配布物の中に置く。
  例外として、観測値を根拠とする条文の監査記録は配布物の外の`docs/development/audit-records*.md`に置き、失効の判定だけに使う。
  示し方は`.claude/skills/agent-toolkit-edit/references/documents.md`「エージェント向け文書の技術的条文」に従う。
- 配布物のスキルの本文では、hookの挙動をエンドユーザーが観測できる結果として示す。
  内部実装変更のたびに配布物改訂が要る事態を防ぐため、ハッシュ値比較や状態フラグ更新などの内部実装は書かない（努力目標）。

## 読込表

編集操作で配送する資料は次の表で宣言する。

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 工程別モデルの初期値とエンジン順（`agent-toolkit/agent_toolkit/_atk/config_settings.py`）を編集する前 | `agent-toolkit:delegate/references/model-settings.md` |

## 運用上の不変条件

`_agents_server`、`_hooks`、`_atk`、起動・配布処理を変えるときは、機構や検査を足す前に不要な処理・重複・負荷を削る案を比べる。
次の条件を設計と実装で守る（実装と検査の所在は末尾の表で確かめる）。

- **配布物と世代管理**:
  - 配布物の汚染や複製退行を防ぐため、キャッシュ・一時物・可変状態は配布root外へ置く。
    例外では配布物の照合と複製の両方から除き、生成・更新・欠落による再接続と照合の退行を検査する。
  - 起動遅延を防ぐため`initialize`とツール発見はサービスの準備待ちから分け、実行用Managerや余分なリースを作らず即答する。
  - 退役世代の誤復帰を防ぐため再接続では旧世代を起こさず、新世代の受付を保つ。
  - stdoutのパイプが閉塞してもSIGTERMで終了コードを保って終了し、残留プロセスを防ぐため発見用の子を回収する。
  - 担当交代後も前任の子を交代記録から引き継ぎ、再試行による上書きや破損記録は無視して続ける。
  - 外部同期の失敗は隔離し、ローカル移行・MCP起動・通常操作を止めずに続ける。
- **遮断と認可**:
  - 誤遮断による進行停止を防ぐため、遮断は実害のある安全・認可・整合性・公開契約の境界に限定する。
    ホストや経路の違いで補助の観測記録（読取記録など）が欠けた場合は遮断せず、警告か許可で続ける。
  - 権限の判定は操作を受理する主体（実行基盤、サービス、ホスト）が持ち続ける。
  - 取り消しの難しい外部操作に必要な認可を確かめられないときは無認可実行を防ぐためその操作だけを見送り、安全な代替作業は続ける（観測記録の欠損とは別扱い）。
  - 遮断を変えるときは統合hookの一覧と不変条件のテストをそろえ、妥当性と解消手段を検収する。
  - 待機渋滞を防ぐため短い静的検査は重い共有待機枠の外で行う。
- **性能・常駐・回収**:
  - hook起動遅延を防ぐため高頻度hookの通常パスは重い依存（設定移行・WI・ネットワークを含む）を遅延importし、読込予算と非読込制約を守る。
  - 常駐状態・通知は全件走査や再計算を避け、差分と変更時・周期確認を分ける。
  - ランチャーは使い捨てキャッシュでなく専用キャッシュを再利用し、常駐はアイドル終了を備え、常駐不要な操作はCLIにする。
  - 資源リークを防ぐため一時領域・worktree・キャッシュ・複製・状態を変えるなら保存先・保持上限・回収主体を同時に決め、所有終了や更新後の自動回収へ接続する（調査用ログとプローブは通常パスから撤去する）。
  - コンテキスト浪費を防ぐためhookの通常案内は初回か状態変化時だけに限定して同じ本文を反復せず、通知本文は出力上限と共通`output_budget`を通し、機械向けの`atk`出力は次の判断に使う行だけを出す。

| 関心 | 実装・検査の所在 |
| --- | --- |
| 配布rootの照合と複製 | `service_distribution`、`agents_server`の配布物複製 |
| 遮断条件 | 統合hook `pretooluse` の一覧、`agent-toolkit/agent_toolkit/_hooks/block_hooks_invariant_test.py` |
| 通常パスの読込予算 | `agent-toolkit/agent_toolkit/hook_budget_test.py` |
| 所有終了・更新後の回収 | `managed_temp/sweep.py`、`update`のprune |
| 出力上限の監視 | `output_budget`、`agent-toolkit/agent_toolkit/_hooks/output_budget_test.py` |
