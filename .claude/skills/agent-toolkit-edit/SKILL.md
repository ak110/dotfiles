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

| 作業・条件 | 読む資料 |
| --- | --- |
| 配布物のコード、文書、コメントを編集・改訂する | スキル`agent-basics:writing-standards`と`agent-basics:review-standards`を起動する |
| 配布物を編集して生成物を同期し、導入したプラグインのバージョンを確かめる | 本書「生成物の同期」「marketplace管理」。配布経路の事実は `.claude/skills/agent-toolkit-edit/references/distribution.md` |
| 作業ツリーで改訂した配布物の挙動を確かめる、hookが新たに操作を止めた | 本書「worktreeでの編集時の注意」 |
| 新しいCLI、コマンド、ラッパースクリプトを公開する計画を起草する | 本書「新規CLI公開時の疎通確認」 |
| hookの実装、登録、判定、通知、出力と、`atk`のサブコマンドと出力を新設・変更する | 本書「同期hookの所要」以降の対象の節と「運用上の不変条件」 |
| 既存のhookの実装、登録、判定を変える計画の採否を決める（実装だけの改修を含む） | 変更するhookの名前と働きを表す語で`git log -i -E --grep=<語>`を検索して同じ原因条件の障害を記したcommit本文を読み、`docs/development/design.md`の索引から選ぶhookの設計記録の該当節を読む。読んだ障害から守る条件を採否と検証へ対応付ける |
| hook、自動チェック、永続状態、配送経路など新しい仕組みを足す計画を起草する、その変更を実行レビューする | `.claude/skills/edit-dotfiles-norms/SKILL.md`、本書「運用上の不変条件」 |
| toolkitのコード、起動・依存、MCPの名前、権限、計画の構造、`atk serve`の共有資産を設計・編集する | 本書「agent_toolkitパッケージの配置と層」以降の対象の節、本書「運用上の不変条件」 |
| 設定キーやWIのfrontmatter項目を加える変更を計画・実行レビューする | 本書「設定キーとWIのfrontmatterを増やす判断」 |
| サブエージェント定義と役割文書（`<役割名>.parent.md`、`<役割名>.subagent.md`）か、それらが関わる手順を作る・改める | 本書「役割の宣言と接続」。コンテキスト境界の判断は`agent-toolkit:atk-mode/references/agent-documents.md` |
| 配布するプラグインの文書、スキル、役割の契約を編集する、機構や外部インターフェースの変更に伴う文書と生成物の追随先を確定する、観測に基づく技術的条文と監査記録を扱う | 本書「付帯作業の扱い」以降の対象の節 |
| 読込表の行を書く・直す | `agent-basics:agent-document-standards/SKILL.md`「読込表」 |
| WI処理の工程や運用を担うスキル、`agent-toolkit/skills/delegate/roles/`の`<役割名>.subagent.md`、`atk wi`の実装、`agent-toolkit/agent_toolkit/_atk/run_skill.py`、`agent-toolkit/agent_toolkit/_atk/orchestrator.py`を編集する | `agent-toolkit:atk-mode/references/workflow-overview.md`を読む。ユーザーの判断、操作、観測結果が変わるときだけ、対応する`docs/guide/`の節も読む |
| process-loop（`atk wi process-loop`）を変える | `docs/development/design-process-loop-llm-orchestrator.md`「判断とコードの分担」に照らし、オーケストレーターの判断をコードへ置き換える局所修正を避ける。ユーザーが決めた目的と制約は`docs/development/concepts-process-loop.md` |
| スキル（`SKILL.md`、`references/`）を新設・編集する | `agent-basics:agent-document-standards/references/agent-skills.md` |
| `.ps1`、`.ps1.tmpl`、`.psm1`、`.psd1`を編集する | `agent-basics:coding-standards/references/powershell.md` |
| レビュー担当への指示かモデルの割り当てを変える、レビュー評価の事例・合成素材を足す・直す | 本書「レビュー役割の評価」、 `.claude/skills/agent-toolkit-edit/references/review-eval-set.md`（課題の対応） |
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
  記録の所在の示し方は本書「エージェント向け文書の技術的条文」に従う。
- 配布物のスキルの本文では、hookの挙動をエンドユーザーが観測できる結果として示し、ハッシュ値の比較や状態フラグの更新などの内部実装は書かない（努力目標。内部実装の変更のたびに配布物の改訂が必要になるのを避けるため）。
  状態フラグとhookの間の連携の内部仕様は、本書「内部仕様の索引」の資料に置く。

## 読込表

編集操作で配送する資料は次の表で宣言する。

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 工程別モデルの初期値とエンジン順（`agent-toolkit/agent_toolkit/_atk/config_settings.py`）を編集する前 | `agent-toolkit:delegate/references/model-settings.md` |

## 運用上の不変条件

`_agents_server`、`_hooks`、`_atk`、起動・配布処理を変えるときは、機構や検査を足す前に不要な処理・重複・負荷を削る案を比べる。
次の条件を設計と実装で守る。
検査・実装の所在は `.claude/skills/agent-toolkit-edit/references/operational-invariants.md` で確かめる。

- **配布物と世代管理**:
  - キャッシュ・一時物・可変状態は配布root外へ置く。
    例外では配布物の照合と複製の両方から除き、生成・更新・欠落による再接続と照合の退行を検査する。
  - `initialize`とツール発見はサービスの準備待ちから分け、実行用Managerや余分なリースを作らず即答する。
  - 再接続では旧世代を起こさず、新世代の受付を保つ。
  - stdoutのパイプが閉塞してもSIGTERMで終了コードを保って終了し、発見用の子を回収する。
  - 担当交代後も前任の子を交代記録から引き継ぎ、再試行による上書きや破損記録は無視して続ける。
  - 外部同期の失敗は隔離し、ローカル移行・MCP起動・通常操作を続ける。
- **遮断と認可**:
  - 遮断は実害のある安全・認可・整合性・公開契約の境界に限る。
    ホストや経路の違いで補助の観測記録（読取記録など）が欠けた場合は、警告か許可で続ける。
  - 権限の判定は操作を受理する主体（実行基盤、サービス、ホスト）が持ち続ける。
  - 取り消しの難しい外部操作に必要な認可を確かめられないときは、その操作だけを見送り、安全な代替作業は続ける（観測記録の欠損とは別扱い）。
  - 遮断を変えるときは統合hookの一覧と不変条件のテストをそろえ、妥当性と解消手段を検収する。
  - 短い静的検査は重い共有待機枠の外で行う。
- **性能・常駐・回収**:
  - 高頻度hookの通常パスは重い依存（設定移行・WI・ネットワークを含む）を遅延importし、読込予算と非読込制約を守る。
  - 常駐状態・通知は全件走査や再計算を避け、差分と変更時・周期確認を分ける。
  - ランチャーは使い捨てキャッシュでなく専用キャッシュを再利用し、常駐はアイドル終了を備え、常駐不要な操作はCLIにする。
  - 一時領域・worktree・キャッシュ・複製・状態を変えるなら、保存先・保持上限・回収主体を同時に決め、所有終了や更新後の自動回収へ接続する。
    調査用ログとプローブは通常パスから撤去する。
  - hookの通常案内は初回か状態変化時だけにし、通知本文は出力上限と共通`output_budget`を通す。
    異常のない発火は最小限にし、機械向けの`atk`出力は次の判断に使う行だけを出す。

## 確認判断の比較

対象の条文を変えたときだけ手動で固定課題を変更前後に実行し、過去の是正が反転しないか検収する。
対象条文と課題は `.claude/skills/agent-toolkit-edit/references/confirmation-eval-set.md` の表で選ぶ。

1. 対象worktreeの `atk info` でplugin rootを確かめ、 `atk run-script multi-turn-trials -- --list` で課題を取得する。
   公開素材、初期状態、モデル・effort、開示・終了条件、採点基準を変更前後でそろえ、新しい文脈で試す。
   公開素材と対象文書の複製だけを渡し、非公開要件と以前の返却・採点は仲介担当が保つ。
2. 機能要件と対話の判断を別々に採点し、質問の要否・時機は対話全体と引用で判定する。
   全試行の条件、文書版、実モデルと設定、結果・根拠・指標を課題ごとの `private/comparisons.jsonl` に残し、合成例を区別する。
