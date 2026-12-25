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

エージェント向け文書の改訂に共通する基準（既存方針との見比べ、削除・縮小時の消失確認、品質基準の追従など）は`.claude/skills/edit-dotfiles-norms/SKILL.md`が扱う。

## 作業と資料

編集する対象に当たる行の資料を、判断の前に開く。
配布物の文章を直す時は`agent-basics:writing-standards`、変更を見直す時は`agent-basics:review-standards`を使う。

| 対象・工程 | 読む資料 |
| --- | --- |
| hook（実装、登録、判定、通知） | `.claude/skills/agent-toolkit-edit/references/hooks.md`、本書「運用上の不変条件」。判定や登録を変えるなら、hookの名前と働きで`git log -i -E --grep=<語>`を検索し、`docs/development/design-hooks.md`と合わせて、過去の障害を再発させない条件を採否と検証へ対応付ける |
| 新しい仕組み（hook、自動チェック、永続状態、配送の仕組みなど） | `.claude/skills/edit-dotfiles-norms/SKILL.md`「撤去した仕組みとの比較」、本書「運用上の不変条件」 |
| コード（`atk`、`agents_server`、起動・配布処理、依存、MCPの名前、権限、計画の構造、`atk serve`）、設定キー、WIのfrontmatter、新規CLI | `.claude/skills/agent-toolkit-edit/references/implementation.md`、本書「運用上の不変条件」 |
| 役割文書とサブエージェント定義、それらが関わる手順 | `.claude/skills/agent-toolkit-edit/references/roles.md`。コンテキスト境界は`.claude/skills/agent-toolkit-edit/references/agent-documents.md` |
| スキルと文書、機構の変更に伴う文書と生成物の追随、観測に基づく技術的条文と監査記録 | `.claude/skills/agent-toolkit-edit/references/documents.md`。資料への参照、実行例、hook登録の`command`、Codex向けのMCP定義は`.claude/skills/agent-toolkit-edit/references/implementation.md`「プラグイン内リソースの参照書式」。スキルの設定値は`agent-basics:agent-document-standards/references/agent-skills.md` |
| WI処理の工程を担うスキルと役割文書、`atk wi`、`_atk/run_skill.py`、`_atk/orchestrator.py` | `docs/development/design-process-loop.md`「要求の登録から公開・振り返りまで」。ユーザーの判断・操作・観測結果が変わる時は`docs/guide/`の対応する節も読む |
| process-loop（`atk wi process-loop`） | `docs/development/design-process-loop.md`「判断とコードの分担」に照らし、オーケストレーターの判断をコードへ置き換える局所修正を避ける。ユーザーの決定は`docs/development/concepts-process-loop.md` |
| `.ps1`・`.ps1.tmpl`・`.psm1`・`.psd1` | `agent-basics:coding-standards/references/powershell.md` |
| 採番、生成物の同期、導入後の版の確認と報告、作業ツリーの配布物の挙動の確認、hookが新たに操作を止めた時 | `.claude/skills/agent-toolkit-edit/references/distribution.md` |
| レビュー担当への指示・モデルの割り当て、評価の事例と合成素材 | `.claude/skills/agent-toolkit-edit/references/review-eval-set.md` |
| 確認要否を定める条文、発話を別の担当に調べさせる手順（`atk-mode`「発話を受けた最初の応答」、`agent-toolkit:delegate/references/neutral-investigation.md`） | `.claude/skills/agent-toolkit-edit/references/confirmation-eval-set.md` |
| 週次の指示の削減の試行（`review-session`の`ablation`） | `.claude/skills/agent-toolkit-edit/references/ablation.md` |

`agents_server`の共有状態、セッション状態と内部フラグ、環境変数の仕様はコードから読む。
場所は`agent-toolkit/agent_toolkit/_agents_server/`、`_common/session_state.py`、statuslineの`rust/claude-statusline/src/agents_server/`である。
private-notesの解決は`_common/private_notes.py`、委譲先の印と委譲元の識別子は`_common/delegated_session.py`にある。
起動した委譲先が動かない時（起動失敗、無応答、結果の欠落）は、`docs/development/operations-agents-server.md`の手順で調べる。

## ファイル構成と参照方向

- `agent-toolkit/`: Agent Plugins、Claude Code、Codexが共有するプラグインのroot。
- `agent-basics/`: 成果物の品質のスキルを独立して配るプラグインのroot。
  単体配布を壊さないためtoolkitからbasicsへの一方向の依存とし、basicsからtoolkitへは依存させない。
