# LLM統括へのprocess-loopの作り直しの設計記録

[設計記録の索引](design.md)

本書は、常駐スケジューラー（[常駐スケジューラーによるprocess-loop](design-process-loop-headless.md)）の状態機械と判断の起動を撤去し、統括をLLMのヘッドレスな常駐セッションへ戻す設計である。
実装はまだ行っていない。
本書の決定が実装された時点で、常駐スケジューラーの設計記録3本（`design-process-loop-headless*.md`）は本書へ置き換えて消す。

## 決定と理由

ユーザーの決定（2026年12月6日）は次のとおりである。

```text
機械的に制御するのが難しいところまで無理やり仕組み化しちゃダメでしょ。統括自体はLLMで動かす必要があるのでは？ その統括のログをそのままatk serveの画面に出すべきでは？
```

- 画面は統括の発話を全部出す。
  30分ごとのセルフチェックだけを特別な記録にする案は複雑なので採らない。
- レーン一覧や依頼の結果などの細かい情報は統括画面に出さず、エージェント画面とセッション画面で見る。
- ナビゲーションバーの並びは「ワークアイテム、処理対象WI一覧、統括、エージェント、セッション、利用枠、設定」とし、既定で開く画面はワークアイテムのままにする。
- 対話はユーザーが手動で起動する`/intervene`の会話のままにし、統括をユーザーとの会話から外す（案2）は維持する。

12月6日のeuryaleの試走で、状態機械は正当な場面（担当がWIを採用済み、統合時の追随merge、試験の生成物）で次々に止まった。
止まるたびに起こす1回ずつの判断（run-skill）は文脈を持たないため同じ再試行を繰り返し、報告は機械的な羅列になった。
正当な場面を状態機械へ1つずつ足す修正（#338・#341・#342）は、同じ前提（全ての場面を遷移表で網羅できる）の上の修正で、同じ関門で失敗し続けている。
この前提を捨て、判断と例外の処理は文脈を持つLLMの統括に戻す。

## 3つの型をどこで防ぐか

12月4日の不具合の3型（`~/handoff-refactor-2026-12.md`の3節）は、旧方式ではLLMの注意に頼っていた。
コードに残すのは、この3型を構造で防ぐ部分と、性質上機械的な部分だけにする。

| 型 | 旧方式（12月4日）の原因 | 新方式で防ぐ構造 |
| --- | --- | --- |
| 配送の取りこぼし | 統括が自分で`atk agents wait`を起動し直し、古い終了から新しい終了を読み分けた | 監督が待機記録（w2）を読み位置つきで読み、統括のturnが空いた時に送る。読み位置は送信の成功後に進める（少なくとも1回） |
| 圧縮後の状態喪失 | 担当・選定・約束を会話と作業契約にだけ持った | 状態はレーンの登録、WIのリース（w3）、Gitだけに置く。統括の会話は捨ててよく、交代した統括は登録とGitから読み直して続ける |
| 完了判定のずれ | 完了をagents_serverの状態・担当の記録・統括の推測の3か所で持った | 完了は`atk lane report`が確かめたGitの事実（担当のブランチ先端、統合先が含むHEAD）だけで判定する。agents_serverの状態は統括を起こす契機に限る |

## 構成

```text
atk wi process-loop run（監督、前景の常駐プロセス）
  ├─ 統括セッション（agents_server上、エンジンはorchestrate_model）  ← 交代で入れ替わる
  │    └─ レーンの担当（統括が atk lane と agents の操作で起動する）
  ├─ 待機1: 統括の子（担当）のturn終了  … atk agents wait（呼出元=統括）
  └─ 待機2: 統括自身のturn終了          … atk agents wait（呼出元=監督）
```

監督（コード）の責務は次の5つだけである。

1. 統括セッションの起動と生存の確認。
   失敗・消失した統括は`handoff_from`で後任を起動する（1時間に3回で打ち切り、Web Pushで知らせて止まる）。
2. 統括を起こす。
   契機は、担当のturn終了（待機1）、`/intervene`からの伝言、急ぎのWIの新着、リリースの便の締切（`process_loop_release.py`の時刻）、30分の無変化である。
   統括のturnの実行中は送らずに溜め、turnの終了（待機2）で1通にまとめて送る。
3. 交代。
   統括のturnの区切りで、配布物のバージョンが変わったか、会話記録が上限（初期値8MB）を超えたら、`handoff_from`で後任を起動する。
4. 配布物の更新時の自分の起動し直し（`os.execv`）。
   監督は読み位置のファイル以外の状態を持たないので、どの時点でも起動し直せる。
