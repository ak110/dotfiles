# セッション状態ファイルとフラグ：確認・操作スキル系

各状態の共通の設計、生存期間、排他、継承は`docs/development/internals-session-state-common.md`にある。

## 確認・操作スキル系

`pretooluse/operation_skills.py`の`written_paths`は、終了工程の成果作業とWI受付の編集境界の観測で共有する。
`is_verification_operation`は検証・CIの実際の失敗を観測する対象を選ぶ。
`full_reads.py`の全文取得の判定は退避出力の回収、レビュー返却の受領、スキルの`SKILL.md`の読取による起動の観測で共有する。

- `operation_skills_observed`: 主体とスキルごとに、スキルの起動の最後の1件だけを保持する。
  対象は`agent-basics:bugfix`、`agent-toolkit:intake-request`、`agent-basics:fetch-sources`、`agent-toolkit:draft-wi`である。
  `agent-basics:fetch-sources`の記録は、PreToolUseのX投稿の取得の案内（`fetch-sources-x-post`）が呼出主体ごとに参照する。
  PostToolUseが`Skill`（REPLの`tools.Skill`は`tool_use_id`が`repl_`の内側の呼び出しとして届く）と、`SKILL.md`の現在の全文を返した読取（Codexなど）を記録する。
  値は起動時点の直近のユーザー発話の`uuid`（Claude Codeのメインだけ）とセッション記録の長さ（バイト）で、是正の後か作業の起動の後かの判定に使う。
  SessionStartの`clear`・`compact`で主体ごとに消し、`## 原因分析`の案内（`bugfix-root-cause`）と`draft-wi`を経ないAWIの保存の案内（`draft-wi-unread-add`）を次の文脈で1回出せるようにする。
- `skill_launch_notices`: `skill_launch_advisor.py`が案内済みの対象を保持する。
  `correction`は是正の案内を出した直近のユーザー発話の`uuid`、`intake`は案内を出した`add-awi-by-user`の起動（`named_work_origin`と起動入力）である。
  PreToolUseとStopで同じ値を使い、同じ発話・起動へ2回目を出さない。
  是正の案内はPreToolUseの度にセッション記録の末尾1MiBを読むため、JSONの解析の前に「分類」と「是正」のバイト列で対象を限定する。
  Codexは対象外とした（2026年12月6日の確認）。
  Codexで応答本文を受け取るhookはStopの`last_assistant_message`だけで、CodexのStopは`hookSpecificOutput`を受理せず（[Stopの監査記録](audit-records-hooks-lifecycle.md)）、`stop.py`はCodexの非遮断の通知をユーザー向けの`systemMessage`へ回している。
  モデルへ届けるには`decision: "block"`で継続させるしかなく、遮断しない案内という要件と合わない。
  ツール呼び出しの間の応答本文はPreToolUseの入力に含まれない。
  原因分析の記述の案内と`add-awi-by-user`の案内は、Codexでも同じ判定で出す。

- `verification_bugfix`: 検証・CIの実失敗を観測した主体ごとに、最後の失敗のtool_use_idと案内待ちの印を保持する。
  PostToolUseが失敗を記録し、次のPreToolUseで案内待ちを排他消費して一度だけ原因分析を促す。
  起動成功、分類、報告書式、読取方式は追跡せず、送達やStopを遮断しない。
- `termination_evidence`: `agent-toolkit/agent_toolkit/_hooks/termination_evidence.py`が、作業の対象と判断の根拠を作業単位で保持する。
  PreToolUse、PostToolUse、UserPromptSubmitが、成果作業、未完了の呼び出し、人間の原入力を更新する。
  完了手順書の全文取得・digest・圧縮後の読込資格・省略資格は保持しない。
  解決済みの呼び出しや入力は更新のたびに除外し、バージョンや形式が合わない値は診断を残す。
  別の会話から継承した値は`session_id`の一致を確認してから使う。
  - 作業の名指し: `named_work`はユーザーの明示の起動（`/atk-mode <作業>`か`/<作業>`）だけで上書きし、エージェントによる対象スキルの起動（`implement`の手順が使う`add-awi-by-user`など）では変えない。
    `implement`の保留解除と`add-awi-by-user`・`process-user-comments`のWIの保存・更新の後の完了報告の案内（`completion_guidance.py`）、WI受付の編集境界の通知（`intake_edit.py`）、完了報告の後の自動終了の要求（`completion_exit_gate.py`）が使う。
    `named_work_origin`は`named_work`を記録した時点の記録のパスと長さ（バイト）を保持し、完了報告の後の自動終了の要求（`completion_exit_gate.py`）が、名指しした作業がその後に完了報告で終わったかを確かめる起点に使う。
    `named_work_input`は名指しした起動入力の`inputs`の参照で、`skill_launch_advisor.py`が起動入力のURLの有無を確かめる。
    圧縮しても参照先の入力を残す。
  - 成果作業: 成功した対象スキルの開始、自身のリポジトリ編集、計画・WIの保存、commit・pushを`deliverables`へ記録する。
  - 作業の対象: 観測したリポジトリのルートを`repositories`へ、成功した編集の相対パスを`edits`へ記録する。
    Gitの`-C`、シェルの移動先と静的に確定した書込先を使い、所属不明は`null`で保持する。
  - 待機: `async_targets`と所有者を確かめ、有効なCLI待機と観測義務を区別する。
    待機が解消したら`pending_work`は残る作業へ戻す。
  - 判断: 中止・置換・開始・再開は人間の原入力、技術的不成立は同じ作業の実失敗、待機は所有する委譲先か未回答UWIを根拠にする。
    `publish_scope`は元の指示入力または適用済み認可から確定した公開範囲を保持する。
    記録手順は`agent-toolkit:report-to-user/SKILL.md`「終了方法の分岐」と`agent-toolkit:confirm-with-user/SKILL.md`に従う。
  - 元の入力: `last_human_input`は機械通知後も人間の原入力を保持する。
    同じターンIDを持つ別の通知で本文と由来を上書きしない。
    ターン途中の`queued_command`は`transcript_path`の`queued_offset`から取り込み、`origin.kind=human`だけを人間入力にする。
- `queued_utterance_notices`: `queued_utterances.py`が、ターンの途中の発話の通知のための記録のパスと読取位置（バイト）を保持する。
  UserPromptSubmitが記録の長さに合わせ、PostToolUseが人の`queued_command`を読んだ位置まで進める（記録の解釈は`termination_evidence_state.read_queued_commands`を`queued_offset`と共有する）。
  位置がない会話では遡らずに今の長さから始め、記録を読めなければ位置を進めない。
  発話ごとの重複抑止は`notice_fingerprints`の`source_uuid`で行う。
    `--context`は現在の`session_id`と`work_id`を返し、人間入力を観測した場合だけ`input_id`と`quote`へ値を入れる。
    状態がない、別会話の状態か従来形式である、現在のメインでない、作業も原入力もない場合は取得を拒否する。
