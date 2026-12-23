---
name: delegate
user-invocable: false
description: >
  作業を委譲するか決める時、委譲先を起動・待機・受領・継続・交代する時、モデルを選ぶ時に使う。
  委譲先として起動された担当も使う。
---

# 委譲

## 目的

独立コンテキストでの検収・並列化・モデル使い分けの利点が引き継ぎ費用を上回る場面で作業を分担し、委譲元が認可・調整・終了回収・検収の責任を保って成果の品質と速度を高める（原則6・7）。
待機は`agent-toolkit:delegate/references/wait.md`、継続と交代は`agent-toolkit:delegate/references/continuation.md`を参照する。
委譲先の共通契約は`agent-toolkit:delegate/references/subagent.md`を参照する。

## 主な手順

### 要否判定

独立検収・並列化・大容量調査の隔離・工程別モデルの使い分けの効果を総費用と比べる。

#### 委譲単位の確定

成果を個別に検証でき、書き込み先が競合しない単位で分ける。
追加調査や修正は既に文脈を持つ担当の継続を優先する。
既存不良の原因調査だけを切り出す役割`defect-investigation`の契約は`agent-toolkit:delegate/references/investigation-delegation.md`を参照する。

#### コンテキスト消費が大きい調査の切り出し

原文判断と切り離せる広域検索や収集は`explore`等へ切り出し、切り詰められた出力は原本で確かめてから結論を統合する。

### 実行手段

標準では`agents_server`の`start`（役割ありは`task`、単発は`explore`・`shell`・`write`、自由本文は`delegate`）と終了待機の`atk agents wait`を使う。
ホスト組み込み（Claude Code `Agent`・Codex `spawn_agent`）への代替は、`agents_server`非対応・全候補上限での`start`失敗・専用agent定義・ユーザー明示・fork条件充足時に限定する。
Codex CLIを直接起動する時は標準入力待ちを防ぐため`< /dev/null`等で標準入力を閉じる。

### 会話を引き継ぐ委譲

独立コンテキストレビューでは決して会話を引き継がない。
既読文脈の大半を要し、同一モデルで完結し、役割文書にも工程別モデル設定にも当たらない作業でだけ、ホスト標準のforkを選べる。

### 依頼文と起動入力の形式

#### 委譲プロンプトの構成

1行目を命令文（役割代替時は`<役割文書絶対パス>の手順を実行せよ。`）、2行目以降を`<項目名>: <値>`とし、作業ツリーで修正した未配布資源を使う時だけ`是正済み資源:`を添える。
ユーザー発話の逐語は`forwarded-user-input`タグで囲み、未検証の推定には`未検証`を明記する。

#### 送信

対象・権限・完了条件・絶対パス入力をそろえて`start`を発行する（`whole_contract_path`は全体作業契約がある場合のみ渡せばよく、省略可能である）。
読み取り専用の担当に所見や指摘の記録も頼む時は、書き込みを禁じる対象（作業ツリーなど）と、書いてよい記録先（managed-temp内の絶対パス）を並べて書く。
記録先を用意しない時は、返却の本文だけで受け取る。
`引き継ぎ記録先`は、渡さなければサーバーが用意する。
置き場所を決めておく必要がある時だけ、managed-temp配下の絶対パス（初回`（新規）`、後任`（継続）`）を渡す。

#### `<役割名>.parent.md`を持つ委譲の起動

起動準備では`<役割名>.parent.md`（または`atk run-script delegation-prompt -- --kind inputs <役割名>`）で入力を確認し、コンテキスト節約のため相手の`<役割名>.subagent.md`は先読みしない。

#### 軽量の起動

単発の読取・コマンド実行・定型書込には`explore`・`shell`・`write`を使い、プロジェクト規範が自動配送されない分は必要な指示を依頼文へ含める。

#### 日本語の起草と書き直し

依頼元が内容を決め、`write`の担当が読者に伝わる日本語にする。
次の日本語文面は原則として`write`に起草や改稿を任せる。
誤字や数語の訂正、表やコード例だけの変更は依頼元が仕上げる。

- 規範などのエージェント向け文書、設計記録などの開発文書、AWI・UWIの本文。
- PR・MR・イシュー・Releaseを作成・編集するときの日本語本文（タイトルを除く）。
- READMEや利用ガイドなどエンドユーザー向け文書の節の追加・節単位以上の改稿。