5. 停止。
   `stop`で統括を区切りで止めて自分も終わる。
   担当とリースはそのまま残り、次の`run`の統括が読み直して続ける。

統括（LLM）の責務は、選定と優先、レーンの起動と指示、検収、統合と公開の時機、続行できない時の処置、ユーザーへの知らせ（Web Push）である。
手順は書かず、目的・制約・判断基準だけを`agent-toolkit:process-loop`スキルに書く。
判断基準は現行スキルのselect・accept・escalateの節をそのまま使う。

統括が状態を変える操作は`atk lane`（作成、報告の検査、統合、削除）、`atk wi`、`atk agents`のCLIで行い、各CLIがGitの事実と所有を検査する。
統括は推測でなくCLIの出力と`git`で事実を確かめる。

### 起こし方の形

起こす伝言はコードが組む短い本文で、事実の所在だけを渡す（例: 「lane-03の担当 `<会話ID>` がturnを終えた。状態completed。報告 `<パス>`」）。
統括はそこから`atk agents show`・`atk lane list`・報告ファイルを読む。
伝言の出所は本文の見出しで区別し、担当の出力をユーザーの指示として扱わない。

### 交代

- 後任は`handoff_from`で起動し、担当（統括の子）の所有と待機記録の場所を引き継ぐ（agents_serverの既存の移譲）。
- 後任への最初の伝言は、スキルの起動と「前任 `<会話ID>` の最後の発話」の所在だけである。
  状態の要約を渡さない（正は登録とGit）。
- 交代は統括のturnの区切りでだけ行い、統括が担当へ送信中の操作を中断させない。

### /interveneから統括への伝え方

- `/intervene`の会話は、ユーザーと合意した内容を`atk wi process-loop tell <本文>`で受付箱（1件1ファイル）へ書く。
- 監督は次の起こしで「ユーザーの指示（/intervene経由）」の見出しを付けて統括へ渡し、受付箱の項目を送信済みへ移す。
- 統括の応答は統括の発話として画面に出る。
  `/intervene`は`atk agents logs <統括>`で応答を読んでユーザーへ伝える。
- `tell`は委譲先（担当・統括自身）の環境からの実行を拒む。
  同じユーザーの悪意あるプロセスは脅威モデルに含めない（AGENTS.md）。
- 旧方式のレーン操作の要求（`lane`・`selection`・`capacity-cap`・`set-priority`）は撤去し、全て`tell`の本文で統括に頼む。
  優先区分の変更は`atk wi set-priority`を直接使える。

## atk serveの統括画面

- 統括画面は、統括セッションの発話を時系列でそのまま出す。
  交代をまたいで、歴代の統括の会話記録を古い順につなぎ、交代の境に1行の区切り（時刻と理由）を置く。
- 描画はセッション画面の会話の部品（`sessions_detail.js`の本文の描画）を使い、`GET /api/sessions/detail`で各記録を読む。
  統括画面が足すのは、歴代の統括の一覧（監督の`orchestrators.jsonl`: session、engine、記録のパス、開始・終了の時刻と理由）を返す`GET /api/process-loop/sessions`だけである。
- 表示の基準は、有る時と無い時で利用者の次の操作が変わる要素だけを置くことである（`agent-basics:ui-ux-standards`へ入る予定の基準）。
  画面は統括の発話の時系列だけにし、稼働状態の行、最後の起こしの時刻、取得時刻、古さの表示（色・アイコン・ツールチップ）を置かない。
  例外は監督が止まっている時だけで、起動する操作（`atk wi process-loop run`）と一緒にその旨を1行出す。
  レーンの表、報告、要求と処置も出さない。
- ナビゲーションバーと既定の画面は「決定と理由」のとおりにする。

### Web Push

統括が知らせが要ると判断した時に、`atk serve notify --title <題名> --url <画面のパス>`で送る（`web_push.WebPush.notify`を呼ぶだけのCLI）。
題名に詳細を入れない（ロック画面に出るため）。
監督が送るのは、統括を起こし直せずに止まった時の1種類だけである。

## 残すものと消すもの

### 消すもの（試験・文書・生成物を同じ変更で消す）

行数は2026年12月6日のdevelop（85f346983）での`wc -l`の実測である。

