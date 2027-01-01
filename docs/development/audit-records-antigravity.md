# 監査記録: Antigravity

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## .claude/skills/develop-dotfiles/SKILL.md：ホスト本体のバイナリの検索：2026年12月8日

2026年12月8日、Antigravity CLI 1.5.25（`agy --version`）で確認した。
公式資料（antigravity.google/docs/skills「Frontmatter fields」）が挙げる欄は`name`と`description`だけだった。
本体の文字列には`yaml:"disable-model-invocation,omitempty"`の欄（`DisableModelInvocation`）があった。
同梱スキル`swarm`のfrontmatterも`disable-model-invocation: true`を持っていた。
再検証は`A=$(readlink -f "$(command -v agy)")`で実体を得て、次の2つを確かめる。
`timeout 60 rg -a -c -F -- 'disable-model-invocation' "$A"`の件数が1以上である。
`strings -n 8 "$A" | rg -F 'yaml:"disable-model-invocation'`が一致する。

## agent-toolkit/agent_toolkit/_common/effort.py：Antigravity CLIのモデル指定：2026年9月18日

2026年9月18日、Antigravity CLI 1.2.5で確認した。
`agy models`は終了コード0で14件を返し、各行は推論の深さを含む完全スラッグと表示名をタブで区切る。
完全スラッグは`gemini-3.8-flash-high`、`gemini-3.8-flash-medium`、`gemini-3.8-flash-low`のように、ベース名へ`-high`・`-medium`・`-low`を付けた形である。
`gemini-3.1-pro`は`-high`と`-low`だけを持つ。
一方、`claude-sonnet-4-6`・`claude-opus-4-6-thinking`・`gpt-oss-120b-medium`には推論の深さごとに接尾辞を変える分岐がない。
`--model`は推論の深さを含まないベース名も受理する。
`agy -p 'reply with OK only' --model gemini-3.8-flash`は終了コード1で終わった。
標準エラーの本文は次のとおりである。

```text
error: invalid model selection (--model "gemini-3.8-flash" --effort ""): --model gemini-3.8-flash requires --effort (available: low, medium, high)
```

同じ呼び出しへ`--effort low`を加えると終了コード0で終わり、標準出力へ`OK`だけを書いた。
観測したバージョンでは、`--model`へベース名を渡し`--effort`を別に渡す形が成立する。
再検証は`agy models`の出力から完全スラッグの接尾辞の有無を確認し、`agy -p 'reply with OK only' --model <ベース名>`を`--effort`の有無で1回ずつ実行して終了コードと標準エラーを比べる。

2026年9月23日、Antigravity CLI 1.2.9で非対話実行の時間指定を確認した。
`agy --help`の`--print-timeout`は指定しない場合の値を`0s`と示す。
`--print-timeout 3600`は単位不足として拒否された。
次のコマンドは終了コード0となり、`init`、`step_update`、`result`のイベントを返した。

```sh
agy -p 'reply with OK only' --model gemini-3.8-flash --effort medium --output-format stream-json --print-timeout 3600s
```

2026年9月24日の同じバージョンの出力では、`result`イベントの`status`と`response`は内側の`result`オブジェクトにあり、状態値は`SUCCESS`、本文は`OK`であった。
同日、同じバージョンへ「検証完了」とだけ答える指示を与えた。
`--output-format stream-json --print-timeout 120s --model gemini-3.8-flash --effort low --mode plan --disable-slash-commands`で実行すると、終了コード0で5行のJSONLを返した。
イベントは`init`が1行、`step_update`が3行、`result`が1行で、最後の`result.response`は`検証完了`だった。
`step_update`の2行には`text_delta`があり、公開ストリームに表示用の本文が含まれることを確認した。
標準エラーには、slash command expansionを無効にすると`--mode plan`が適用されないという説明が1行出た。
再検証は`agy --version`でバージョン番号を記録し、同じ指示で`--print-timeout`を`3600`と`3600s`へ変えて終了コード、標準エラーおよびイベント種別を確認する。

### APIキーの接続で選べるモデル

2026年12月30日、euryaleでAntigravity CLI 1.6.5を確認した。
`agy models`は`GEMINI_API_KEY`を使わず、ログイン中のサブスクリプションの一覧を返す。
ログイン情報のないホームでは、キーを渡しても「Please sign in to view available models」で終了1になった。
`agy acp`へ`initialize`、`authenticate`（`gemini-api-key`）、`session/new`を順に送ると、応答の`models.availableModels`が、`agy models`と同じ形の完全スラッグ（`gemini-4-neon-high`など）を返した。
この一覧はサブスクリプションの一覧と違い、`gemini-helium`がなく、`gemini-4-argon`があった。
`gemini-helium`を`session/set_config_option`で指定すると、-32602（`Unknown model ID: gemini-helium`）で拒否された。
無効なキーでも`session/new`までは成功し、同じ一覧を返した。
3つの要求を応答を待たずにまとめて送ると、15回とも`session/new`が`Authentication required`で失敗した。
`session/new`は、生成を要求しなくても会話のファイル（約430KB）をホームの`.gemini/antigravity-cli/conversations`に残した。
`HOME`か`USERPROFILE`を一時ディレクトリへ向けると、Linuxとstheno（Windows）のどちらでも、元のホームの会話は増えなかった。
再検証は、一時的なホームで同じ3つの要求を順に送り、`models.availableModels`を`agy models`の出力と比べる。

