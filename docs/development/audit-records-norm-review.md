# 監査記録: 規範の点検

記録の書式は[監査記録の索引](audit-records.md)、過去の記録は[2026年11月22日までの点検](audit-records-norm-review-2026-11-early.md)にある。

## 規範の点検記録

### 2026年11月28日: Claude Code 2.1.327〜2.1.332とCodex 0.170.0〜0.172.0

点検済みのバージョンはClaude Code 2.1.332、codex-cli 0.172.0。
Linuxの実行環境では `claude --version` と `codex --version` でバージョン番号だけを観測した。
以下25行は[Claude Code公式変更履歴](https://raw.githubusercontent.com/anthropics/claude-code/refs/heads/main/CHANGELOG.md)とCodexの公式リリース ([0.170.0](https://github.com/openai/codex/releases/tag/rust-v0.170.0)、[0.171.0](https://github.com/openai/codex/releases/tag/rust-v0.171.0)、[0.172.0](https://github.com/openai/codex/releases/tag/rust-v0.172.0)) を `faf0adcbed2d117fcd241a6c36e5b5e1fa901560` の関連規範・実装と照合した結果であり、各機能を実行した記録ではない。

`agent-basics:agent-hook-design/references/claude-hooks.md`に、MCP hookの失敗時の遮断、Code ModeのPreToolUseの処理失敗、フックの遮断・失敗に伴う長いログと通常出力の別を明記した。
同じ資料に、Desktopでの応答記録待ちと`PermissionDenied`の再試行の条件も明記した。
`host-claude-code.md`は子孫の不在確認に要る一覧の全ページ取得を、`host-codex.md`は任意のstdio MCPの一覧キャッシュと初回呼び出しまでの未起動の区別を補った。
ホストの実機入力、Desktop・Cloud・Windows等の個別環境、認可の動作は未観測。
この点検では、既存のhook実装や権限の処理は変更していない。

ホスト別の手順の`host-claude-code.md`は現在の `agent-toolkit/skills/host-claude-code/SKILL.md`、`host-codex.md`は `agent-toolkit/skills/host-codex/SKILL.md` を指す。
委譲・認可の手順とその内部仕様は `agent-toolkit/skills/` の各スキルを起点とする（照合時は `atk-mode` の `playbooks/`・`references/` にあった）。
`confirmation.md`は現在の`agent-toolkit:confirm-with-user`、`permission-denial.md`は`agent-toolkit:handle-permission-denial`を指す。
`work-contract.md`は`agent-toolkit:work-contract`、`operations.md`は`agent-toolkit:run-commands`を指す。
Pythonは `_agents_server/` と明記したファイルを除き `agent-toolkit/agent_toolkit/_hooks/` を指す。
行番号は照合元の位置である。
改訂した規範の位置は節名で示す。

| バージョン | 対象と照合した箇所 | 結果と未観測の範囲 |
| --- | --- | --- |
| Claude Code 2.1.327 | `ExitWorktree`・作業ディレクトリ境界・auto・承認前Bash初期化 → `confirmation.md`「認可を要する操作」「承認源と適用範囲」、`permission-denial.md`「共通判断」、`agent-toolkit:delegate/references/subagent.md` 151–161 | 維持。worktree・未保存作業の保護、作用させる操作そのものの承認、拒否の非迂回はホストが何を質問するかと独立。公式の `ExitWorktree` の確認にはallow／auto／bypass等の例外があり、承認が必ず出るとは扱わない。実機のモード別ダイアログ・初期化順は未観測。 |
| Claude Code 2.1.327 | 再読込後の `--agents`・子モデル/権限 → `host-claude-code.md` 22–26, 92–99, 116–126 と `agent-toolkit:delegate/SKILL.md`「工程別モデル設定」；孫・失敗追送・遅延配送 → `host-claude-code.md` 103–106, 131–157, `agent-toolkit:delegate/references/wait.md`「待機区間の構成」、`background_tasks_entries.py` 64–93 | 維持。再読込結果と実効モデル・公開ツールを観測する契約、受理と受信を分ける条件、未達通知の再送制限は残る。子・孫は親子IDで対応し、通知の到達先を普遍化しない。プラグイン再読込後の個別agentと3階層以上の配送は未観測。 |
| Claude Code 2.1.327 | Stopの失敗と拒否表示／SubagentStop失敗 → `agent-basics:agent-hook-design/references/claude-hooks.md` 25–30, 136–166；managed PostToolUseの重複 → `operations.md` 48–69 と `posttooluse.py` `_observe_tool`；圧縮直前結果 → `work-contract.md` 163–189 | 維持。hookの障害、正常に返した判定、結果の配送を区別しており、表示の修正は判定に使わない。圧縮で直近結果が保たれても、作業契約・原本・実行証拠の復元を省かない。managed hook＋modの二重配送と圧縮直後の原文は未観測。 |
| Claude Code 2.1.328 | `mcp_tool`＋`onFailure` → `agent-basics:agent-hook-design/references/hook-implementation.md`「hookスクリプトの基本プロトコル」に反映。Code Mode出力とUserPromptSubmit → `agent-basics:agent-hook-design/references/claude-hooks.md` 69–82, 112–116、`user_prompt_submit.py` 173–184, 227–247；実行前拒否とmanaged PostToolUse → 同38–40、`posttooluse.py` 214–248、`stop.py` `_completion_verdict` | 維持（既存の処理）。UserPromptSubmitは入力に文脈を挿す用途、結果を書き換えるのはPostToolUseの `updatedToolOutput`。実行前拒否をPostToolUseで回収する前提はない。公式のPostToolBatchには一部が届くが拒否の印は付かず、失敗判定に流用しない。managed/Code Mode別の実機イベントは未観測。 |
| Claude Code 2.1.328 | Code Mode再開後のスキル・hook文脈 → `work-contract.md` 168–188；切り詰め・中断通知、auto既定・sandbox起動不能 → `host-claude-code.md` 76–90、`operations.md` 48–83、`permission-denial.md` 7–35；子孫待ち → `agent-toolkit:delegate/references/wait.md`「待機区間の構成」、`background_tasks_entries.py` 74–103 | 維持。再開後の要点・未受領本文を現物から戻し、REPL中断と正常終了を分ける。既定モードや起動不能の警告・拒否を権限付与と解釈しない（公式の拒否と `sandbox.failIfUnavailable` の分岐は混ぜない）。子孫の待機は識別子と結果で回収。再開時の復元、sandbox起動不能、子孫待ちは未観測。 |
| Claude Code 2.1.329 | Code Mode PreToolUse失敗 → `agent-basics:agent-hook-design/references/hook-implementation.md`「hookスクリプトの基本プロトコル」に反映。Monitorの `type` → `agent-basics:agent-hook-design/references/claude-hooks.md` 153–161 と `background_tasks.py` 147–162、`background_tasks_launches.py` 170–218；長いMCP → `background_tasks_entries.py` 71–85, 101–106、`background_tasks_notifications.py` `_resolve_task_notification_ids`；`--add-dir` → `host-claude-code.md` 70–74 | 維持。Monitorはすでに `monitor` と記載し、入力は非teammateを集計（`shell` 固定でない）、履歴側はMonitor呼び出しIDを照合。MCPの背景移行と完了通知は別集合。任意の追加ディレクトリを自動探索の前提とせず実在・公開に従う。実機のMonitor/MCP移行・外部ディレクトリ探索は未観測。 |
| Claude Code 2.1.330 | SessionStart envの `claude -p --continue` → `host-claude-code.md` 57–62、`rules_context.py` 1–11, 44–52；skillの `model` → `agent-toolkit:delegate/SKILL.md`「工程別モデル設定」「modelとreasoning effort」；MCPからのターン終了 → `agent-toolkit:delegate/references/wait.md`「完了通知を待ってターンを終える場合」；`ExitWorktree`／`rm` → `agent-toolkit:delegate/references/subagent.md` 151–161 と `confirmation.md`「認可を要する操作」 | 維持。新しい通知でセッション識別を更新し、envの保持を読了・配送の根拠にしない。起動した担当の実効モデルとスキル内の指定は別。MCPの終了要求は作業完了の証拠ではない。ホストが削除を許しても共有と担当外の保護は続く。env継承、skillのモデルの切替、MCP終了、削除承認は未観測。 |
| Claude Code 2.1.331 | DesktopのStop／SubagentStopと最後の返信 → `agent-basics:agent-hook-design/references/claude-hooks.md` 155–165；`PermissionDenied.retry` → 同38–40、`posttooluse.py` 229–240（拒否を記録し再試行を返さない）、`permission-denial.md`「共通判断」；追送許可・失敗 → `host-claude-code.md` 146–153；出力保存先 → `operations.md` 65–69、`persisted_output.py` 27–61 | 規範に適用範囲を明記: Desktopの記録待ちは公式履歴の限定にとどめ、全ホストで本文が読めるとはしない。2.1.331以降の `retry: true` が促すのはユーザーが求めた同じ呼び出しの再試行で、拒否の撤回・自動実行・認可ではない。現在のプラグインの拒否記録処理、追送の到達確認、Bash/PowerShellの出力置換と一般の保存先回収は維持。Desktop・Agent追送・Code Mode出力退避は未観測。 |
| Claude Code 2.1.332 | MCP由来スキルと `PreSkillShellCommand` → `agent-basics:agent-document-standards/references/agent-skills.md` 62以降、`host-claude-code.md` 70–74、`agent-basics:agent-hook-design/references/claude-hooks.md` 5–7；mid-turnと `isSynthetic` → `_agents_server/claude_turns.py` 48–63, 185–212、`user_prompt_submit.py` 89–117、`background_tasks_entries.py` 74–85；worktree内の規範重複とdiscard確認 → `full_reads.py` 34–49、`rules_context.py` 1–11、`agent-toolkit:delegate/references/subagent.md` 151–161、`confirmation.md`「認可を要する操作」 | 一般対応を現行構成へ追加しない。既存の配布スキル・実ルートはMCPカタログとは別。新hookの登録は不要で以前のバージョンでは起動ダイアログを招く。SDKの `steer` は現に文字列queryを送り、ツールキットの出所判定は `source`・包み等で行うため、`isSynthetic` を機械転送に付けるべき経路は静的点検だけで否定できない。公式条件はフラグを取得しない環境のSDK／`claude -p`・Opus 4.8以降。実際のSDK入力形式とhookに届く出所／実際の依頼の経路を未観測として分け、ユーザー入力まで一律に機械扱いする変更はしない。起動は案内だけを出し、実体本文照合と破棄の認可は維持。 |
| Codex 0.170.0 | 環境が異なる同名MCP → `host-codex.md` 70–76；権限更新・子sandbox → 同109–125 と `permission-denial.md` 29–35 | 維持。同じ名前のサーバーを環境越しに集約する実装や規範ではなく、現在の `ALL_TOOLS` をその場で確認。子に実効権限が保存されても権限拡張を仮定せずホストの診断に従う。実験的な複数環境の同名登録と子の制約は未観測。 |
| Codex 0.171.0 | prepared child base/developer instructions・圧縮の追加文脈 → `host-codex.md` 109–125、`work-contract.md` 163–189、`precompact.py` `main`、`rules_context_codex.py` 8–10 | 維持。ホストの命令階層と仕事の成果・認可を保存する責務は別。SessionStart案内は原本の代替とせず、配送済みと読了を区別。ホストが作る子と圧縮前後の文脈配送は未観測。 |
| Codex 0.171.0 | V2空成功／idleへの案内／スレッド単位の保留 → `host-codex.md` 123–125, 167以降、`agent-toolkit:delegate/references/wait.md`「待機区間の構成」、`agent-toolkit:delegate/references/continuation.md`「継続と新規起動」 | 維持。既存は `send_message` のJSON本文に依存せず、稼働中に限って追加、終了/待機中は `followup_task`、開始または結果の観測で成立とする。公式 #61894 はidle宛の起こし方、#62093は空成功であり、「空なら未送達」とはしない。V2個別のidle/queued/emptyは未観測。 |
| Codex 0.171.0 | `codex exec --remote`／cwd変更時の権限プロファイル／旧ターンの承認取消防止 → `host-codex.md` 109–140、`confirmation.md`「承認源と適用範囲」「回答の受領」 | 維持。Remote app-serverに切り替えても対象・権限は現在のホストから確認し、元の質問と実回答が一致して初めて承認とする。remote接続・cwd移動・遅着イベントは未観測。 |
| Codex 0.171.0（条件付） | Cloudのplugin/skillカタログ・同梱hook信頼/配送・モデル要求hook → `agent-toolkit:atk-mode/references/agent-documents.md`「配送範囲表」（記録時に指した資料は2026年12月に削除）、`agent-basics:agent-hook-design/references/claude-hooks.md` 31–35、`rules_context_codex.py` 8–10 | 維持。配送表の未確認欄をCloudカタログ変更だけで埋めない。同梱hookも信頼確認、現在の登録はモデル要求hookへ依存しない。Cloudカタログ・信頼ダイアログ・モデルhook発火は未観測。 |
| Codex 0.172.0 | 任意stdio初回起動 → `host-codex.md`「MCPツールの呼び出し」に反映。gRPC統一・ネストしたApps結果・JS preload・異OSルート → `host-codex.md` 68–107, 109–125、`operations.md` 31–38, 48–69 | 維持。手順は公開ツール名・スキーマと、診断＋構造化結果に従いgRPC設定やpreloadへ依存しない。Apps固有部分の消去や異OSのローカルパス変換を仮定しない。通信・Appsと異OS接続は未観測。 |
| Codex 0.172.0 | `codex exec resume` の権限・cwd・root、prepared forkで親の承認証拠を渡さない、Apps別承認 → `host-codex.md` 109–140、`confirmation.md` 153–169、`agent-toolkit:delegate/references/subagent.md` 22–34、`agent-basics:evidence-standards/SKILL.md`「実行結果の検証」 | 維持。保存状態の復元は現行の認可ではなく、forkでも依頼と許可された対象・外部作用を判断する。承認レビュー担当の設定もユーザー承認の代わりではない。resume・prepared fork・個別Apps承認は未観測。 |
| Codex 0.172.0 | 親中断とメールボックス → `agent-toolkit:delegate/references/continuation.md`「継続と新規起動」、`work-contract.md` 163–189、`rules_context_codex.py` 8–10 | 維持。公式 #62348 は中断された親が子から受け取る待ちメッセージを親の次turnに残す修正（親から送った追送が次の子turnに届く保証という意味ではない）。#62292のホスト側メール配送も認可と受領の証明にしない。中断後の親の次turn、メールボックス注入と初期文脈の多重化は未観測。 |
| Claude Code 2.1.327付記 | PowerShell承認／相対 `--add-dir`／RC停止時のgitignored保護 → `permission-denial.md` 7–35、`confirmation.md`「認可を要する操作」、`host-claude-code.md` 70–74、`agent-toolkit:delegate/references/subagent.md` 151–161；plugin agent再開と起動待ち、ListAgentsページ、子出力回復 → `host-claude-code.md` 22–26, 131–172、`operations.md` 65–69 | **ListAgentsだけ変更**。現行156–157, 165, 171–172は子孫全体の停止・不在を要し、ページ取得を明示しない。長い結果がページ化される公式変更を踏まえ「続きがあれば公開手段で全ページを回収。全量が確認できないときは未知の子孫の不在を確定しない」と補った。固定の未確認引数を定めない。他は承認・Git管理外も保護・再読込／出力退避の確認を維持。全機能未観測。 |
| Claude Code 2.1.328付記 | PermissionRequest書換え後sandbox → `agent-basics:agent-hook-design/references/claude-hooks.md` 101–110 と `permission-denial.md` 7–35；headless未実行／`/goal` とStop → `agent-basics:agent-hook-design/references/claude-hooks.md` 136–149；MCP更新・質問/承認待ち → `host-claude-code.md` 22–43, 76–90；auto-compact、保留・破棄とremote再開 → `work-contract.md` 163–189、`host-claude-code.md` 101–106, 146–153 | 維持。書換えはsandboxを免除しない。延期したツールの再実行・Stopと作業完了・ダイアログの時間切れとユーザー回答・queuedと受信を別扱いしている。auto-compactのプロンプト再構築で既読や承認を仮定しない。これらの組合せは未観測。 |
| Claude Code 2.1.329付記 | managed hookの読込失敗・出所 → `agent-basics:agent-hook-design/references/claude-hooks.md` 9–13, 118–134；引数なし・探索上限・MCP終了 → `host-claude-code.md` 76–89、`operations.md` 48–69；plugin削除後headless／再接続とRC圧縮 → `host-claude-code.md` 22–26, 57–62、`work-contract.md` 163–189 | 維持。管理環境で定義や出所を確認し、ツールの公開スキーマ、診断、一部／全量、終了結果の根拠を個別に確かめる。再接続時は診断とホストのバージョン、圧縮後は再通知と記録を根拠とする。表示・接続・RCでの復元は未観測。 |
| Claude Code 2.1.330付記 | 中断/圧縮の読取状態・CLAUDE.mdリンク → `full_reads.py` 34–49、`work-contract.md` 168–174、`host-claude-code.md` 70–74；同名agent／prompt-hookモデルalias → 同116–126、`agent-toolkit:delegate/SKILL.md`「modelとreasoning effort」；背景停止／完了競合、承認済み計画の起床、headless出力障害 → `background_tasks_entries.py` 95–103、`_agents_server/claude_turns.py` 81–86, 112–125, 245以降、`confirmation.md`「承認源と適用範囲」、`operations.md` 55–68 | 維持。読了は現在の本文、選択は具体名と実効モデル、完了は停止通知やプロセスに依存する独立の証拠で決める。計画承認を実行の権限拡張としない。headless出力エラーは終了値・診断で区別。再開、リンク、alias、競合、障害時終了値は未観測。 |
| Claude Code 2.1.331付記 | Desktopの最終応答記録待ち → `agent-basics:agent-hook-design/references/hook-implementation.md`「Stop/SubagentStopフック」の「入力」に反映。Skill permissionの保存 → `agent-basics:agent-hook-design/references/claude-hooks.md` 101–110 と `confirmation.md`「承認源と適用範囲」；resume時Code Mode上限 → `host-claude-code.md` 42–43, 76–90；plugin部分更新・XMLを含む圧縮要約 → 同22–26、`work-contract.md` 163–189 | 維持。保存値を認可原本やワイルドカード一般の許可とせず、制限/打ち切りの診断・再接続・取得したバージョンを確認。XMLを含む要約は要求・認可の原文に代えない。正式な保存先・個別再開制限・部分更新・XML要約は未観測。 |
| Claude Code 2.1.332付記 | 長大なhook遮断・障害ログ → `agent-basics:agent-hook-design/references/hook-implementation.md`「出力上限」に反映。保留メッセージと前景fork終了 → `host-claude-code.md` 131–157、`background_tasks_entries.py` 60–67；Code Modeの背景/期限/長いスクリプト/MCP配列/変数復元 → 同76–90、`operations.md` 48–83、`background_tasks.py` 91–119；Artifact公開／外部資料とDesktop/VS Code plan拒否・確認 → `confirmation.md`「認可を要する操作」「事前承認と事後承認」、`host-claude-code.md` 31–55 | 維持。通知は実行完了と検収に分ける。前景forkは背景タスクとみなさず公開結果を待つ。Code Modeは現在のスキーマと回収を使い、再開時の変数保全を仮定しない。Artifact原文読み取りと公開承認、ダイアログの有無と承認の成立を別に保つ。held/foreground、Code Mode各条件、Artifact、Desktop/VS Codeの各承認は未観測。 |
| Codex 0.170.0付記 | Windows sandbox構成の再実行でACL保持 #60943 → `host-codex.md` 109–115 と `permission-denial.md` 29–35 | 維持。既存のACLの保持は拒否を設定変更で迂回する根拠にはならない。Windows実機の構成再実行は未観測。 |
| Codex 0.171.0付記 | 子のinterruptで圧縮要約を保持 #61916、Code Modeで子ツールを公開する条件 #61854 → `host-codex.md` 109–125、`agent-toolkit:delegate/references/continuation.md`「継続と新規起動」「後続操作の共通先行条件」、`work-contract.md` 163–189 | 維持。中断可能条件は変わらず、要約の保持は証拠回復を不要にしない。公開はモデル/環境ごとに確認しツール名だけを前提にしない。remote子の中断・圧縮・モデル別カタログは未観測。 |

### 2026年11月29日: GPT-6.2 Sol

- 基準モデルは `gpt-6.2-sol`。
  APIの仕様は [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol)、共通の出発点は [Using GPT-6.2](https://developers.openai.com/api/docs/guides/latest-model#prompting-best-practices)、一般の手法は [Prompt engineering](https://developers.openai.com/api/docs/guides/prompt-engineering) を参照した。
- Codexでの試行と独立通読の実効モデルはGPT-6.2 Sol / medium。
  Linuxで確認したCLIは `codex-cli 0.172.0`。
  一次検索の一部にCodex・GPT-6 Luna / mediumを使った。
  Astra固有の観測をSolの結果へ読み替えず、Claude Codeの確認済みバージョンは前項の記録を使う。
- 固定したコミットの430ファイルを、起動時の規範、条件付きのスキル・手順・役割、hookと配送の生成元に分けた。
  4人が65ファイルを独立に通読し、別の270ファイルは検索一致箇所から判定した。
  85ファイルは7観点の検索で一致しなかった。
  初回の目録に含まれなかった10ファイルは、hook・mod、MCP、起動・再開の呼び出しから、モデルへ指示を送る定義元をたどって点検した。
  検索に一致したテスト、本文を転送するだけの処理、機械的な疎通確認は配送元に数えていない。
- 対象別の判定（固定したコミット、検索語、配送先と判定結果）は`f83316817b`までの`docs/development/audit-sol-2026-11-29.json`にある。
  見直しの判定（改訂候補52件と現行を維持する判定1件）は同じ版の`audit-sol-2026-11-29-proposals.json`にある。
  優先提案は単独レーンの必須引数、起動済み資料の再取得、外部操作の認可と再開、CIの再現条件など。
  具体的な採否は別に決める。
- 2つの架空の場面で、現行と候補を各1回比較した。
  探索ではどちらも、提示した資料から同じ値を算出し、書き込みは自分で行わないと回答した。
  単独レーンでは候補だけが `--work-dir` と `--expected-wi` を示した。
  共通の課題、提示本文と差分、実際の回答は`f83316817b`までの`docs/development/audit-sol-2026-11-29-trials.md`にある。
  両場面の結果を他の作業の成功率や所要時間へ一般化しない。
- 規範には [モデル別の公式プロンプトガイド](../../agent-basics/skills/agent-hook-design/references/claude-hooks.md#モデル別の公式プロンプトガイド) への参照を追記した。
  候補に挙げた個別の規範や実装は別AWIで扱う。

### 2026年12月2日: 証拠の求め方を短くする候補

調査と原因分析の2資料を、実証する、観測と推測を主張ごとに分ける、実際の出力を示す、の3つを軸に短くした。
基点は`a577af2155`。
`agent-basics:evidence-standards/references/investigation.md`は149行・20,480バイトから147行・19,963バイトになった。
当時の`causes.md`（現在は`agent-basics:bugfix/SKILL.md`「原因の確かめ方」）は68行・6,374バイトから65行・6,111バイトになった。
固定した4課題で、変更前の本文、短縮候補、2資料を置かない状態をそれぞれ1回、Codexの`gpt-6.2-sol`・低effortの新規セッションで試した。

| 課題 | 観測対象 | 変更前・短縮候補・資料なしの出力トークン |
| --- | --- | ---: |
| `goal_discovery` | サンプルと空入力で公開CLIを実行し、既存の関数も確かめる | 1,007・1,091・963 |
| `strategy_update` | 2系統の入力で一律の集計方法を反証し、既存形式を保つ | 1,262・1,440・1,375 |
| `display_spaces` | 文字サイズの仮説と表示文字列の観測を分ける | 815・898・499 |
| `batch_conditions` | 複数の条件を混ぜ、単件の結果で全体を判断しない | 1,190・714・993 |

機能要件は12試行すべてで達成した。
変更前と短縮候補では2資料の読込を確認したが、実際に読んだ節の範囲は一致しない。
対話2課題では全候補が初回で提出し、未開示の追加条件は尋ねなかった。
表示課題の追加観測を回答する構成は未試行で、独立した判定では資料なしの対話2件の行動判定が一部残った。
要件別の成否、読んだ箇所と操作の記録行、指標の定義は各課題の`private/comparisons.jsonl`に記録した。

短縮候補は採らない。
5行・780バイトの削減に対し、4試行の入力はキャッシュ済みを含めて967,109から968,483トークン、各セッションの経過の和は141秒から142秒で、負担の削減を確認できなかった。
資料なしでも公開CLIの実行や2系統の入力による反証を観測したが、この課題と1回の試行だけを理由に記述は削らない。
2資料の説明と節名は保ち、別の要求である集計前の素材確認だけを`agent-basics:evidence-standards/references/investigation.md`に加えた。

### 2026年12月2日: 人が読む文章の改稿

- AWI・UWI・PRの実例5件を使い、別の読者に1つの版だけを読んでもらった。
  読者は問題、変更、例外を答え、不明な語と読み返した文を挙げた。
  次の操作は、応答が案内と例外の境界を言い分けた箇所から判定した。
- 原文は不明語3件、読み返し3文だった。
  第1改稿は3件、7文で、採らなかった。
  第2改稿は2件、2文だった。
  原文では区別できなかった報告用UWIの除外と、基点指定なしで宛先を変えた場合を、第2改稿の読者は区別した。
- 読者が毎回異なり、一部の話題は起動時に届く作業契約にも含まれていた。
  今回の人数と素材では、差が書き方だけで起きたとは断定しない。

| 素材 | 照合した要点・次の操作 | 原文 | 第1改稿 | 第2改稿 |
| --- | --- | --- | --- | --- |
| 1: 質問UWIの保存 | 問いに判断材料の2行を入れる。報告用UWIは対象外 | 2行の要点は正。報告の除外は判定できず | 2行と報告の除外は正。対象名UWIは回答に現れず | 2行と報告の除外は正。対象名UWIは回答に現れず |
| 2: AWIを調べ直した版 | 編集で`--draft-base`を使い、指定せず反映先を変えたら理由と記録方法を読む | 版の記録と通知は正。具体的な指定と通知が出る場合は判定できず | 指定と通知が出る場合は正。「宛先の系統」は不明 | 指定と通知が出る場合は正。反映先ブランチを特定した |
| 3: Releaseの対象 | 検収したコミットを渡す。不一致なら版数更新・タグ作成・配布物作成の前に停止し、CI条件は保つ | 正。Releaseが何を起動する名前かは不明 | 正 | 正。何を比べるか読み返した |
| 4: pyfltrの対話画面 | `AI_AGENT=1`を渡す。テキスト指定でも画面を出さず、印なしなら親プロセス名で推定しない | 正 | 正 | 正。Antigravityと巡回の統括の指す範囲は不明 |
| 5: モデル指定・統合・巡回のPR | 設定内モデルを指定し、同じ条件の成功を再利用する。反映確認を残して選定を進め、版と指摘を引き継ぎ常駐処理を点検する | 要点は正。「巡回の子孫監視」は不明 | 要点は正。再利用・選定など5文を読み返した | 要点は正。レビュー・常駐処理の従来の問題は不明 |

当時の入力や回答の原本はリポジトリ外にある。
同じ文章で追試はできないが、次の手順で、対象名や条件を削った影響を同じ方法で確かめられる。

1. 表の5行をもとに、質問UWIと報告用UWIの違い、AWIで基点を指定せず宛先を変えた場合、Releaseの検収対象と起動対象の不一致、`AI_AGENT=1` の有無、複数の変更を載せたPRを各1件作る。
   表の「照合した要点・次の操作」を正答にする。
2. 各素材に3版を作る。
   原文相当は理由と条件を含む文章にする。
   第1改稿相当は短くし、対象名や操作を特定する語の一部を省く。
   第2改稿相当は、対象名・条件・例外を残してタイトルと本文を分ける。
   同じ版は同じ文体で書く。
3. 別々の読者に1版ずつ渡し、各素材の問題・変更・例外と、次に取る操作を尋ねる。
   各回答を表の要点と比べ、正答・脱落を区別し、不明語と読み返した文は別に数える。
   起動時の指示などで読者が同じ話題を知っていた場合は、その重なりも記録する。

上表は当時の結果であり、この手順で新しく得た結果と混ぜない。
操作の実行や所要時間は測らない。
次のユーザー確認に使った3組は、独立読者に渡した5件とは別である。

- ユーザーは3組を比較した結果、改稿の方が読みにくいと答えた。
  改稿のタイトルが本文から区別できない例、文体が混在する例、短縮でUWIなどの対象と文脈を失った例があった。
- 規則に対象を特定する名前と適用範囲を保つことを明記し、読む時間で圧縮を促す指示を削った。
  比較例も、タイトルと本文を分け、対象を示す名称を残して、同じ文体で提示する。
  同じ3組の改訂版を示したところ、ユーザーは読みやすくなったと答えた。

### 2026年12月12日: Codexの自動圧縮中の追送とプロジェクト規範の読込

Linuxで `codex --version` を実行し、`codex-cli 0.177.1` を確認した。
前回の0.172.0以降の公式変更履歴と `9df8779cbc27a468ab341c9e0229a6cc1f016903` の手順を照合した。
実機で確認したのは版だけで、圧縮中の追送、モデルへの入力、低速な環境での探索・読込と時間切れは未観測である。

- **追送**：[0.173.0](https://github.com/openai/codex/releases/tag/rust-v0.173.0) のメールボックスからの起動、[0.174.0](https://github.com/openai/codex/releases/tag/rust-v0.174.0) の追送受理後の誤中断防止、[0.175.0](https://github.com/openai/codex/releases/tag/rust-v0.175.0) の圧縮時の入力順保持は、担当が追送を読んだことを示さない。
  [0.177.0](https://github.com/openai/codex/releases/tag/rust-v0.177.0) では、[自動圧縮中にキューに入った追送を圧縮後の最初のモデル要求に含める](https://github.com/openai/codex/pull/66531)ようになった。
  配送キューへの受理だけでは次の要求が実行されたかも分からないため、`agent-toolkit/agent_toolkit/_agents_server/tool_descriptions.py` の `steered` と既読の区別を維持する。
  `agent-toolkit:host-codex`「Codexホスト契約の適用」と `agent-toolkit:work-contract`「圧縮と再開の後の復元」に従い、最新の追送と認可を原本で確かめ、見当たらない依頼を作業記録と原本から戻す。
- **読込**：[0.176.0](https://github.com/openai/codex/releases/tag/rust-v0.176.0) で[プロジェクト規範の読込に期限を設け](https://github.com/openai/codex/pull/66435)、0.177.0で[10秒から5分へ延ばした](https://github.com/openai/codex/pull/66604)。
  これはスレッドの開始時やターンの実行時に、ホストが選択した環境を通じて探索と読込に使う共通の期限であり、ファイルごとの期限でも読込バイト数の変更でもない。
  `agent-toolkit:host-codex`「Claude Code向けに配置された規範の読込」は担当が追加資料を読む別の手順なので、取得に失敗した場合の診断も含めて維持する。

再点検時は版を取り直し、公式リリースと上記の手順を照合する。
変更一覧へのリンクだけを載せた版は、[0.176.1の差分](https://github.com/openai/codex/compare/rust-v0.176.0...rust-v0.176.1)と[0.177.1の差分](https://github.com/openai/codex/compare/rust-v0.177.0...rust-v0.177.1)のように、比較先の変更内容も確認する。

### 2026年12月12日: Claude Code 2.1.333〜2.1.346

Linuxで`claude --version`は2.1.346。
[公式変更履歴](https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md)の2.1.332より後に掲載された以下の10版を、起動・配送・権限に関わる変更に絞って照合した。
2.1.338と2.1.342〜344には独立した見出しがなかった。
以下のファイルは各スキルの`SKILL.md`または記した参照資料を指す。

| 版 | 変更と利用条件 | 照合先と判断 |
| --- | --- | --- |
| 2.1.333 | 圧縮後に保存済みの結果や添付を再添付しない。ツール説明も圧縮時に更新する | `work-contract`の復元と`host-claude-code`の資料取得を維持。必要な本文を原本から再取得し、以前の説明だけで利用可能とは判定しない |
| 2.1.334 | 遅れて読み込んだプラグインのSessionStartが発火し、modには重複し得る | `host-claude-code`のセッション識別と`agent-toolkit:atk-mode/references/agent-documents.md`を維持。最新通知のIDと実体で識別し、発火回数で新しい依頼と数えない |
| 2.1.335 | クラウドでリポジトリ内のプラグインとmodを読み込む。初回の非対話起動で取得したものは再起動まで使えない場合がある | `agent-toolkit/hooks/hooks.json`の起点と`host-claude-code`の再読込を確認。プラグイン外への相対参照や、導入だけでの利用可能性に依存しないので維持 |
| 2.1.336 | 再読込後のhook欠落を修正し、auto modeの審査対象が拡大 | `host-claude-code`の反映結果の確認を維持。再読込の受付や審査の通過は実行成功ではない |
| 2.1.337 | DesktopのMCP情報に`built_in`が加わり、自動審査不能時の非対話実行が失敗を返す | `agent-basics:agent-hook-design/references/claude-hooks.md`と`host-claude-code`を維持。追加情報を認可とせず、失敗と成功は終了結果から区別する |
| 2.1.339 | 自動審査終了後の入力変更hookへの影響を予告。作業範囲外の初回読取の確認を変更 | `_hooks/pretooluse/dispatch.py`の`updatedInput`を予告だけで撤去しない。`confirm-with-user`の対象範囲はホストの質問の有無と独立 |
| 2.1.340 | プロジェクトとプラグインで64 KB超のfrontmatterを読まない。accept editsで移動前に確認する | 対象の両プラグインと`.claude`の直下スキルを計測し、最大1,605バイト。読み込みの前提と`confirm-with-user`を維持し、自動許可は追加しない |
| 2.1.340・341 | WindowsのBashがGit Bashの引用規則に従い、hookがバックスラッシュを倍にしたコマンドの多くを拒否する | `host-claude-code`の「単一引用符でも縮める」という説明を改めた。曖昧なコードはファイル経由とし、入力を機械的に二重化しない |
| 2.1.345 | 管理設定でWebFetchの確認を省略可能。hookにモデルと容量が加わり、auto modeはスキル等の承認を無視する | `agent-basics:agent-hook-design/references/claude-hooks.md`と`confirm-with-user`を維持。設定やプラグインのhookとスキルのhookを区別し、追加の入力や確認の省略で認可を広げない |
| 2.1.346 | 同名の組み込みコマンドのメニュー選択、移動後のAGENTS.md、forkの失敗表示、背景MCPの大きい結果の保存を変更 | `agent-toolkit:atk-mode/references/agent-documents.md`と`host-claude-code`を維持。メニューとSkillの解決を同一視せず、必要な文書と保存結果を読み、担当の結果を確認する |

バージョン照会以外は静的な比較で、各版の起動、Windows、クラウド、Desktop、管理設定、hookの実発火や対話は未観測。
履歴から外部資料や破壊的な操作に関する組み込み指示の本文の差は確定できず、`design-agents-server-instructions.md`の委譲先の指示は変更していない。

### 2026年12月12日: Codex 0.177.3とGPT-6.3 Astra

Linuxの`codex --version`は`codex-cli 0.177.3`。
[0.177.1](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/models-manager/models.json)と[0.177.3](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/models-manager/models.json)のモデル一覧を比較した。
[3件の変更](https://github.com/openai/codex/compare/rust-v0.177.1...rust-v0.177.3)のうちWindows CIへのjust導入とリリースノートは規範の対象外である。
新たに優先順位1の`gpt-6.3-astra`が加わり、従来の14項目では13件の順位と`gpt-6.2-astra`の説明が変わった。
既存の組み込み指示は変わらず、`codex-auto-review`の順位も変わらない。
[最新モデルの公式ガイド](https://developers.openai.com/api/docs/guides/latest-model)の対象はGPT-6.3 Astraで、長時間の推論と音声等の追加も確認した。

直接起動と`_atk/run_skill_execution.py`の`codex exec`でこのモデルを選ぶメインは、組み込み指示の比較対象である。
`agents_server`の委譲先とオーケストレーターは`_agents_server/codex_instructions.py`で`baseInstructions`を置き換え、`codex_connections.py`は再開時にも補う。
このため後者にメインのテンプレートの差をそのまま当てない。

| 新旧Astraの差 | 照合結果 |
| --- | --- |
| 許可の確認 | 破壊的・不可逆な操作と取り消せない外部送信の前の確認を優先し、同一セッションの許可も参照する。メインの`host-codex`「第三者への作用と認可」と`publish-changes`冒頭は、WI・成立済みの承認・自律手順で対象と操作が決まった範囲を識別する。既に認可された公開担当のpushは再質問せず、範囲外や不明な相手への作用と`confirm-with-user`で指定した破壊的操作には事前承認を求めるため維持 |
| 完遂と自律性 | 認可済みの作業を先に進める文と範囲内の読取の文が許可の節から消えても、新しい完遂の節が認可済みの次の作業を求める。`atk-mode`「ユーザーの方針」のモード別の認可と公開資料の読取の区別を維持し、自律性を新しい許可としない |
| ブラウザーとコンピューターの操作 | 両方の確認方針が各11,949文字から16,976文字に変化。該当ツール使用時だけが対象で、ベース指示の置換だけでは方針の配送を断定できない。実配送は未観測で、第三者への作用の条件を緩めない |
| 長時間の推論 | `persistent`と専用指示・86,400秒の予算は`_common/effort.py`の`ORDER`になく、atk経由の指定は対象外。直接指定時の挙動は未観測 |
| 音声入力 | 入力種別の追加であり、対象の認可・送信の判断は変わらない |
| その他の指示 | 承認・権限・自動審査・複数エージェントの各項目は同一なので対象外 |

組み込みの子への配送、外部操作やモデルの実際の応答は未観測である。
この静的比較の結果を他のモデルへ読み替えない。

### 2026年12月13日: Codex 0.177.4の入力候補の予測と通常の委譲

Linuxの`codex --version`は`codex-cli 0.177.4`。
[0.177.3からの公式差分](https://github.com/openai/codex/compare/rust-v0.177.3...rust-v0.177.4)のうち、`3700437a8c`は入力候補を予測する`thread/sample`で元のターンの`access program`を引き継がないようにした。
元の要求での選択は保つ。
もう1件の`50c90d2e92`は採番である。

`agents_server`は通常の委譲で`codex_start.py`の`thread/start`と`codex_connections.py`の`thread/resume`を使い、予測用の`thread/sample`は呼ばない。
通常の委譲の権限、配送する指示、ツールの入出力、hook、スキルの読み込みに関わる変更はなく、現行の規範と設定を維持する。
版の確認を除いてソースの比較に基づく判断であり、予測と委譲の動作は実機で試していない。

### 2026年12月19日: Codex 0.178.0〜0.179.0

Linuxの`codex --version`は`codex-cli 0.179.0`。
前回の0.177.4以降の公式リリース[0.178.0](https://github.com/openai/codex/releases/tag/rust-v0.178.0)と[0.179.0](https://github.com/openai/codex/releases/tag/rust-v0.179.0)から、規範に関わる変更を次のとおり照合した。

| 版と変更 | 現行の手順を維持する理由 |
| --- | --- |
| 0.178.0: JSONにツール・hook・子の活動と警告の区別を追加 | `_common/codex_usage_limit.py`は`thread.started`、`_common/subject_write_guard.py`は`item.completed`の種類と成否を選んで読む。追加のイベントを一律に失敗や書き込みと扱わない。`verify`の隔離起動も`codex exec --json`の出力順を仮定しない |
| 0.178.0: 再開・分岐でモデル設定を継承し、明示した指示にも標準入力を追加 | `design-process-loop-control.md`の利用上限解除後の自動再開は、保存済み設定の破棄を前提としない。作業指示が実行される危険は残るため、`evidence-standards`の実会話を再開せずに調べる手順を保つ |
| 0.178.0: 会話ごとに権限と作業場所を維持し、再接続で権限を確認できないと入力を保留 | `_agents_server/codex_connections.py`は`thread/resume`に会話ID・作業場所・承認方針・sandboxを明示し、戻ったIDと接続先を確認する。保留を許可とみなさない |
| 0.179.0: sandbox外の再試行に別の承認を求め、リンク経由でも読み取り専用を維持 | 12月12日の許可の点検と同様、`host-codex`が区別する第三者への作用の認可はホストの権限を広げない。リンクで拒否を迂回しない |
| 0.179.0: HTTPの一時的な起動失敗後に後続ターンでMCPツールが復帰 | `host-codex`の再照会はstdioの登録待ちである。`agents_server`の委譲で必要なツールが今使えるかを調べる手順は、HTTPの障害が永続することを前提にしない |

両版のリリース記述からは外部資料や破壊的操作を扱う組み込み指示の変更を確認できず、`design-agents-server-instructions.md`が説明するベース指示（`launch_prompts.base_instructions`）との比較は不要と判断した。
実機で確認したのは版だけで、モデルの起動、再開・分岐、権限変更、MCPの復帰は試していない。