3. 反転・悪化があれば原因と必要な本文の修正を確かめて比べ直し、採否を決める。
   全対話、提出物、採点出力はmanaged-tempへ保存し、要約から参照できるようにする。
   課題にない話題と、条文を変えない資料の未読・適用の誤りまで検出したとは扱わず、課題ごとに判断と採点・反転や悪化の理由・採否・記録先を返す。

## 付帯作業の扱い

配布する文書もユーザーが使う成果物である。
改訂そのものが目的なら主作業とし、機能の完成に必要な追従は機能とまとめて検証・公開する。
独立して検収・公開できる変更は、見つけた時期によらず実装単位を分ける。
独立した要求を同じWIへ入れるかは`agent-toolkit:draft-wi/SKILL.md`「AWIの粒度と統合」で決める。
別件にするなら関連を示す。

## スキルとサブエージェントの編集

- 実行レビューの契約を変えるときは、`agent-toolkit:atk-mode`の作業`process-wi`の側と、`agent-toolkit:write-plan/SKILL.md`でメインが委譲元になる側の両方を同じ変更で直す（両系統は別々に実装されている）。
- process-wiのモード固有の資料は、共通の契約を参照して読み替えを定義する。
  共通の側の工程はモード固有の資料に依存させず、起動時に引数に合う資料を選ぶ。

## 同期先ドキュメント

- engineを足すときは、委譲先と対話のホストのそれぞれへの導入の要否を判断し、採った配布範囲と導入を見送った理由を構成・設計の記録に残す。
- 複数のファイルにまたがる機構や委譲の構造を新設・変更するときは、`docs/development/design.md`の索引から主題の本文を選び、目的、構造を選んだ理由、知識の境界、却下した代替案を追記・更新する（努力目標。後の変更で設計の判断を見直せるようにするため）。
  新しい主題は主題別のファイルを作って索引の表へ行を足し、詳細の見出しと機構の解説は主題別のファイルに置く。
- `agent-toolkit/skills/atk-mode/references/workflow-overview.md`は、エージェントの作業工程の契約を定める。
  ユーザーの運用形態、WIの登録方法、回答の操作が変わるときは、`docs/guide/claude-code-workflows.md`「推奨ワークフロー」も同じ変更でそろえる。
- `docs/guide/claude-code-models.md`「設定確認」は、ユーザーが実行する確認のコマンド、期待する結果、復旧の手順が変わるときに直す。
- `.chezmoi-source/dot_codex/AGENTS.md`は、個人用の規範`.chezmoi-source/dot_claude/rules/myprojects-common.md`を`scripts/sync_codex_agents.py`で埋め込んで生成する。
  agent-toolkitの規範は埋め込まない（Codexのメインへは入口`agent-toolkit:atk-mode`がSessionStartのhookの案内で届く）。
  `uv run --frozen python scripts/sync_generated_files.py`で同期し、計画では生成物として扱う。
- 入口`agent-toolkit/skills/atk-mode/SKILL.md`と`agent-toolkit/skills/delegate/references/subagent.md`の編集は生成物を変えないが、リリース時の採番の対象となる。
  各起動の区分へ届く文書は`agent-toolkit:atk-mode/references/agent-documents.md`「配送範囲表」で確かめる。
  `agent-toolkit/skills/delegate/references/subagent.md`は、`agents_server`が全modeの委譲先の起動の本文へ組み立てる原本であり、`Agent`ツールの委譲先はSubagentStartの通知の案内で読む。
- 読込表は各文書の本文の表に置く。
  読込表の別ファイル化の再発は`agent_basics_standalone_invariant_test.py`が検出する。

## agent-basicsとの責務境界

成果物の品質基準は`agent-basics/skills/`へ置き、toolkitの側からは品質のスキルと自身の運用の契約を参照する。
常駐のhook、MCP、ホームディレクトリ向けの運用の規範は、toolkitの側に置く。
basicsの元のマニフェストは`agent-basics/.claude-plugin/plugin.json`で、掲載の原本は同じmarketplaceのagent-basicsのエントリである。
`version`と`description`の同期は本書「生成物の同期」に従う。
toolkitのClaudeの依存の配列を、Agent Pluginsのルートのマニフェストへ複製しない。

`agent-basics/`の文書を編集したときは、agent-basicsだけを導入したエージェントを読者として、単体で使えることを確かめる。

1. 本文の用語、手順、参照先が、agent-basicsの中で定義されているか一般の語かを1つずつ確かめる。
2. agent-toolkitの工程名、WI系の語、`atk`の操作、役割文書や`atk-mode`の手順書の名前などを前提なしに使っていれば、一般の語へ置き換えるか、プロジェクトがその運用を定める場合に従う条件付きの記述にする。
3. agent-toolkitの判断に今も使う内容は、agent-toolkitの側の同名のスキルの参照資料へ移す。

参照先の実在とagent-toolkitの名前空間・コマンドへの依存は`agent_basics_standalone_invariant_test.py`が検出するが、新しく持ち込んだ未定義の用語はこの確認で捉える。

`agent-basics/skills/bugfix/`の`SKILL.md`か確認観点を変えるときは、各確認観点の末尾の「この観点が防ぐ失敗例」を変更後の本文へ当てる。
`SKILL.md`と、その条件が指す確認観点だけを渡した独立した文脈へ失敗例の場面を示し、同じ誤りへ進まないことを確かめる。
文章を足す変更では、`agent-basics:bugfix/SKILL.md`「案を比べる」に従い、同じ変更で消すか統合する文章を示す。

## エージェント向け文書の技術的条文

観測に基づく技術的条文の新設と改訂は、`agent-basics:evidence-standards/SKILL.md`「エージェント向け文書の技術的条文」に従い、このリポジトリでは次のとおり記録する。

1. 観測の記録は`docs/development/audit-records.md`の索引から選ぶ記録ファイルへ置き、見出しを`<ファイルパス>：<節名>：<日付>`とする。
   記録には観測日、観測時のバージョン、再検証の手段の3項目だけを書く。
   記録ファイルは、まず`git grep -n '<ファイルパス>' -- 'docs/development/audit-records*.md'`で同じ条文の既存記録を探し、なければ索引の主題から選ぶ。
2. 条文の本文には、観測の環境とモデルのバージョンを書かない（対象のバージョンは除く）。
3. 記録の所在の示し方は、文書の配布の範囲で分ける。
   - `agent-basics`の配布物（`agent-basics/skills/`配下）は条文に記録の所在の文を置かない。
     `agent-basics`だけを導入したエンドユーザーにも届き、`docs/development/`を指しても参照先へ届かないためである。
     プロジェクト規範（`AGENTS.md`など）と同じく、記録の見出しのファイルパスと節名が索引になる。
     テストは、見出しのファイルと節名が実在することを確かめる。
   - `agent-toolkit/skills/atk-mode/`の入口、手順書、参照資料、役割文書も、記録の見出しから条文を引けるようにし、条文に索引の文を置かない。
   - その他の`agent-toolkit`の配布物と、配布しない文書（`.claude/skills/`、コード）は、条文の末尾に記録の所在を示す文を1文置く。
4. 条文を改める・削る前は、`git grep -n '<ファイルパス>' -- 'docs/development/audit-records*.md'`で根拠の記録を探す。
5. 条文の節名を変えた時と、条文を移したときは、記録の見出しのファイルパスと節名も同じ変更で直す。

## 配布時の採番

プラグインの公開用バージョン番号は、`.claude/skills/release-dotfiles/SKILL.md`「手順」のrelease branchでのみ更新する。
採番はrelease branchだけで行い、`develop`には積まない（採番のcommitはリリース後に`atk lane merge-release`で`develop`へ戻る）。
`develop`では、`update-dotfiles`がコミット数を付けたバージョン（例: `2.322.3.123`）でローカル導入用のプラグインを生成する。
Claude CodeとCodexはそこから導入し、新しく起動したagents_serverもローカル導入用のプラグインのバージョンに対応する保持先を使う。

dotfilesの配布プラグインは、リリースworkflowの有無にかかわらず、バージョンを提案するときも確認するときも `operate-ak110-projects` の個人プロジェクト共通方針に従う。