## 委譲先のACP切替

2026年12月2日、LinuxでAntigravity ACP Server 1.5.22に接続し、認証方式は上書きしなかった。
`initialize`は`loadSession`と、`_meta.antigravity.systemPrompt.append`、画像と組み込みコンテキストの対応を返した。
`session/new`は`model`・`thought_level`・`mode`の設定を返した。
`gemini-4-hydrogen`・`low`で短い異なる返却を2回要求し、`session/load`で同じ会話IDに続く結果を受けた。
2回とも`end_turn`と使用量を観測した。
先行ターンが`sleep 12`のツール呼び出しに達してから追送し、先行結果は`interrupted`、同じIDの新ターンの結果は`completed`となった。
別の実行中ターンを明示中断し、同じIDで次の指示へ続いた。
ACPへ切り替える前の起動で作成した会話を`session/load`で開き、同じIDで新たな回答を受け取った。

読み取り専用の子に定型句を返させる試行では、`invoke_subagent`の`tool_call`と、同じ`toolCallId`の完了更新が届き、親は同じターンで子の返却を受け取った。
ACP通知のどちらにも子の会話IDや結果原本がなく、親の生成した文章にだけ会話IDが現れた。
この文を機械の追跡根拠にはせず、別ターンへの自動再開は保証しない。
再検証は隔離ディレクトリで実際の`agy acp`を接続し、同じ会話IDへの追送・実行中の中断と`session/update`を採取する。
子の試行では子の開始と完了が別ターンにまたがる入力を与え、通知の識別子・結果と再開を別々に観測する。

### 作業の途中で渡す入力

2027年1月2日、circeのagy 1.6.7で、`agy acp --dangerously-skip-permissions`の1つのターンに3回のコマンドを順に実行させた。
`PreInvocation`フックはモデルを呼ぶたびに動き、フックのプロセスには担当の環境変数`AGENT_TOOLKIT_RUNNER_AGENT`と`AGENT_TOOLKIT_RUNNER_RUN`が届いた。
2回目の呼び出しの前に`injectSteps`の`userMessage`で2件を渡すと、残りの作業を続けたまま、最終応答が両方の指示に従った。
約3万字の`userMessage`も末尾まで届き、`transcript_full.jsonl`に全文が`type`は`USER_INPUT`、`source`は`SYSTEM_SDK`で残った。
`ephemeralMessage`は記録が約16,000字で切れ、末尾の依頼の番号の印が消えた。
同じホストの記録11,788件の`PLANNER_RESPONSE`のうち3件は、`status`が`CANCELED`だった。
再検証は、作業ディレクトリの`.agents/hooks.json`に2回目の呼び出しで`userMessage`を返す`PreInvocation`を置き、同じ依頼を実行して、最終応答と`transcript_full.jsonl`を見る。

### サブスクリプション接続の認証

2026年12月16日、euryaleでAntigravity ACP Server 1.5.31に`agy acp --dangerously-skip-permissions`で接続した。
実HOMEには`agy -p`が使う保存済みのGoogleログインがあり、`agy -p /usage`は成功した。
`authenticate`を送らずに`session/new`を送ると、-32000（`Authentication required`）で拒否された。
ACPのログ（`~/.gemini/antigravity-cli/log/acp-server-*.log`）には、保存済みのトークンを読もうとした記録がなかった。
代わりに`Silent sign-in failed; session requests fail with auth_required until the client signs in.`を記録した。
2026年12月14日の1.5.30では、同じ送り方でもトークンを読み込んで認証できていた（`ChainedAuth: authenticated via keyring`）。
2026年12月15日の1.5.30ではすでに拒否されており、バージョンの番号だけでは挙動を判別できない。
`initialize`の`authMethods`が示す`oauth-personal`で`authenticate`を送ると、ブラウザーを開かずに保存済みのトークンを読み込んで成功した（`ChainedAuth: authenticated via keyring`）。
続く`session/new`と、`claude-sonnet-5-5`・`low`への短い返却の要求は`end_turn`で終わった。
保存済みのログインがない空のHOMEで同じ`authenticate`を送ると、画面がない環境ではすぐに-32603（`No browser is available here …`）を返し、`agy acp --login`でのログインを案内した。
再検証では実HOMEで`agy acp`へ接続し、`authenticate`を送らない`session/new`と、`oauth-personal`の`authenticate`の後の`session/new`の応答を記録する。

