# Antigravity CLI backendの設計記録

[設計記録の索引](design.md)から参照する、Antigravity CLI backendの記録である。

`agents_server`はengineとしてAntigravity CLI（`agy`）を持つ。

委譲起動は改変しない`agy acp`へ標準入出力のJSON-RPCで接続する。
サブスクリプションでの起動では、環境からAPIキーを除き、`initialize`が`oauth-personal`を示せば会話を開く前に`authenticate`でその方式を選ぶ。
ACPは保存済みのGoogleログインを自動では読み込まないことがあり、その場合は認証要求なしの`session/new`を拒否するためである（[サブスクリプション接続の認証](audit-records-antigravity.md#サブスクリプション接続の認証)）。
Gemini系のAPI接続で起動する場合（配分が選んだ場合と、サブスクリプションの枯渇で特典へ切り替える場合）だけ、子プロセスの`GEMINI_API_KEY`へ対応するキーを渡し、ACPの`initialize`の後に`authenticate`で`gemini-api-key`を選ぶ。
`agy acp`は`--settings`を受け付けず、渡すとinitializeの前に使い方を出して終了するためである（20261215-075835-001.md）。
登録簿の`gemini_connection`で特典（`credits`）と従量課金（`payg`）を区別する。
特典は同一ホストで子プロセスが終わるまで排他し、従量課金は起動前に週予算へ仮計上する。
同じモデルの使用量を記録から読めないか単価表にないときは、従量課金で起動しない。

[追加規約](https://antigravity.google/terms)の6条（2026年12月1日確認、2026年12月2日再確認）は、ACPを含む公認のインターフェースで改変せずに呼ぶことを認めている。
根拠の原文は「running the unmodified Antigravity harness through its supported interfaces」の段落である。
同条が禁止するのは、発行された資格情報（OAuthトークンなど）を公式runtimeの外で使うこと、runtimeの改変・迂回、生のモデルproxyとしての転用、権利の共有・転売で、この委譲はいずれにも当たらない。
同日に確認した[公式FAQ](https://antigravity.google/docs/faq#can-i-use-antigravity-cli-headless-mode-from-another-harness-or-share-accounts)も、改変しない`agy -p`を別のハーネスからツールや子の担当として呼ぶ使い方を認めている。
この実装は規約で`agy -p`が禁止されているためではなく、会話IDと型付きの終了・中断を扱うためにACPを使う。
実行時に規約の適否を自動判定しない。
公式条件が変わった場合は、起動方式・利用ガイド・対応する試験への影響を確認する。

2026年12月2日のユーザーの発話で、`write_model`に加えて`execute`・`review`・`review_fast`・`chores`・`chores_fast`の5工程の既定値と全エンジン順へ`agy`を加えた。
`agy`は5時間枠で週次枠を持たないため、まず`agy`の5時間枠を上限まで使う配置（`codex-balanced`）を新しい初期値とした。
2026年12月6日に`codex-balanced`と初期値を、オーケストレーターの判断と実装はClaude先頭（`execute`はagy、Codexの順で続ける）、レビューと雑務はCodex先頭へ改めた。
最近のCodexは手を抜く癖と作り込みすぎる癖があり、オーケストレーターの判断と実装を任せにくい一方、レビューと雑務は1回で終わり目的がはっきりしているためCodexに向くと判断した（同日のユーザーの指示による配置）。
各エンジンの利用枠の使い方は[工程別モデル設定とエンジン順の考え方](concepts-connections.md#工程別モデル設定とエンジン順の考え方)にある。
`orchestrate_model`は引き続きClaudeとCodexの2エンジン順のまま扱い、`agy`は加えない。
委譲先が1turn目のモデル出力の前に失敗で終了した場合は、共通の`cli_turn.py`から継承する`unavailable_reason`が標準エラー出力か失敗の本文を除外理由として返し、特典のHTTP 402はそのキーに限って次の定期点検まで配分から外す。
利用上限とモデルの拒否は、出力の前後を問わず`antigravity.py`が共通の判定より先に見て除外理由にする。

Antigravityのexploreも通常の候補選択と開始・再開処理を使う。
読取責務は他backendと同じ共通プロンプトへ置き、実際の可用性失敗だけを候補切替へ使う。

委譲先には`--dangerously-skip-permissions`を付ける。
ファイルの読み書きや検証コマンドの実行までを任せる用途であり、Antigravity CLIの非対話モードは対話確認を持たず、
agent-toolkitのhookによる遮断もAntigravity CLIへ及ばないためである。
この判断はユーザーが確定した（当初の執筆用途に加え、2026年12月2日のユーザーの発話で上記5工程の常用委譲先へ広げた）。
Antigravity CLIの権限を見直す作業は、この記録を根拠として扱う。

## ACPでの会話とturnの管理

委譲用のACPプロセスはturnごとに分け、次のturnは同じIDを`session/load`で読む。
この方式は従来の実行者登録、所有移譲、終了時のプロセス回収を保ち、異なる委譲先を同じプロセスに保持する管理を加えない。
起動時は`session/new`に固定の指示を渡し、継続では再取得したユーザー規範が変わったときだけ次の入力に含める。
設定はその会話のモデル・effortを`session/set_config_option`で確定する。
モードは`mode`の選択肢に`auto`がある時だけ`auto`へ設定する。
Auto modeは端末サンドボックスと配布状況で選択肢から消えるため、無い時は`mode`を設定せず（`default`のまま）、起動の引数`--dangerously-skip-permissions`の自動承認に任せる。
選択肢にあるのに設定を拒否された時は`AutoModeRejected`とし、同じ入力で起動し直さない案内を返す。
委譲先から届いた`session/request_permission`は未対応で返さず許可の選択肢（`allow_once`を優先し、無ければ`allow_always`）で答える。
Antigravityは`auto`と`accept-edits`の会話でもエスカレーションした呼び出しをこの要求で問い合わせるためで、自動承認は上の節のユーザーが確定した判断の範囲内である。
許可の選択肢が無い要求は取り消しとして答える。
システムのコマンド拒否リストに載るコマンドは、この引数でもAntigravity本体が拒否する。
実行中の追送では先行turnを`session/cancel`で止め、出力があれば先行結果に残してから次のturnを開始する。
`kill`も同じ中断操作を使う。
担当が裏で動かした処理（端末の検証コマンドなど）が終わると、完了の知らせで同じturnが再開する。
担当は、終わりを確かめ続けず、ツールを呼ばずに応答を終えて知らせを待てばよい。
起動の指示（`launch_prompts.py`の`PUBLIC_WAIT_NOTICE`）は、この待ち方と、自動再開を保証できない`agents_server`の委譲先の待ち方を分けて伝える。
区別を伝えなかった間は、担当が`manage_task`で終わりを確かめ続けた。
2026年12月16日10時（日本時間）からの24時間のeuryaleでは、261の処理へ1,434回（間隔の中央値16秒）確かめ、状態確認だけの応答512回でAPI換算32.9ドルを使った（WI `20261217-132249-001.md`の集計）。
完了の知らせが来ないときに止まり続けないよう、待つ前に`schedule`で期限を1つ置かせる。
状態確認をhookで止める案は、知らせが来ないときの確認まで止めるため採らない。
確かめた記録は[裏で動かした処理の完了による再開](audit-records-antigravity.md#裏で動かした処理の完了による再開)にある。
委譲のturnには経過時間の上限を置かず、ClaudeとCodexと同じく、委譲元の進捗点検と明示的な中断・停止で終える。
当初は`agy -p`の`--print-timeout 3600s`を引き継いで3600秒で打ち切っていたが、検証やCI待ちで1時間を超えて正常に稼働する担当を止めたため撤去した。
接続や認証・可用性の失敗は共通の候補切替へ渡し、1turn目のモデル出力の前の失敗（2turn目以降やモデル出力の観測後の単発失敗は除く）と、利用上限・モデルの拒否だけを候補の除外に使う。
本文を出さずにツールだけを実行した後の失敗も、モデル出力の観測後として扱う。
`handoff_from`による後任の起動も、前任のturnの番号と出力の観測を同じ判定へ渡し、通常の起動と同じ結果にする。
登録簿から復元した前任でも判定できるよう、出力の観測は登録簿へ保存する。
`run-skill`や`process-loop`のオーケストレーターの起動と、以前のセッション記録の読み方は変えない。
実機で確かめたACPの条件と再実行手順は、[委譲先のACP切替](audit-records-antigravity.md#委譲先のacp切替)に記録する。

## 5工程で構成した当初の起動試行（2026年12月2日、`euryale`）

ACPへの移行前に、`AntigravityManager.start`から旧`agy -p`を5工程すべてで起動し、全件が最初の応答で`状態: completed`かつ`status=completed`・`error=None`で完了することを確かめた。
事前の`agy models`で`gemini-4-neon-medium`・`gemini-4-hydrogen-medium`の利用可を確認済みである。

| 工程 | 候補 | `launch_kind` | 試行タスク | 結果 |
| --- | --- | --- | --- | --- |
| `execute` | `agy:gemini-4-neon/medium` | `delegate` | `README.md`の1行目確認（`exec`相当） | `completed`（16.2s） |
| `review` | `agy:gemini-4-neon/medium` | `delegate` | `codex_reserve.py`の`threshold`確認（`exec-review`相当） | `completed`（26.1s） |
| `review_fast` | `agy:gemini-4-hydrogen/medium` | `delegate` | `claude_quota_guard.py`の閾値確認 | `completed`（12.3s） |
| `chores` | `agy:gemini-4-neon/medium` | `delegate` | `config_settings.py`の`claude_worker_quota_guard`確認 | `completed`（22.2s） |
| `chores_fast` | `agy:gemini-4-hydrogen/medium` | `explore` | `AGENTS.md`の1行目確認 | `completed`（13.0s） |

導入のステップ（`pytools/_internal/setup_agy_cli.py`）は取得・導入の失敗を警告に留め、失敗を持たない`PostApplyOutcome`を返す。
公式インストーラーはバイナリ本体を`*.run.app`のエンドポイントから取得するため、バイナリの取得先ホストを遮断するネットワークでは導入できない。
他のステップと同じく例外で終えると、取得先ホストへ接続できない環境では`update-dotfiles`が毎回終了コード1になり、他のステップの失敗が埋もれる。
この判断もユーザーが確定した。
導入のステップを見直す作業は、この記録を根拠として扱う。
更新はAntigravity CLI自身が実行中に自動で行うため、導入ステップはランチャーがない場合だけインストーラーを実行する。

statuslineは`claude-statusline`の`agy-statusline`モードが担う。
Antigravity CLIが渡すJSONはClaude CodeのstatusLine入力と項目が完全には重ならないため、
受け取れる項目だけを同じ区切りと日本語ラベルへ射影する。
配布アセットを1個に保つため、モードを増やす形で既存のバイナリへ同居させる。