| 対象 | 行数 | 理由 |
| --- | --- | --- |
| `_atk/loop/`の`model`・`machine`・`work`・`lane_rules`・`lanes`・`store`・`effects`・`jobs`・`observe`・`checks`・`legacy` | 3,700 | 状態機械と作用の実行。判断と例外は統括が持つ |
| `_atk/loop/`の`judgments`・`judgment_runs`・`capacity`・`reports` | 603 | 判断ごとのrun-skill、容量の自動決定、機械的な報告 |
| `_atk/loop/`の`publications`・`publication_rules` | 1,121 | 公開の状態機械。公開は統括が公開担当を起動して行う |
| 上の各モジュールの試験（`_test.py` 20本）と`cli_test`・`runner*_test` | 5,890 | 対象の撤去 |
| `_testing/`の`lane_interleaving_explore`・`lane_interleaving_world`・`cycle_calls`・`loop_support` | 1,261 | 状態機械の網羅検査と周期の検査 |
| `.claude/skills/lane-machine-interleavings/` | 130 | 検査する状態機械が無くなる |
| `_hooks/loop_judgment_protection_test.py`、`_atk/run_skill_judgment_test.py`と、`AGENT_TOOLKIT_LOOP_JUDGMENT`・`AGENT_TOOLKIT_LOOP_LAUNCH`の分岐（`repository_protection.py`・`run_skill_report_gate.py`・`skill_modes.py`・`run_skill.py`の`--result-file`） | 340＋約150（推測） | 判断担当が無くなる |
| `serve/process_loop_routes.py`・その試験・`browser_process_loop_test.py`・`static/process_loop.js` | 704 | 報告・状態・要求の画面。会話の画面へ置き換える |
| `design-process-loop-headless*.md` 3本 | 1,035 | 本書へ置き換える |

合計は約15,000行（実測14,779行と推測約150行の和）である。

### 残すもの（必要なら縮める）

| 対象 | 扱い |
| --- | --- |
| `_atk/loop/children.py`・`launches.py` | 残す。要求IDで1回だけ起動する仕組みを統括の起動と交代に使う |
| `_atk/loop/sessions.py` | 残す。待機記録の読み位置（`cursor.json`）を監督の配送に使う |
| `_atk/loop/runner.py`（569行）・`cli.py`（313行） | 監督として書き直す（見込み計約400行）。ロック、2つの待機、起こし、交代、起動し直し、`run`・`status`・`tell`・`stop` |
| `_atk/lane*.py`（`lane_report`のGitの事実の検査、`lane_integration`、`lane_worktree_cleanup`） | そのまま残す。統括の操作の正しさをCLIで検査する層 |
| `_atk/wi/lease.py`（w3）、`_agents_server/wait_journal.py`（w2） | そのまま残す |
| `_atk/wi/process_loop_release.py`・`process_loop_alerts.py` | 残す。便の締切は監督の起こす契機、check-alertsは統括が使う |
| `agent-toolkit:process-loop`スキル | 判断担当向けから統括向けへ書き直す（目的・制約・判断基準、約80行） |
| `agent-toolkit:intervene`スキル | 操作のサブコマンドを`tell`へ置き換える |
| `_testing/loop_isolation_support.py` | 通し試験の隔離に残す |

### 足すもの（見込み）

監督の書き直し約400行、統括画面（ルート約60行、画面約120行）、`atk serve notify`約40行、試験約400行で、計約1,000行である。

### 12月6日のPRの扱い

| PR | 扱い |
| --- | --- |
| #338 統合済みレーンの試験の記録 | `lane_worktree_cleanup.py`と`lane_cleanup_ignored_test.py`は残す。`loop/`側の変更は撤去で消える |
| #339 /interveneへの移行 | intervene スキルと`warmup_agents_server.py`の修正は残す。`loop/cli.py`の操作の要求と`request_test.py`は`tell`へ置き換えて消す |
| #340 配布物の世代での起動し直し | 考え方を監督へ移す。監督は状態を持たないので、受付を閉じて仕事を待つ処理は要らない。`runner_restart_test.py`は監督の試験へ書き直す |
| #341 承認HEADに統合先を取り込んだ統合 | `lane_report.py`・`lane_integration.py`の変更は残す。`machine.py`側は撤去で消える |
| #342 担当が処置済みのWIでの回収 | 全て`loop/`の中で、撤去で消える。同じ場面は統括が`atk lane`の出力で判断する |
| #343 保持配布物の回収 | process-loopと無関係で、そのまま残す |
| #344 統括画面 | `process_loop.js`とルートは置き換えで消える。`assets.py`・`shell_routes.py`の資産の読み直しと`common.js`の汎用部分は残す |

## 旧スケジューラーからの移行