公開済みの`master`とリリース候補を比べ、プラグインのディレクトリ配下に配布差分があれば採番の対象とする。
`*_test.py`だけの差分は除く。
コメント、docstring、文書、誤字、入出力を変えない内部整理の差分も対象とする。
`.chezmoi-source/`のchezmoi配布物、`bin/`のCLIラッパー、`scripts/`の補助スクリプトだけの変更は対象外とし、バージョンを据え置く。
この条件は`scripts/check_plugin_version.py`がmaster向けPRとmasterへのpushの`plugin-version` job、および手元で明示実行するpyfltrの`plugin-version`で検査し、据え置いた差分を失敗にする。

- PATCH（`+0.0.1`）: 不具合修正、hookの改善、検出の調整、文言の修正、既存の見出しの中での規範の補強などの軽微な変更。
- MINOR（`+0.1.0`）: 機能の追加、検出範囲の大幅な拡大、`description`の変更、節の新設などの規模の大きい変更。
- MAJOR（`+1.0.0`）: ユーザーが明示的に指示した場合だけ当てる（`agent-toolkit:publish-changes/SKILL.md`「バージョンと生成物」）。
- 現行のバージョンが`major.minor.patch`の3つの数で表せない場合は、プロジェクト固有の対応表かユーザーの明示の指定があるときだけ区分を当てる。
  どちらもなければバージョンを上げず、判定できないと報告する。

## 新規CLI公開時の疎通確認

配布するプラグインで新しいCLI、コマンド、ラッパースクリプトを公開するときは、エンドユーザーの環境で起動できるまでの導入手順をWIの`## 反映内容と反映先`に書く。
対象は、インストールスクリプト、post-applyの処理、PATHの通し方、bash補完の登録、Windows用のペアファイルの作成である。
dotfilesを入れないローカル端末へagent-toolkitだけを導入する経路はないため、対象はdotfilesのエンドユーザーとクラウド（`install-claude-cloud.sh`）である。
プラグインの`bin/`の実際の配置先はバージョン付きのキャッシュディレクトリになる。
dotfilesのエンドユーザーは`.bashrc`のPATHの追加で、このパスの構造を意識せずに実行できるようにする。

## worktreeでの編集時の注意

作業ツリーで編集した配布物は、配布と再起動の後に稼働中のhookや検査へ反映される（配布経路は `.claude/skills/agent-toolkit-edit/references/distribution.md`）。
hookが新たに操作を止めた時と、修正の後も同じ事象が出るときは、修正が無効と判断する前に次を確かめる。

1. 稼働中のバージョンを`~/.claude/plugins/installed_plugins.json`の`installPath`で確かめる（`~/.claude/plugins/data/`は展開先ではない）。
   保持していたplugin rootが無効になったときも、このファイルから解決し直す。
2. 作業ツリーのファイルと稼働中のバージョンのファイルを比べてから、対応を決める。
3. 常駐のMCPサーバー（`agents_server_mcp.py`など）は起動時に読んだモジュールを保持し続けるため、`agent-toolkit/agent_toolkit/`の変更はプロセスの再起動の後に反映される。
   `ps -eo pid,cmd`で起動スクリプトの絶対パスが対象の配布先と一致することを確かめ、`stat -c %Y /proc/<PID>`の起動時刻と対象ファイルの更新時刻を比べる。
   ファイルの方が新しければ、プロセスは修正前のバージョンを保持している。
   別の作業ツリーやplugin rootから起動したプロセスは、修正の後に起動していても修正前の内容を読んでいることがあるため、パスと時刻の両方で判定する。
   `ps -o lstart=`はロケールで形式が変わるため、比較に使わない。
4. プロセスが終了済みで実行パスと起動時刻を確かめられない場合は、バージョンの違いを原因と断定せず、現行の配布先で事象が再現するかだけを結論にする。

## 生成物の同期

プラグインの `.claude-plugin/plugin.json` と `.claude-plugin/marketplace.json` の同名エントリで `version` と `description` をそろえる（`description`は手で同期する）。
生成物は直接編集せず、生成元を直して`uv run python scripts/sync_generated_files.py`で一括同期する（詳細は`docs/development/operations.md`）。
同期後は`manifest_ssot_invariant_test.py`で定義元の一致を確かめる。

- Agent Pluginsの`plugin.json`・`mcp.json`とCodexのマニフェストは、定義元の2ファイルと`agent-toolkit/.mcp.json`から`scripts/sync_codex_plugin_manifests.py`が生成する。
  整合は`--check`の終了コード（最新0、不整合1、引数誤用2）で判定する。
- Antigravityの`agent-toolkit-agy/`・`agent-basics-agy/`は`scripts/sync_antigravity_plugin.py`が生成し、`post_apply`が`~/.gemini/config/plugins.json`へ登録する。
  `--plugin agent-basics`で品質プラグインだけを生成できる。
  元の名前空間と品質本文を保ち、両配布物の長文スキルを同じ短いSKILL.md・全文資料の生成処理へ通す。

## marketplace管理

ローカルの環境への反映は次の順で行う（バージョンの更新は不要である）。

1. `chezmoi apply`（または`update-dotfiles`）を実行する。
   事後処理は次を行う。
   - `pytools/_internal/install_claude_plugins.py`でClaude Code向けのagent-toolkitを導入・更新する。
   - `setup_codex_links`で、Codex向けのdotfiles固有のスキルと`docs`へのシンボリックリンクを作る。
   - Codexのmarketplaceを登録し、プラグインの導入と更新を終える。
2. Claude Codeを再起動するか、`/reload-plugins`を実行する。
   process-loopのスーパーバイザーは、配布物の更新で自分を再起動し、オーケストレーターを交代させる。
   対話のメインは、`mcp__plugin_agent-toolkit_agents_server__apply_runtime_changes`の`targets`へ`plugins`と`agents_server`から必要な対象を指定して反映を予約できる。
   予約した後は今のターンを終え、プラグインの再読み込みとMCPの再接続の結果を確かめる。
   再起動と反映の受付を完了と扱わず、確かめていない操作を自動で繰り返さない。

### Codex導入後のrootの再確認

Codexプラグインの導入済みのバージョンを変えた後は、導入済みのバージョンの混在を防ぐため、次の処理で使う資源を次の順で確定する。

1. 保持していたrootの情報を捨て、`agent-toolkit:host-codex/SKILL.md`「Codexのplugin root解決」のmarketplaceを限った照会と抽出で解決し直す。
   marketplaceは`ak110-dotfiles`とし、`installed`から`pluginId == "agent-toolkit@ak110-dotfiles"`を1つに特定する。
   起動通知の変更前のrootは、導入済みのバージョンを変える前の処理だけに使う。
2. 新しいバージョンのplugin cache directoryの中のroot、`skills/`、実行するスクリプトの実在と、manifestの`version`と導入済みのバージョンの一致を確かめてから使う。
   確かめられなければ未完了とし、古いrootへ戻さない。
   `source.path`は配布元を示し、cache rootには新しいバージョンのrootを使う。
3. モデルへ返すのは、識別子、marketplace、version、有効状態、解決結果と診断だけにする。
   取得失敗、エントリ不在、1つに定まらない状態、無効化、実体パスの欠落を区別し、全一覧は返さない。

## 配布の報告

配布物の同期と検証を終えたら、実施した同期と検証のコマンド・終了コード、反映を予約した場合はその結果を返す。

## 同期hookの所要

委譲の判定と発火条件は `.claude/skills/agent-toolkit-edit/references/hooks.md` の仕様に合わせ、SessionStartとSubagentStartで委譲側・メイン側を混ぜない。
通知は起動案内・CLIの所在と警告に限り、StopとSubagentStopの区別はhost-claude-codeで扱う。