コメント・レビューへの返信・チャット・メール・ユーザーが提出する申請や申告、コミットメッセージ・会話での報告は対象にしない。
対象外で`write`を使うのは、役割・省略時・後任も含め、今回の作業でユーザーが`write_models`のモデルの利用を指定したときだけとする。
工程`write`には候補列や上書きの区分を渡さず、候補外への代替も使わない。

1. 想定読者、求める判断や行動、要点とその根拠、変えない原文、書かないことをメモにまとめる。
   `model_type`を省いた`start(mode=write)`へ、`cwd`（作業ツリー外の既存の一時ディレクトリ）、メモ、あれば下書き、`cwd`内の出力ファイル1つ、文章規範の絶対パスを渡す。
   文章規範は`~/.gemini/antigravity-cli/skills/japanese-tech-writing/SKILL.md`とする。
   なければ`agent-basics:writing-standards/SKILL.md`と`agent-basics:writing-standards/references/tone-examples.md`とする。
   規範を先に読み、事実を足さず、主張・数値・識別子・コマンド・条件・確度・逐語引用・リンク・コードを保ち、出力先だけに書くよう頼む。
2. 依頼元が`agent-basics:review-standards/SKILL.md`「レビュー限定基準」に従い、返った文面を意図・根拠・原文と照合する。
   意味の違いや抜けを直し、根拠のない追加を除いてから次へ進む。
3. 対象に応じて文章チェックとレビュー（外部への文面は`agent-toolkit:review-external-writes`など）を経て保存する。
   投稿の認可は別に確かめる。
4. 設定内の執筆候補がすべて使えないときや返却を直しきれないときは、別のモデルを起動せず依頼元が仕上げ、手順2の照合から続ける。
   自分で仕上げた理由を報告に残す。

### 終了と報告内容の確認

`atk agents wait`等の正式待機結果と`agent_message_path`全文から要求全件の充足・除外対象の保持・読み取り専用担当の無変更（`git status --porcelain=v1`）を実物で検収する。
担当内で完遂できる途中終了は同じ担当へ継続させ、`context_handoff`は前任終了を確認して後任へ引き継ぐ（「継続と新規起動」は`agent-toolkit:delegate/references/continuation.md`参照）。

#### 受領後の扱い

保存出力は転記せずパスで後続へ渡し、委譲先から届いた`気付いた改善点:`は重複なくメインが処置または受付記録へ振り分ける。

#### 助言の依頼と応答

起動時に`kind="advice-request"`の通知を受けた担当は、対処を変えても失敗が続く時や、手戻りの大きい技術案の優劣を決めきれない時に直上の委譲元へ相談できる。
`atk agents notify`で`助言依頼:`から始め、論点・試した対処と結果・自案を添えて1件送り、独立の作業を進める。
助言待ちだけなら`owner_input`で理由を返し、助言が実測と異なれば適用前に観測を返す。

委譲元は`atk run-script session-review-prepare -- --agents-session-id <ID> --conversation-only`等で状況を確認し、`send_message`で方針を返すか巻き取る。

## 注意点

- 調査・判断は既に詳しい担当へ戻し、修正は書き込み権限のある元の担当に任せる。
  入力や分担の誤りは委譲元が直し、試行で新しい手掛かりを得たら元の担当が続ける。
  正しい入力で対処を変えても同じ失敗が続き、別の視点で案を探す利点が読み直しや重複の費用を上回るときは、調査だけを分ける。
  調査担当には事実と問いを渡し、委譲元の仮説へ誘導しない。

非同期の`start_submit`で`pending`は処理中だが、`unknown`は照会を繰り返しても成否が確定するとは限らない。
起動を依頼したセッションで、同じ要求IDを`start_status`に渡す。
`started`は起動の成立だけを示し、担当の今の状態は含まないため、返った`session_id`を`show`で確かめる。
過去の受付を調べるときは、状態ディレクトリの`services/agents-server/start-requests/<要求ID>`と`agents-server.log`を照合する。
全候補・全試行で初期化待ちを取り消し、所有タスクを回収したかを確かめる。
一覧にないことや時間切れだけでは未作成とせず、`unknown`のままなら別IDで起動しない。
委譲先は要求IDと診断を委譲元へ返し、最上位では当該の起動を保留して他の作業を続ける。

### 作業ツリーの保護