### Auto modeを選べないホストでの自動承認

2026年12月15日、euryale（Debian 13）でAntigravity ACP Server 1.5.31に`agy acp --dangerously-skip-permissions`で接続した。
euryaleはユーザー名前空間を作れる（`unshare -Ur true`が成功する）。
それでも`session/new`の`mode`の選択肢は`default`・`accept-edits`・`plan`だけだった。
`mode=auto`の設定は-32602（`Auto mode is not available: it needs the OS terminal sandbox and may not be rolled out to you yet`）で拒否された。
Auto modeの有無はホストのAppArmorの制限（`kernel.apparmor_restrict_unprivileged_userns = 1`、Ubuntu 24.04で観測）に加え、配布状況でも変わる。
認証は`gemini-api-key`の方式で行った。
`mode`と`model`を設定しない会話（`default`、既定のモデル`gemini-3.1-pro`）で、端末で`echo`をファイルへ書かせ、編集ツールで別のファイルを作らせるプロンプトを1回送った。
両方のファイルが作られ、`stopReason: end_turn`で終わり、`session/request_permission`は届かなかった（`tool_call`は5件）。
agy 1.5.30の同梱の変更履歴によると、`auto`と`accept-edits`の会話では自動承認されないエスカレーションが`session/request_permission`で届く。
再検証では隔離した一時ディレクトリで`agy acp --dangerously-skip-permissions`へ接続し、`session/new`の`configOptions`の`mode`の選択肢を記録する。
続けて`mode`を設定せずに端末コマンドとファイル編集を求め、ファイルの有無と承認要求の有無を記録する。
承認要求には許可の選択肢で答える。

### 利用上限の拒否の届き方

2026年12月9日、LinuxでAntigravity ACP Server 1.5.27に接続し、週次の残量が0%（`agy usage`）の`claude-sonnet-5-5`へ短い返却を要求した。
`session/prompt`はJSON-RPCの`error`を返さず、`agent_message_chunk`の本文`⚠ Third-party quota reached. … Resets in 149h43m20s.`の後に`stopReason: end_turn`を返した。
プロセスは終了コード0で終わり、標準エラーは空だった。
同時刻のACPのログ（`~/.gemini/antigravity-cli/log/acp-server-*.log`）は`transport error (ResourceExhausted, HTTP 429)`を記録した。
同じ候補を`agy -p`で起動すると終了コード3で、標準エラーに同じ本文と`AGY_ERROR`（`error_code: 429`）を出した。
再検証は上限中のモデルへ`agy acp`で`initialize`・`session/new`・`session/set_config_option`・`session/prompt`を順に送り、`session/update`と応答を採取する。

### 裏で動かした処理の完了による再開

2026年12月17日、euryaleの委譲先（Gemini、`agy acp`、agy 1.5.32）のイベント記録を読んだ。
担当1a3fdef0は、裏で動かした試験の実行中にツールを呼ばず「Waiting for the full test run.」とだけ応答し、25分後に処理の完了の知らせで同じターンが再開した（日本時間4時33分〜4時58分）。
同じ記録に、ほかの処理でも同じ形の待ちと再開があり、待つ前に`schedule`で期限を置いた例もある。
再検証では、Geminiの担当に数分かかる処理を裏で動かさせ、`manage_task`を呼ばずに応答を終えさせる。
`atk agents logs <session_id>`の記録で、完了の後に同じターンの応答が続くことを確かめる。

### 裏で動かした処理の期限の知らせ

2026年12月28日、euryaleのagy 1.6.4で、本体の`run_command`の説明文と、12月22日〜28日の156会話の記録を読んだ。
記録は`~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript_full.jsonl`にある。
説明文は、裏へ回った処理の確認にタイマーを置かず、`NotificationTimeoutSeconds`を指定するよう求めている（agy 1.5.17で追加）。
指定した秒数を超えて動き続け、後で完了の知らせが届いた37件の全部に、実行中の知らせが1回ずつ届いた。
指定せずに始め、完了の知らせが届いた492件には、実行中の知らせが届いていない。
同じ記録で、`schedule`だけを呼んだ応答は722回あり、うち328回は実行中の処理の全部に`NotificationTimeoutSeconds`が付いていた。
変更後の起動の指示に従った担当の動きは、agyの週の利用枠が0%だったため観測していない。
再検証では、同じ記録で`run_command`の引数と`still running after`・`finished with result`の知らせを処理のIDで対応付け、`schedule`だけの応答を数える。