- 旧方式は凍結し、互換層を置かない。
  監督は旧方式の状態ディレクトリ（`process-loop/`の`events.jsonl`など）を読まず、新しい記録は`process-loop/supervisor/`に置く。
- 切り替えの手順（運用）: 旧版で`atk wi process-loop abort`を送り、統合中のレーンを終えて止まるのを待つ。
  次に`update-dotfiles`で新版へ更新し、`run`を起動する。
- 旧版が残したレーンは`atk lane list`の登録とGitに残る。
  新しい統括は他のレーンと同じく登録から読み、続けるか片付けるかを判断する。
- 旧スケジューラーが起動した担当の会話は旧版の呼出元が所有するため、新しい統括から移譲できない場合がある（未確認）。
  その時は担当を起動し直さず、レーンの作業ツリーとブランチから新しい担当を起動する。
- 旧版の状態ディレクトリは手で消す。
  消し忘れても新版の動作に影響しない。

## 実装の単位と順序

各単位はブランチの上で検証で終え、全単位を1つのPRでdevelopへ入れる（途中の状態をdevelopへ出さない）。

| 単位 | 内容 | 終わりに確かめること |
| --- | --- | --- |
| U0 試作 | 統括の起動、`handoff_from`による交代で担当の所有と待機記録が後任へ移るか、統括のturn中の`send_message`の挙動 | 隔離環境（`loop_isolation_support`）の実agents_serverで、交代後に後任が担当へ送信でき、担当のturn終了が後任側の待機に出る |
| U1 撤去 | 「消すもの」を全て消す。`run`は監督の骨組みだけにする | `atk wi process-loop --help`が`run`・`status`・`tell`・`stop`だけを示す。関連試験とpyfltrが通る |
| U2 監督 | 起動、2つの待機、起こしの溜めと送信、読み位置、交代、起動し直し、停止 | 実プロセスの試験: 担当のturn終了が1回だけ届く。統括のturn中の終了は溜めて次で届く。`kill -9`後の再起動で取りこぼしも二重も無い |
| U3 tellとintervene | `tell`、受付箱、intervene スキルの書き換え | `tell`の本文が見出し付きで統括に届き、統括の応答を`atk agents logs`で読める |
| U4 画面と通知 | `/api/process-loop/sessions`、会話の部品の流用、ナビゲーションの並び（`index.html`）、`atk serve notify` | 実ブラウザーで交代をまたいだ発話が時系列に並ぶ。既定の画面がワークアイテム。通知が届く |

U4は、利用枠の画面を変える別の作業（ブランチ`feat/usage-hosts-accounts`）と`sessions.js`・`sessions_detail.js`・`common.js`・`index.html`・`app_monitoring.css`で衝突しうる。
そのためU4は、その作業がdevelopへ入った後の`origin/develop`から始め（U1〜U3のブランチへ取り込んでから着手する）、会話の部品の切り出しはその時点の`sessions_detail.js`に合わせる。
ナビゲーションの並び替えは本作業が担う。
| U5スキルと文書 | process-loopスキルの書き直し、本書の追従、旧設計記録3本の削除、索引の更新 | スキル予算の検査と文書のリンク検査が通る |
| U6試走 | euryaleでの試走（下記） | 下記の合格条件 |

## 検証（euryaleの試走で確かめること）

試走は`atk wi process-loop run`をtmuxで起動し、ユーザーが画面で見る。

1. 統括画面に統括の発話が時系列で出続け、ワークアイテム画面が既定のまま開く。
2. 担当のturn終了から統括の次の発話までが2分以内で、取りこぼしが0件（待機記録の行数と統括へ送った伝言の数を突き合わせる）。
3. 12月6日に状態機械が止まった3場面（担当がWIを採用済み、統合時の追随merge、試験の生成物）で、統括が`atk lane`の出力から判断して先へ進む。
4. 交代を1回以上起こし（上限を一時的に下げる）、後任が前任の作業を登録とGitから読み直して続ける。
   同じ担当へ同じ指示を二重に送らない。
5. `/intervene`から`tell`した伝言に統括が応じ、その応答が画面に出る。
6. 配布物を更新して監督が起動し直し、統括が区切りで交代する。
7. 統括が要と判断した時だけWeb Pushが届く。

## 未解決

- 統括のturn中に`send_message`した時のagents_serverの挙動（拒否か待ち行列か）はU0で確かめる。
  本書は「送らずに溜める」前提で、どちらでも成り立つ。
- 旧スケジューラーが所有する担当の移譲の可否（移行の節）。
- 会話記録の上限8MBは初期値で、試走の交代の頻度と統括の判断の質で決め直す。