同一worktreeで並列稼働する担当どうしは編集ファイルと生成物が重ならない範囲に限定し、commit・履歴操作・依存更新・全体整形は全担当の終了後に直列で行う。
書き込み主体を交代する時は必ず前任の終了を確認してから後任を起動する。

### 工程別モデル設定

作業の性質に応じ`agent-toolkit:delegate/references/model-settings.md`の`model_type`（`execute`・`review`・`review_fast`・`chores`・`chores_fast`・`orchestrate`・`write`）を選ぶ。
モデル別の特徴は`agent-toolkit:delegate/references/model-reputation.md`を参照する。
役割`task`では役割宣言の工程が使われるため通常`model_type`を省き、設定候補外への切り替えはユーザー明示指定または全候補週間上限（`fallback_failure`）に限定する（`Agent`代替時は`atk config usage --json`の先頭`claude:`候補を使う）。

#### 利用枠の配分

`agents_server`が定期起動する`allocation-review`および`allocation-reset-check`が許可枠内で候補順と並行数を調整する。
この2役の起動と返却を確認するときだけ`agent-toolkit:delegate/references/allocation.md`を読む。
Claudeの従量課金の週予算がある場所では、サブスクリプションの週次枠を残さず先に使い切り、ペースの配分は従量課金の週予算に対して行う。
ない場所では、Claudeの枠を対話・オーケストレーター・難しい実装や手直しに残し、使用率が週の経過の割合を超えない並行数で委譲し、それ以外の工程ではClaudeの候補を後ろへ並べる。
ただし`chores`と`chores_fast`のSonnetとHaikuは後ろへ回さず、`chores`の先頭にSonnetを置く。

着手済み作業の仕上げは`claude_quota_override`で完遂させる。
ペース保護が依頼を止めている時は`atk config temporary set claude_weekly_reserve off --until <次回リセット>`で一時解除し、終了後に`clear`で戻す。

agyはモデル系統別に判断し、Gemini Modelsの枠は日本語の執筆に残す。
ほかの用途では別の系統を先に並べる。
Gemini Heliumは、その工程の既定にあり、利用可能で執筆分を残しても余裕があるときだけ、ほかの用途にも少量使ってよい。
工程別の`candidates`は、その工程の既定のモデル系列から選び、適用順に並べる。
保存済みの初回候補と区別し、配布版の`agent_toolkit/_atk/config_settings.py`の`MODEL_DEFAULTS`で各工程の既定を、同じディレクトリの`config_resolution.py`の`model_family`で系列の比べ方を確かめる。
agyはモデル名が一致するものから選ぶ。
CLIの一覧にあるだけでは配分できない。
一時的に枠を使い切った候補は、回復後に使えるよう末尾へ回す（特典で起動できるGemini系のagyの候補を除く）。
期間配分で省いた既定の系列も、許可内で使えるものは起動時に末尾へ補われる。

#### ユーザー指定による上書き

ユーザーが対象作業と使用モデルを明示した時だけ`model_type`と`model_override=user_instruction`を渡す。
WIでユーザーが実装モデルを指定した時は、`exec`の`対象WI`にファイル名を渡し、後任も含めそのWIの実装だけに指定を適用する。
指定したモデルを使えない時は、指定の目的に最も近い候補で進め、変えた内容と理由を報告する。
利用上限で使えない時は、解除を待つか、同じClaudeの別の接続（従量課金を含む）で続けるか、別の候補へ引き継ぐかを、解除までの時間、従量課金の予算とほかの枠の残り、会話を引き継ぐ損失、急ぎの度合いを比べて決め、結果を報告する。
比較など、そのモデルを使うこと自体が目的の時だけユーザーに尋ねる。

#### 候補列と設定の確認・変更

接続・課金の設定（予算・アカウント・`account_settings`・`claude_code_mode`）の変更は、ユーザーの明示指示か承認がある場合に限り、対話中のClaude Codeでは直前の確認、確認を出せない実行では`atk config approval-request`で承認を得る。
工程別モデルの保存値は同じprivate-notesを使う全端末で共有し、一時指定は設定した端末にだけ適用する。
`write_models`は、日本語のうまさは評判などを調べないと分からないため、基本はユーザーが選んだ値を使う。

#### modelとreasoning effort

明示モデル指定時はeffortも合わせ、推論深さ不足が確認できた通常委譲では自己検証手段を渡したうえで同じセッションのeffortの上げ下げ（`atk agents effort up|down`）により1段調整できる。