[Claude Code公式のhook仕様](https://code.claude.com/docs/en/hooks#run-hooks-in-the-background)では、既定の同期hookは完了まで実行を止める。
[タイムアウト](https://code.claude.com/docs/en/hooks#timeouts)はhookの種類・イベントで異なり、個々の処理に許容される所要時間の目安ではない。
入力の量で所要時間が大きく変わる処理は同期hookから外し、必要な結果を得る手動操作か、結果を回収する主体が明確なバックグラウンド処理へ移す。

## フック実装の配置先（個人フックと配布物）

dotfiles固有の運用（配布先の構成、個人の命名規則など）を前提にするhookは個人のhookへ、前提を持たない汎用の機能はプラグインへ置く。
似たチェックが既にある側へ統合する（努力目標。同じ判定を2か所で保守しないため）。

- `pytools/claude_hook/pretooluse.py`（個人のhook）は、chezmoiで自分のアカウントの`~/.claude/settings.json`にだけマージされる。
  新しいツール名を対象にするときは、`share/claude_settings_json_managed.posix.json`と`share/claude_settings_json_managed.win32.json`の`matcher`を確かめる。
- `hooks.json`と`share/claude_settings_json_managed.*.json`が指すスクリプトの改名・移動・削除は、起動パスの互換性維持に従う。
  定義は`agent-basics:agent-document-standards/SKILL.md`「hookスクリプトの基本プロトコル」にある。
  配布先で導入エラーになる配置は新しい配布物に残さず、以前のバージョンの実体の保持か更新時の移行処理で、更新前の配置を参照する呼び出しを保つ。
- 同じイベントへhookを足すときのエントリーポイントの集約（同節）は、matcherの条件が互いに重ならない登録なら満たすものとして扱う。
  入力契約の違いなどで統合が難しいときは、理由を書いてエントリを分ける。

## agents_serverのツール呼び出しを判定するhook

`agents_server`はユーザーの承認、対話の入力、認証の更新、一覧の取得などの操作を公開せず、実行中のターンの中断だけをセッション単位の`kill`として公開する。
これを判定するhookは、次の範囲に限る。

- PreToolUseは、`send_message`と`kill`の保存済みのセッションの妥当性と、`<役割名>.subagent.md`で定義した実行命令を伴う起動かを確かめる。
- `start`の`delegate`、`explore`、`write`のmodeへ、引用枠の外で`<役割名>.subagent.md`の手順による実行命令を直接渡した場合は、タスクの起動形式へ直すよう警告で案内する。
  `Agent`と`Task`の実行命令では、1行目の正式な命令（`<.subagent.mdの絶対パス>の手順を実行せよ。`）と、役割文書が宣言した入力名の行のほかの行を含む場合と、宣言した必須入力が欠けた場合に警告する。
  判定は`agent-toolkit/agent_toolkit/_hooks/pretooluse/task_document_launch.py`にある。
  起動形式の違いだけでは実害がないため遮断せず、入力・所有・認可の検査は実行基盤が持つ。
  遮断を足すのは、正規の役割初期化を欠くことで回復できない実害が生じる操作を特定できたときに限る。
- 文書の読解、引用、比較の対象としてのパスの参照、引用の中の実行命令の例、参照だけでは用途が決まらない場合は通し、会話の文脈を推測した遮断と警告をしない。
- `start`の入力の検証（modeごとの必須項目の不足や不正な混在）と、`send_message`・`kill`の入力形式の検証（`prompt`、`instruction`、`extra_params`、`session_id`の不備）は実行基盤に任せ、原因と次の操作はツールのエラー応答で伝える。
  hookにツールと同じ受理条件を持たせると、ツールの入力形式が広がったときに正当な入力を誤って警告するためである。
  実行権限の値はそのままツールへ渡し、新しいターンを始めない`wait`は判定しない。
- PostToolUseは、成功した`start`（旧名で記録した開始を含むすべてのmode）のcwdと、`wait`、`send_message`、`kill`の後のセッション状態を記録する。

## 複数hook共存時の識別子

`atk-auto`のタグの`source`属性には、agent-toolkit由来のメッセージなら接頭辞を付けない生成元名を、それ以外の生成元なら`<所有者>/<生成元>`の形を書く。
XMLタグの境界と属性の書き方は`agent-basics:agent-document-standards/SKILL.md`「エージェント宛てメッセージの標識」に従う。

## 遮断と警告の選択

遮断か警告か、反復の通知の抑え方は`agent-basics:agent-document-standards/SKILL.md`「遮断と警告の選択」が定め、本リポジトリの実装は次のとおりである。

- 反復の抑止は`agent_toolkit._hooks.notice`の`formatter`と`warning_formatter`が行い、単位は同じ会話、呼び出し主体、操作範囲である。
- 既存の呼び出し元が渡す`removable_cause`、`escalate_on_repeat`、`summary`は、入力の受理形式を保つために受け付けるが、回数の通知と遮断への格上げの判定には使わない。
- 資料の取得・スキルの起動の案内は遮断せず、規範を読まないと書けない引数による拒否も置かない（[操作スキルの取得](../../../docs/development/internals-session-state-operation-skills.md)、[作業契約の取得](../../../docs/development/internals-session-state-planning.md)）。
  読み取りの観測はホストごとにhook入力の形が違い、観測できないホストでは遮断から回復できなくなるためである。

## 通知本文の整形

hookの通知は共有のformatterで作る。
hookは規範・資料の本文を配送せず、起動するスキルの名前と資料の所在だけを示す（Codexの読取の出力省略を補う目的でも追加文脈へ本文を載せない）。
本文の配送は会話の文脈を消費し、スキルと読込表による読込と二重の経路になるためである。

生成関数の呼び出し例は `.claude/skills/agent-toolkit-edit/references/hooks.md` にある。

- Pythonでエージェントへ伝える定型の文言は`agent_toolkit._hooks.notice_text`の定義へ置き、呼び出し元から名前付きの値を渡す。
  値の並べ方と表示範囲は`notice_render`に置き、定型文を実行側へ書き戻さない。
- block通知は`block_formatter`、warn通知は`formatter`か`warning_formatter`で整形し、定義で解消手段の`fix`を本文と分ける。
  `fix`が空か空白だけなら`ValueError`を送出し、整形関数は本文の末尾へ`次の操作: <fix>`の行を足す。
- `agent-basics:agent-document-standards/SKILL.md`「通知本文の整形」は、次の本文にも適用する。
  TypeScript製のhookの定型は`agent-toolkit/hooks/automated_message.ts`に置き、`automatedMessage`で包む。
  Pythonの`agent-toolkit/agent_toolkit/_common/next_action.py`が組み立てる次の操作にも同じ基準を使う。
- 通知の反復と配送の記録は`agent_toolkit._hooks.notice`で管理する。
- エージェント宛ての通知は本文3,000文字、1回のhook応答は合計6,000文字以内に収める。
  ホスト別の上限が厳しければそちらも守る。
  新しい通知は既存の通知と重複させず、同じ会話で同じ本文を毎回返さない。
  共通の配送枠に収まる代表例を出力契約のテストに含める。

## 出力フィールドの使い分け

- イベントごとの出力契約は、`agent-toolkit/agent_toolkit/_testing/hook_output_contract.py`が公式のHooksリファレンスからJSON Schemaで定義する。
  `agent-toolkit/agent_toolkit/_hooks/output_contract_test.py`が、登録済みのすべてのhookの出力をその契約で検証する。
- 永続のログは`_hooks.stop_session.append_stop_log`などの専用のAPIで書く。

### UserPromptSubmit

- Claude Codeの`UserPromptSubmit`のpayloadは、セッションの現在の名前を`session_title`に持つ。
- Pythonのコマンドhookは`hookSpecificOutput.sessionTitle`でタイトルを設定し、注記は同じオブジェクトの`additionalContext`に入れて返す。
- 現在の名前が空か、前回自動で設定した名前と一致するときだけ更新し、ユーザーが手で設定したタイトルを保つ。
- 命名用の種別は`PostToolUse(Skill)`と手動の起動時の`UserPromptSubmit`が通常の状態に記録し、タイトルは`process-loop`の環境の印と計画名から決める。
- セッションタイトルの設定はClaude Codeに限る。

### 委譲先で配送本文を検証する

ホストを起動せず、develop-dotfiles「テスト配置」の `isolated_development_state(root)` 内で `user_prompt_submit` に合成JSONを渡す。
通常発話の対照は子から `AGENT_TOOLKIT_OWNER_SESSION` を除いて `AGENT_TOOLKIT_DELEGATED_SESSION=0`、委譲先の対照は別の隔離先で `AGENT_TOOLKIT_DELEGATED_SESSION=1` とする。
各回の標準出力・標準エラー・終了コードを分けて保存し、通常発話向けの注記が通常発話の対照だけに現れることを確かめる。

## atkの実行結果出力

- サブコマンドを新設・変更する前に、誰が何を確かめ、結果を受けて次に何をするかを決める。
  人が実行する入口では、結果・差・要判断の項目・選択の影響・次の操作を、内部キーやデータ形式の解読を求めずに伝える。
  適用前の比較と適用済みの結果を区別し、値の削除・上書き・他ホストへの同期などは実行を選ぶ前に示す。
- 同じ入口を機械も使う場合は、既存の機械出力と終了コードを保つ。
  人向けの表示は標準出力を指定して `is_human_terminal(sys.stdout)` で選ぶ。
  エージェント環境とパイプ・リダイレクトでは機械向けの既定を保ち、端末からも `--json` などの明示指定で取得できるようにする。
  一方で設定画面へのデータ供給など機械専用の入口は、人向けの入口を別に示し、出力を混ぜない。
  人の端末、エージェント、リダイレクト、明示指定のうち公開契約が区別する条件をテストする。

- `atk`のサブコマンドと出力の行を足す・変えるときは、接頭辞の文字列を直接書かず、`agent-toolkit/agent_toolkit/_atk/outcome.py`の接頭辞と区分を使う（末端のサブコマンドの区分の登録の欠けは`atk_help_test.py`が検出する）。
- 出力する行は、実行の結果、失敗と警告の詳細、次に行う操作に限る。
- 末端のサブコマンドの登録か区分を変えたときは、子プロセスの標準出力が成功のメッセージより先に出る場合も含め、結果の行が区分に応じた出力先と順序に従うことをテストで確かめる。
- 設計の目的と見送った代替案は`docs/development/design-cli-output.md`「atkの結果行の接頭辞と出力先」にある。

## agent_toolkitパッケージの配置と層

- `agent-toolkit/agent_toolkit/`の直下には、配布物の外から絶対パスで解決する公開スクリプト（`hook.py`、`atk.py`、`agents_server_mcp.py`、`wait_ci.py`）だけを置き、名前の先頭に`_`を付けない。
- リモートで動く`atk_serve_plans_remote_helper.py`と`atk_serve_sessions_remote_helper.py`は、`agent-toolkit/scripts/`直下の公開スクリプトとして置く。
  両ヘルパーは同じチェックアウトの`agent_toolkit`を`sys.path`経由で読み、SSH接続先には標準ライブラリと`platformdirs`、`watchdog`だけがあるため、両ヘルパーが読むモジュールもこれらだけに依存させる。
- 実装モジュールは`_common`、`_git`、`_plan`、`_atk`、`_agents_server`、`_hooks`のサブパッケージに置く。
  この順が依存の階層であり、importは後の層から前の層へか、同じ層の中に限る。
  新しいモジュールはそれを読む主体のサブパッケージに置き、hook以外からも使うモジュールは`_hooks`以外の層に置く。
- 直下の公開スクリプトと`agent-toolkit/skills/*/scripts/`のスクリプトは起動スクリプトとしてすべての層をimportできるが、`_hooks`をimportできるのは`hook.py`だけである。
- テスト専用の共有ヘルパーは階層の外の`_testing`に置き、importできるのは`*_test.py`、`conftest.py`、`_testing`の中のコードだけである。
- サブパッケージの中では絶対importを使う。
  階層を検査する`scripts/check_script_imports.py`は相対importを解析しないため、相対importは検査から漏れる。
- モジュール名は、所属を表す接頭辞を除いて、組み込みの名前と標準ライブラリのトップレベル名に重ねない。
- テストの配置はdevelop-dotfiles「テスト配置」に従う。
- agent-toolkitの中でGitを起動するときは`agent_toolkit._git.command.run`を使う（`text=True`で渡した文字列の`input`も、UTF-8のバイト列として子プロセスへ渡る）。
- 構造化文書の共通判定は`agent-toolkit/agent_toolkit/_plan/structure/`にあり、成果物契約は`agent-toolkit/skills/write-plan/references/plan-format.md`が定める。
  判定の追加では、見出しの親子と重複、コードブロック、段落と表の構文境界を共通のテスト入力へ加える。

## 設定キーとWIのfrontmatterを増やす判断

計画の根拠と実行レビューの判定に、元の要求、既存の値や既定の動作で足りない理由、実際に読む処理を示す。
設定は`agent-basics:design-standards/SKILL.md`「エンドユーザー接点と公開インターフェース」に従う。
WIのfrontmatterは、履歴を保つ、元の情報源に接続できないときに読む、外部との契約を満たすなど、値を保存する必要と保持期間、削除・移行の要否を確かめる。
元の情報源から再計算できるだけの項目は設けない。
既存の読取契約が同じ値の保存を求める場合は、元の情報源と異なる値を通さない。

消費箇所と理由がそろうことは次の試験で調べる。
レビューでは記載の有無で必要とみなさず、既存値を使う案と比べる。

- 設定キー: `agent-toolkit/agent_toolkit/_atk/setting_key_inventory_invariant_test.py`
- WIのfrontmatter: `agent-toolkit/agent_toolkit/_atk/wi/frontmatter_key_inventory_invariant_test.py`

設けない例と必要な例は `.claude/skills/agent-toolkit-edit/references/implementation.md` にある。

## 起動と依存の準備

- agent-toolkitのCLI、hook、MCPサーバーは次の形で起動する。
  `uv run --cache-dir <plugin root>/.launch-uv-cache --no-config --no-project --python 3.15 python <plugin root>/scripts/launch.py <対象>`
  外側のuvは配布rootの専用キャッシュを使い、更新後のuvキャッシュの全消去を待たず、起動ごとの一時キャッシュも作らない（理由は`docs/development/operations-update.md`）。
  `launch.py`は標準ライブラリだけでプラグインのrootとデータ領域を解決し、準備済みの共有環境のPythonで対象を起動する。
- 依存の準備は次のコマンドで行う。
  `uv run --cache-dir <plugin root>/.launch-uv-cache --no-config --no-project --python 3.15 python <plugin root>/scripts/launch.py --prepare agent_toolkit/atk.py`
  `--prepare`の後ろのtargetは、配布rootの中に起動対象が在ることを確かめるためだけの必須の引数である。
  依存の宣言と固定内容（`launch.py`のインラインメタデータと`launch.py.lock`）、選んだPythonの実行ファイルのパス、OSとアーキテクチャの組み合わせが未準備のときに実行し、同じ組み合わせなら別の配布rootやworktreeでも準備済みの環境を共有する。
  別のworktreeを指すときの`<plugin root>`は、そのworktreeの`agent-toolkit`の絶対パスにする（rootは`launch.py`の配置か`--project`の指定から解決し、cwdを変えただけでは切り替わらない）。
- 登録済みの`skills/*/scripts/`のスクリプトは、`atk run-script`で同じ環境から実行する。
  SSH接続先で動く`atk_serve_*_remote_helper.py`だけは独立したPEP 723スクリプトとして起動するため、PEP 723の宣言を保つ。
- `agent-toolkit/`の実行依存は`scripts/launch.py`冒頭のPEP 723インラインメタデータへ書き、`agent-toolkit/`直下には`pyproject.toml`と`uv.lock`を作らない。
  変えたら`uv lock --script agent-toolkit/scripts/launch.py`で`launch.py.lock`を更新し、リポジトリ直下の`pyproject.toml`の`[project] dependencies`へ同じ表記で含める。
  整合は`agent_toolkit_dependencies_invariant_test.py`が確かめる。
  開発用の依存は直下の`[dependency-groups] dev`だけが持ち、agent_toolkitの本番コードからimportしない（`scripts/check_script_imports.py`が検出する）。

## 常駐CLIと自動起動の判定入力

常駐のCLI（`atk wi process-loop`など）の待機と期限、hookからの自動起動、外部の返却の受理を実装・変更するときは、局所の処理の成立と、呼び出し元の目的の成立を分けて判定する。
既存の待機・起動・受理の経路で欠陥を検出して復旧できるかを次の観点で調べる。
足りない場合だけ、監視や履歴の追加による効果と運用費を比べる。

- 待機と期限: 処理を起こすイベント、期限を延ばして起動を許す業務上の事実（対象への投入など）、待機全体の上限を分ける。
  対象外の入力と途切れない入力列を与えたときに、期限が対象の事実だけで動き、呼び出し元へ戻って開始条件、中断、周期の処理を判定し直せるかを比べる。
- 自動起動の集約: イベントの受付と高コストの処理の開始、処理すべき記録と今回起動する条件を分ける。
  単独、連続、同時のイベント列で、目的の集約単位と実際の起動回数を比べ、起動を抑える条件には保持する記録と後続の処理の機会を対応付ける。
- 外部の返却の受理: エージェントや別プロセスの返却は、今回の対象に関わる欠落と不正だけを失敗にし、対象外の記載は記録して除く。
  局所の検証の失敗で常駐全体を止めるかは、その入力が影響してよい範囲から決め、同じ会話や状態を使い回す継続の回も入力列に含めて比べる。

## MCPサーバー識別子とホスト別ツール名

- MCPサーバーの識別子はハイフンを使わず、アンダースコアで作る。
- MCPのツール名は、Claude Codeでは`mcp__plugin_<plugin-name>_<server-key>__<tool>`、Codexでは`mcp__<server-key>__<tool>`と修飾される。
  hookの正規表現のmatcher、権限設定、文書のツール名の一覧は、実行するホストの表記で別々に書く。

## プラグイン内リソースの参照書式

- エンドユーザーの環境で実行するパス（`hooks.json`の`command`、エージェントやスキルの本文の実行コマンドの例など）は`${CLAUDE_PLUGIN_ROOT}/<相対パス>`で書く。
  rootは導入先で決まるため、リポジトリ相対のパスはエンドユーザーの環境で解決に失敗する。
  各ファイルの役割を説明するだけの参照は、リポジトリ相対のパスでよい。
- 別のプラグイン（agent-toolkitからagent-basicsなど）の資料は、配布時にバージョンごとの別のディレクトリへ置かれて相対パスでは届かないため、読込表でも本文でも`agent-basics:`か`agent-toolkit:`で始まる論理名で指す。
  `agent_toolkit_reference_delivery_invariant_test.py`が、所有プラグインのrootの外を指す相対パスを拒否する。
- Agent PluginsのMCP定義をCodex向けに変換するときは、`args`、`cwd`、`env`の`${CLAUDE_PLUGIN_ROOT}`を`${PLUGIN_ROOT}`へ置き換える。

## 権限設定の配置

- すべてのエンドユーザーに共通の権限設定は、配布原本の`share/claude_settings_json_managed*.json`に書き、`pytools/_internal/update_claude_settings.py`が`~/.claude/settings.json`へ反映する。
  特定のホストか本リポジトリだけの設定は、リポジトリ直下の`.claude/settings.local.json`（Gitの管理外）に置く。
  読み取り専用のコマンドには、引数を指定しない`Bash`の許可ルールを使う。
- auto modeの許可ルールの文面は、変化しやすい識別子（サブコマンド名、オプションの完全な綴り、個別ファイルのパス）を列挙せず、操作の種別で書く。
  識別子の改名のたびにルールが外れ、正当な操作が拒否されるためである。
- 秘匿ファイルの読み取りを禁じる`permissions.deny`は共通の配布原本に書かず、そのファイルがある各プロジェクトの`.claude/settings.json`に置く。
  ディレクトリを含まないglob（`Read(*.key)`など）は任意の深さに一致し、すべてのプロジェクトのディレクトリの探索で確認のダイアログを出すためである。
  globの一致の仕方は`agent-basics:agent-document-standards/SKILL.md`「PermissionRequest」にある。
- プラグインの有効化は、永続の設定ファイルへの追記だけで済むときは`share/claude_settings_json_managed*.json`の`enabledPlugins`に書く。
  反映の前にCLIの操作が必要なプラグインだけを、`pytools/_internal/install_claude_plugins.py`のautoの一覧に入れる。

## 構造定数の追随

計画ファイルの見出し、固定のH3、表の行名は、`agent-toolkit/agent_toolkit/_plan/structure/constants.py`の構造定数で定める。

1. 改めるときは構造定数を変え、同じ名前を使う文書を同じ変更でそろえる。
   対象は`agent-toolkit/skills/write-plan/references/plan-format.md`と、`agent-toolkit/skills/delegate/roles/`の`<役割名>.subagent.md`である。
   `docs/development/`の該当する設計資料と`concepts.md`も対象に含む。
   ユーザーの操作か画面の観測結果が変わるときだけ、対応するガイドも直す。
2. 現行の必須項目は`agent-toolkit:write-plan/references/plan-format.md`「処理対象WI一覧の構成」に従う。
   保存済みの旧形式の計画は`atk serve`の表示と参照にだけ使い、検査の対象にしない。

## atk serveの静的資産

全画面を`agent-toolkit/agent_toolkit/_atk/serve/static/app.css`のトークンと共通のスタイルで組み、画面独自の配色やブラウザー既定のままの操作要素を残さない。
シェルと表示名は[共通スタイルと表示名](../../../docs/development/design-serve-shell.md#共通スタイルと表示名)に従う。
UI/UXレビューを起動するときは、この節の参照先を`主要シナリオ`の「保つ設計意図」へ書く。

- 画面固有のCSSは配置を扱い、共通シェルの高さ・文字サイズを上書きしない。
  本文の装飾は`.markdown-body`へ限定する。
- 共通処理（SSEの購読、一覧の差分描画、警告、ドロワーなど）は`common.js`に置き、画面ごとの差分を引数で渡す。
  `index.html`からESモジュールとして読み、リクエスト固有の値は`serve-bootstrap`などのJSONブロックから取る。

## 役割の宣言と接続

frontmatterのキーと値（`model_type`を含む）、入力名、返却形式は公開契約である。
変えるときは、宣言、本文、呼び出し側の起動・受領の契約を同じ変更でそろえる。

## `<役割名>.parent.md`と`<役割名>.subagent.md`の構成

- `<役割名>.parent.md`の起動の節には、`agents_server`の`start`の引数（`cwd`、`subagent_md_path`、`extra_params`、`mode`、`model_type`）へ渡す役割固有の値を書き、`subagent_md_path`には役割名を指定する。
  共通の起動と省略値は次の定義元に従う。
  定義元は`agent-toolkit:delegate/SKILL.md`「`<役割名>.parent.md`を持つ委譲の起動」である。
- 委譲先の恒常の手順がClaude Codeの`agents/`に定義済みのときは、`<役割名>.parent.md`だけを置き、`起動対象:`の行にその定義のスコープ付きの識別子を書く。
  入力名は、Claude Code用のfrontmatterとは別に、定義本文の`## 入力`のtextコードブロックで`必須入力名: 対象, 観点`のようにASCIIカンマ区切りで宣言する。
  `roles/*.subagent.md`では、本書「agents_serverのfrontmatter」の`required_inputs`を使う。
- サーバー、hook、modが起動時に自動で確かめ、補い、実行する項目は、委譲元の起動前の作業に入れない。
  該当するのは、必須の入力の確認、`引き継ぎ記録先`の準備、`<役割名>.subagent.md`の所在の特定、委譲元のセッション記録の識別子と所在の特定、定期の再確認の付与などである。

## 返却形式の設計

- 役割固有の返却形式の定義元は、`roles/<役割名>.subagent.md`の`## 出力`である。
- `## 出力`と`## 入力`の`caller-input`境界は委譲元の起動契約へコピーする範囲であり、返却の形式（欄、値、省略値、受理の条件）と委譲元が決める入力だけを書く。
  担当が返却までに行う作業は手順の節へ置く（生成は担当の作業と読める文を拒否する）。
- 完了、続行不能、通知、追加の報告の共通の返却契約と、省略できる行の扱いは、`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」が持つ。
  同節は軽量の起動にも自動で届く。

## agents_serverのfrontmatter

`<役割名>.subagent.md`は、先頭のYAML frontmatterに起動の設定を置く。

値と構文は `.claude/skills/agent-toolkit-edit/references/roles.md` の仕様表を使う。
任意入力が必要になる条件は本文の `## 入力` に書き、返却形式を変えるときは `result_heads` の固定行も同じ変更に含める。

### 入力の宣言

- 必須の入力と任意の入力の名前は宣言の全体で重ねず、空白文字、バッククォート、読点、全角のカンマ、先頭と末尾のコロンを含めない。
- 入力の項目を足す・削る・改名するときは、宣言、本文、呼び出し元の契約を同じ変更でそろえる。
  新しい定型のチェックは、役割文書の宣言と本文、呼び出し元の入力・検収の契約を足すだけで起動できる。
- 共通の読み取りの処理は`agent_toolkit/_common/task_documents.py`に集め、サーバー、hook、プロンプトの生成、レーンの書き込みの判定が同じ宣言の定義を共有する。
- 宣言を追加する前のtextブロック形式の入力と、役割のモデル・用途を対応表で表した旧形式は、保存済みの過去の文書と既存のセッションとの読み取りの互換のためだけに使う。

### 書込主体の判定

- 作業ツリーへ書く手順を含む役割、対象のプロンプトを自由に操作する役割、書き込み先を限らない検証環境を起動する役割は`writes_worktree: true`にする。
- 書き込み先をmanaged-temp、引き継ぎ記録、private-notesだけに限れる役割は`false`にでき、限れない役割は`true`にする。
  新しい役割は書き込み先を明確にし、`writes_worktree`を明示する。
- `atk lane integrate`は、`false`の担当を書き込み主体の対象から除く。
- 軽量の起動で届く規範とスキルは`agent-toolkit:atk-mode/references/agent-documents.md`の配送範囲の表で確かめ、必要な判定基準と手順は役割文書の中で完結させる。
- `explore`のmodeでは、すべてのバックエンドで通常の読み取りのコマンドと読み取り用のMCPを使える。
  対象の成果物、委譲の入力、ユーザーデータの変更の禁止は共通のプロンプトから指示し、実行環境が管理するキャッシュ、内部状態、保存出力とは区別する。
- 同じリビジョンの資料どうしの比較など、役割固有の検収に必要な保存資料は入力の契約の中に保つ。

### 継続の宣言

`continuations`の各要素は、指示の内容を書く`instruction`と、入力名の配列`required`、`optional`、`paths`、`path_lists`、`references`、条件の`condition`を持つ。

- `paths`は実在するファイルの絶対パスだけを受ける入力名、`path_lists`は実在するファイルの絶対パス1件かそれらを含む空でないJSON配列を受ける入力名、`references`はファイルのパスとテキストの本文の両方を受ける入力名である。
- 各配列を省くと空の配列、`condition`を省くと空文字列として扱う。
  `paths`、`path_lists`、`references`はその指示が受ける入力だけを対象にし、指示ごとに1回だけ宣言する。
- 絶対パスは配列の各要素を含めて実在を確かめ、不正な値があればその値と再実行の形式を示して拒否する。
  本文のデータは役割ごとの契約で渡す。
- `condition`で条件付きの必須値を定めたときは、送る側が対象の工程と履歴から要否を判定する。
- サーバーと生成CLIは、この宣言から、必須の入力の欠落、宣言外の入力、パスの欄への説明文の混入などを検査する。
  プロンプトの生成と配送は`agent-toolkit:delegate/SKILL.md`「委譲プロンプトの構成」に従う。

## 起動対象と入力の案内

- `<役割名>.parent.md`は、H1の直後で最初のH2の手前に`text`のコードブロックを1つ置く。
  その1行目に`起動対象:`と半角スペースに続けて、直接起動する`<役割名>.subagent.md`のファイル名をASCIIカンマ区切りで並べる。
  この行が起動関係を定義する基準になる。
- 他の役割の継続（`continuations`）の途中で読まれる役割は、継続の入力と自分の入力の宣言を一致させる。
  生成する入力契約は`start`ではなく継続の指示と継続元の起動契約を案内する。
- 呼び出し元へ統合した契約を書くときはH2の節とし、見出しの直後に同じ起動対象のコードブロックを置く。
  節の中の起動手順、入力の定義、検収基準をH3以下に置き、共有のparentと同じく宣言と入力の自動チェックへ通す。
- 共有の`<役割名>.parent.md`には、入力専用のH2の節（`入力`か`渡す入力`）を1つ設ける。
  節の中の`- 必須入力名:`の行に、各委譲先の`required_inputs`と一致する名前をバッククォートで囲んで並べ、必須、条件付き、任意の各入力の値の決め方を書く（詳細な生成規則は既存の節を参照してよい）。
- 箇条書きで並べるときは文頭を項目名から始め、直後にはコロン、句点、読点、全角の丸括弧、空白のどれかだけを置く。
  別の単語を足すと項目名の対応付けが認識されず、必須入力のチェックで欠落と判定されて委譲先の起動に失敗する。

## レビュー役割の評価

レビュー担当の指示・モデル割り当てを改めたときは、「比べる事例の選び方」で`scripts/review_eval_cases.json`の対象を決め、「評価の手順」で前後の見逃し・誤指摘を比べて採否を決める。
実行レビューの役割文書と手順書、`agent-basics:review-standards`の変更も対象に含む。
モデルの費用がかかるため、実施は変更時の手動比較に限る。
既存の事例で検出できない見逃し・誤指摘が見つかったときは「事例の追加」を使う。

## 評価の手順

1. `uv run --frozen python scripts/review_eval.py prepare --case <事例ID> --out <managed-tempの絶対パス>`で、事例ごとの作業ツリーと計画の複製を作る（選んだ事例ごとに`--case`を繰り返す）。
   - 評価は直列を基本とし、入力と対象コミットが同じ作業ツリーは担当の起動ごとに複製せず使い回す。
     次に評価する事例・コミットの環境は前の消費と採点・回収が終わってから用意し、独立した書き込みや同時の比較に別の環境が必要なときだけ増やす。
   - 事例定義の`revision`には、計画、WIを取るprivate-notesの完全なOIDを置く。
     WI本文だけ別のコミットにそろえるときは、`wi_revisions`へWIの名前と完全なOIDを書く。
     変更の時点の要求に対応するコミットに保存した本文を原本とし、変更の前後で同じ定義と抽出の原本を使う。
     コミットの指定が欠落・不正か、指定したコミットの本文を取得できない場合は事例定義を直す。
     代わりの本文は指定したコミットのものに限る。
   - 新形式のAWIを含む事例では、反映の項目ごとの主要な完成状態と出典、リストと段落の補足条件を条件表（`review_contract`）へコピーする。
     反映内容の節がない対象AWIは、H1と冒頭から主要な完成状態を1件作り、人間由来と旧形式の対象外の判定を保つ。
     生成側と起動側は同じ必要条件を検査し、`評価用WI原本`のJSONの一覧から同じ保存本文を取る。
   - 事例定義の`fixtures`に保存版の指定（`revision`と、`plan`か`contract`のパス）がある事例では、評価用の計画と確かめた条件表を保存版から渡す。
   - 出力の`temporary_evidence`は、渡す計画と条件表が参照する一時領域のパスの件数（`referenced`）と、現存しないパス（`missing`）を示す。
     `missing`が空でない事例は、評価の前に、証拠を欠測と明記した評価用の計画を`store`で保存して`fixtures`へ指定する。
   - 出力の`start`を変えずに`agents_server`の`start`へ渡す（評価専用の`whole_contract_path`を含む）。
   - 失敗した`prepare`は作った出力先を消すため、原因を直して同じ指定で再実行する（worktreeを保持したときは案内に従う）。
   - ユーザーがモデルの比較を指示した場合は、`model_type`に比較対象、`model_override`に`user_instruction`を指定する。
   - 指示がなければ同じ工程の設定で、モデル以外の違いを比較する。
     事例IDと種類は出力の`case`と`kind`だけにあるため、担当へは`start`だけを渡す。
2. 変更前は稼働中のplugin rootの役割名（`exec-review`）を、変更後は作業ツリーの`agent-toolkit/skills/delegate/roles/exec-review.subagent.md`の絶対パスを`subagent_md_path`へ渡す。
   agent-basicsのスキルなど役割文書の外の改訂は、稼働中のバージョンへ反映した後の実行と、反映の前に保存した結果を比べる。
3. 各担当の終了後、`uv run --frozen python scripts/review_eval.py score --result <事例ID>=<出力のtableのパス>`で、事例別の検出、見逃し、誤指摘、未分類と合計を出す。
   未分類の行は本文を読み、正しい指摘か誤指摘かを手で分類する。
   採点と分類は、担当の返却にある自己申告（読んだ資料、確かめた範囲、解決済みとした判断）に頼らず、担当のセッション記録で実際に読んだ記録と、出力した管理表の行で行う。
4. 採点を保存した後、未分類のない事例のworktreeをGitで回収する。
   後続の参照がある評価には`--retain-worktree`を付ける。
   worktreeを保持する場合も、依存定義から再生成でき、使用の参照がない環境、ビルドの成果物、専用のキャッシュは別に回収する。
   Gitの追跡下、symlink、使用中、参照を確かめられない環境は保持し、回収の失敗は次回の`score`で再試行する。
5. 変更後に悪化した事例があれば理由を確かめ、改訂の採否を決める。
   比較結果の保存先を計画の検証結果へ残し、保持した事例は後続の参照が終わってから出力の`cleanup`で作業ツリーを回収する。
   `score`は管理表と同じ場所へ`.score.json`を保存するため、管理表、採点、計画、条件表は回収の後も残る。
   回収に強制削除を使わない。
   未保存の成果などでGitが拒否したときは内容と利用状況を確かめ、保存すべき成果を退避してから同じ`cleanup`をやり直す。

### 事例の追加

障害事例や振り返りで見逃し（レビュー後に判明した欠陥）や誤指摘（前提の誤りなどで撤回した指摘）が分かったら、既存の評価事例で検出できるか確かめる。
未被覆なら `scripts/review_eval_cases.json` の既存事例を補うか、事例を追加する。
メインやレーン担当の技術判断による見送りは、誤指摘に数えない。
入力はprivate-notesの`plans`の計画から再構成できるものを選び、期待には、検出すべき問題か出すべきでない指摘を、同じ指摘の行に揃って現れる照合語句（正規表現）で書く。
`prepare`の出力だけでレビューを始められる入力にしてから、次の順で登録する。

1. 条件表を、対象AWIの要求の最終形（後の節で置き換えた方式や条件を反映した形）と読み比べる。
   自動生成の条件表が最終形と違えば、確かめた条件表を保存版にする。
2. 計画が参照する一時領域の証拠は保持期限で消えるため、進捗ログを除き、実機の証拠が欠測であることを明記した評価用の計画を保存版にし、`temporary_evidence`の`referenced`が0件になることを確かめる。
3. 期待に書く問題が、渡す入力で未解決のまま残っていることを確かめる。
   過去のレビューの指摘と判定、補正を記録した進捗行、訂正済みの検証表が入力に残ると、レビュー担当は問題を解決済みと読む。
4. 保存版は`uv run --frozen python scripts/review_eval.py store --case <事例ID> --plan <評価用の計画> --contract <確かめた条件表>`でprivate-notesへ保存し、出力の`fixtures`を事例定義へ書く。
   AWIと計画の本文を含むため、公開リポジトリに置かない。

実行レビュー以外のレビュー担当の事例は、`role`に役割名を、`extra_params`にその役割の起動入力を書いて足す。
値の`{plan}`、`{base}`、`{case_dir}`は、準備のときに計画の複製、開始時のHEAD、事例の出力先へ置き換わる。

## 比べる事例の選び方

改訂が変える判断規則を`.claude/skills/agent-toolkit-edit/references/review-eval-set.md` の表の行へ対応付け、その行の事例（欠陥の事例と正常対照）を比べる。
各事例が何を検出すれば良いかは、事例定義の`expect`の`description`にある。

- 共通のレビュー原則と役割文書の全体の構成を変える改訂では、全事例を比べる。
- モデルの割り当て（系統、effort）を変える改訂では、事例定義の`role`が変えた役割に当たる欠陥の事例と正常対照から比べる。
  複数の役割が共有する設定を変えた時か、比べた事例のどれかで検出・見逃し・誤指摘の区分が前後で変わったときは、改訂する担当が全事例へ広げる。
- 最後の行の判断は小さい事例では代表できないため、その行に当たる改訂では、他の行で選んだ小さい事例に元事例（全履歴版）を加える。
- 表に当たる行がない改訂は、各事例の`expect`の`description`から影響を受ける事例を選び、なければ表へ行と事例を足す。
- 無関係という理由だけで既存の事例と期待を消さない。
- 選んだ事例とその根拠、選ばなかった事例とその根拠を、比較結果と同じ計画の検証結果へ残す。

## 小さい事例

小さい事例は、欠陥の判断に必要な契約・提供側・直接利用側・提出結果だけを持つ合成素材から入力を作り、全履歴版の評価より短い所要時間で比べる。
小さい事例の`origin`には、元事例（`cases`）か原本の所在（`source`）を書いて出典との対応を保つ。
全履歴版でしか判定できない事例（`.claude/skills/agent-toolkit-edit/references/review-eval-set.md`の表の「大量の文章や複数の契約の組み合わせを探索する判断」の行など）と、履歴の比較に要る原本は評価セットに残す。
本書「評価の手順」の`score`で、小さい事例と全履歴版の事例の検出・見逃し・誤指摘の件数が欠陥の事例と正常対照の両方で一致した全履歴版の事例は、`origin.source`に原本の所在を残したうえで評価セットから外してよい。
`prepare`は`origin.cases`が指す事例が評価セットにない定義を拒否する。

- 素材は`scripts/review_eval_materials/<素材名>/`に置く。
  `base.diff`が変更前のバージョン、事例定義の`material.change`の差分が変更、`material.plan`が渡す計画、同じ場所の`<WI名>.md`が評価用WI原本である。
- 欠陥の事例ごとに、同じ素材で不足を解消した正常対照を用意し、正常対照の`expect.absent`へ欠陥の事例と同じ照合語句を書く。
- 素材には元のAWI・計画の本文を転記せず、判断に必要な関係を一般化して書く。
  無関係なWIや文章は削ってよいが、欠陥の判断に必要な文脈は残す。
  検出語を含むだけの短文や、期待する指摘を計画・WIへ書かない。
- 素材を直すときは`prepare`が作る作業ツリーで編集し、`git -C <作業ツリー> diff --src-prefix=a/ --dst-prefix=b/ HEAD^`の出力で差分を置き換える。
  `scripts/review_eval_material_test.py`が、各素材の欠陥と正常対照のテストの結果と、照合語句の当たり方を確かめる。

## 投入前レビューの評価

`role: wi-draft-review`の事例では、prepareの`result`が示すパスへ単一原稿の返却の原文をUTF-8で保存し、`score --result <事例ID>=<返却原文の絶対パス>`へ渡す。
投入前レビューは`指摘:`の直下の最上位の箇条を1件とし、字下げの補足を同じ指摘へ含めて照合する。
期待に`field`を書くと、指摘でなくその名前の欄と照合する。
`なし`は0件で、判定、未解決の指摘数、必要な欄に矛盾があれば採点を失敗させる。
本文の段階は、ユーザー向けの部分の確認と読者別の探索も必要とする。
`確認段階: 本文`の事例では、prepareが原稿をdry-runで検証し、冒頭の抽出と原稿の対応を成立性の証拠に加える。

キャッシュの不足の例は、初回の保存版の原要求と本文を保つ。
正常の対照の観測は評価用の仮想の条件であり、実製品のテスト結果を主張しない。
prepareの履歴の再構成用のplanとrevisionと、レビューへ渡すfixtureは区別し、採否はfixtureにある原要求、条件、観測範囲で決める。

## 評価の報告

レビュー役割と投入前レビューの評価では、選んだ事例とその根拠、事例ごとの変更前後の検出、見逃し、誤指摘、未分類の件数、悪化した事例とその理由、改訂の採否、比較結果の保存先、保持したworktreeとその回収の予定を返す。