- `agent-toolkit/skills/`: エージェントへ届ける規範を編集する場所。
  最初に読むスキル`agent-toolkit/skills/atk-mode/SKILL.md`にすべての作業に当てはまる原則・方針・用語を置く。
  場面ごとのスキル（`delegate`、`process-wi`など）の`SKILL.md`に起動時の判断基準と手順を、各スキルの`references/`に条件付きの細則と形式定義を、`delegate/roles/`に役割文書を置く。
  メインはSessionStartのhookの案内（OpenCodeは設定の`instructions`の案内）で`atk-mode`を起動する。
  委譲先は`agents_server`が`agent-toolkit/skills/delegate/references/subagent.md`から組み立てた起動の本文で受け取る。
  置き場所と各起動区分への配送は`.claude/skills/agent-toolkit-edit/references/agent-documents.md`「置き場所と配送」にある。
  振り分けの基準は`agent-basics:agent-document-standards/SKILL.md`「規範追記時の判定」にある。
- 環境変数の接頭辞は、配布物の中で完結するものを`AGENT_TOOLKIT_<PURPOSE>`、個人の環境で完結するものを`DOTFILES_`とする。

配布物単体で参照を解決できなくなるのを防ぐため、参照の方向はdotfilesリポジトリからプラグインへの一方向だけを許し、プラグインからリポジトリ固有ファイルへは参照させない。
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
| 工程別モデルの初期値とエンジン順（`agent-toolkit/agent_toolkit/_atk/config_settings.py`）を編集する前 | `agent-toolkit:delegate/SKILL.md`「工程別モデル設定」 |

## 運用上の不変条件

`_agents_server`、`_hooks`、`_atk`、起動・配布処理を変えるときは、機構やチェックを足す前に不要な処理・重複・負荷を削る案を比べる。
次の条件を設計と実装で守る（実装とテストの所在は末尾の表で確かめる）。

- **配布物と世代管理**:
  - 配布物の汚染や複製退行を防ぐため、キャッシュ・一時物・可変状態は配布root外へ置く。
    例外では配布物の一致確認と複製の両方から除き、生成・更新・欠落による再接続と一致確認の退行をテストで確かめる。
  - 起動遅延を防ぐため`initialize`とツール発見はサービスの準備待ちから分け、実行用Managerや余分な所有の記録を作らず即答する。
  - stdoutのパイプが閉塞してもSIGTERMで終了コードを保って終了し、残留プロセスを防ぐため発見用の子を回収する。
  - 担当交代後も前任の子を交代記録から引き継ぎ、再試行による上書きや破損記録は無視して続ける。
  - 外部同期の失敗は隔離し、ローカル移行・MCP起動・通常操作を止めずに続ける。
- **遮断と認可**:
  - 遮断を置く範囲と警告の繰り返し方は、`agent-basics:agent-hook-design/SKILL.md`「遮断と警告の選択」に従う。
    ホストや呼び出し方の違いで補助の観測記録（読取記録など）が欠けた場合は遮断せず、警告か許可で続ける。
  - 権限の判定は操作を受理する主体（実行基盤、サービス、ホスト）が持ち続ける。
  - 取り消しの難しい外部操作に必要な認可を確かめられないときは無認可実行を防ぐためその操作だけを見送り、安全な代替作業は続ける（観測記録の欠損とは別扱い）。
  - 遮断を変えるときは統合hookの一覧と不変条件のテストをそろえ、妥当性と解消手段を検収する。
  - 待機渋滞を防ぐため短い静的チェックは重い共有待機枠の外で行う。
- **性能・常駐・回収**:
  - hook起動遅延を防ぐため高頻度hookの通常パスは重い依存（設定移行・WI・ネットワークを含む）を遅延importし、読込予算と非読込制約を守る。
  - 常駐状態・通知は全件走査や再計算を避け、差分と変更時・周期確認を分ける。
  - ランチャーは使い捨てキャッシュでなく専用キャッシュを再利用し、常駐はアイドル終了を備え、常駐不要な操作はCLIにする。
  - 資源リークを防ぐため一時領域・worktree・キャッシュ・複製・状態を変えるなら保存先・保持上限・回収主体を同時に決め、所有終了や更新後の自動回収へ接続する（調査用ログとプローブは通常パスから撤去する）。
  - コンテキスト浪費を防ぐため、通知本文は出力上限と共通`output_budget`を通し、機械向けの`atk`出力は次の判断に使う行だけを出す。

| 関心 | 実装・テストの所在 |
| --- | --- |
| 配布rootの一致確認と複製 | `service_distribution`、`agents_server`の配布物複製 |
| 遮断条件 | 統合hook `pretooluse` の一覧、`agent-toolkit/agent_toolkit/_hooks/block_hooks_invariant_test.py` |
| 通常パスの読込予算 | `agent-toolkit/agent_toolkit/hook_budget_test.py` |
| 所有終了・更新後の回収 | `managed_temp/sweep.py`、`update`のprune |
| 出力上限の監視 | `output_budget`、`agent-toolkit/agent_toolkit/_hooks/output_budget_test.py` |
