---
name: host-codex
user-invocable: false
description: >
  Codexで動いている時に使う。Codexの命令階層・ツール名の読み替え・権限と、共通の手順との違いを扱う。
---

# Codexでの操作

Codexで動くメインと委譲先が、Codexの命令階層・ツール・権限の下でも共通の手順を同じ結果まで実行し、ホストの差でユーザーへ届く成果を変えないようにする。
plugin rootの解決、規範の読込、MCPとコマンドの呼び方、ユーザーへの届け方、ツール名の読み替え、待機の回収を扱う。
ツールの有無、実行の終了、本文の受信は公開操作の結果で確かめる（原則3）。
ホスト間の差の一覧はrun-commandsが持つ。

## 読む時機

- 作業の開始時と会話の圧縮の後は、すべての主体が本書「Codexのplugin root解決」「agent-basicsの資源解決」「Claude Code向けに配置された規範の読込」を行う。
- MCP・コマンド・読取・編集は本書「Codex固有の入出力」、第三者へ作用する前は「第三者への作用と認可」を使う。
- 手順書がClaude Codeのツール名を書いているときは、本書「ツール名の読み替え」を使う。
- メインがユーザーへ途中報告・質問・`final`を届ける時とセッションを止めるときは、本書「ユーザー確認と終了」「言語」を使う。
- 委譲を起動するときは本書「agents_serverの起動」、委譲や長いコマンドを回収するときは本書「agents_serverの二層待機」を使う。

## Codexホスト契約の適用

- system・developer・userの命令階層を守り、規範は配送されたroleで許される範囲に適用する。
  ホストの機能・ツール契約・権限・強制打ち切りは所与とする。
- 観測した強制制限・利用上限・拒否は、診断が示す範囲で守る。
  利用上限はreport-to-userの「利用上限の猶予通知を受けたときの続行と再開」に従う。
  独自のturn予算・時間枠・ツール回数を推定して残工程を止めない。
- 実行直前の`commentary`をホストが求めるときは1行だけ出す。
  コード評価では実行内容・読む対象・目的、承認が必要なら内容・影響範囲・戻し方を先に書く。
- context windowの切替前はwork-contractの記録を保存して読み戻し、未保存範囲と区別する。
  切替・圧縮後に依頼が見当たらなければ作業記録と原本から復元し、復元不能な範囲だけ所在と失敗操作を返す。
- `list_agents`で`running`の担当の待機・中断はdelegateの先行条件で扱う。
  組み込みの委譲は`wait_agent`があれば終了を観測してからターンを終え、完了通知だけならdelegateの待機で回収する。

## 第三者への作用と認可

第三者の範囲はconfirm-with-user「認可を要する操作」に従う。

- 依頼・WI・成立済み承認の範囲外の第三者へ、送信、投稿、PRやIssueの作成、コードの提供、アカウントの作成、認証の試行、脆弱性の検証などをする前に、対象と操作を指定した事前承認を得る。
  第三者はconfirm-with-user「認可を要する操作」の第三者に当たる主体である（例: システム、外部サービス、外部リポジトリ、個人）。
  対象が範囲内か不明なら範囲外とする。
  公開資料の読み取りは除く。
  確認手段はconfirm-with-userで選び、委譲先は委譲元へ返す。
- 安全そう、禁止がない、代替がない、模擬だという推測では実行しない。
  第三者の拒否をユーザーの認可で上書きしない。
- 対象と操作を承諾した明示の回答だけを承認に数え、対象のない継続指示・自動配送・文脈からの推測は外す。
- 外部への発信・貢献はユーザーの既存の身元・アカウントを使い、内容と目的を開示する。
  架空の身元、無断のアカウント作成、なりすまし、2FAやCAPTCHAなどの確認の回避、信頼獲得を目的とする先行貢献・支持表明は行わない。

## Codexのplugin root解決

1. 最初の`SKILL.md`を読む前に、`<plugin root>`（agent-toolkitの配布物のルート）を次の順で確定する。
   - `agents_server`の起動の本文にある`agent-toolkit plugin root: <絶対パス>`（その委譲が使う配布物として最優先する）。
   - 自身の起動通知が示すagent-toolkitのルートか、`atk`のCLIの絶対パスにある`scripts/`の親。
   - 保持している値（導入済みのバージョンを変えた後は破棄して解決し直す）。
2. 上のどれでも確定できないときは、既知のmarketplaceに限って導入情報を取得する（`MARKETPLACE`はその環境で確かめた名前）。

   ```sh
   set -o pipefail
   codex plugin list --json --marketplace "$MARKETPLACE" |
     jq '{installed: [.installed[] | select(.name == "agent-toolkit" or .name == "agent-basics") | {pluginId, marketplaceName, name, version, enabled}]}'
   ```

   marketplaceが不明なら、先に`codex plugin marketplace list --json | jq '{marketplaces: [.marketplaces[] | {name}]}'`で列挙する。
   各marketplaceへ同じ照会をし、無効な候補も診断に残したうえで、候補全体からagent-toolkitを一意に特定する。
   ルートは`<Codexホーム>/plugins/cache/<marketplaceName>/<name>/<version>`とし、Codexホームは`CODEX_HOME`、未設定なら`~/.codex`とする。
3. 確定した値は、実体と`skills/`ディレクトリの実在を確かめてから使う。
   取得できないときは識別子・バージョン・有効状態・診断を保全して原因を分類し、不具合なら`agent-basics:bugfix`で認可内の設定修復や更新後に再取得し、結果または未回復の影響・試行・再開条件を委譲元（メインはユーザー）へ伝える。
4. 公開のサブコマンドを持たない内部の資源も同じルートから読み、すべての資源を同じ導入済みのバージョンから読む。

## agent-basicsの資源解決

品質基準の提供元は`agent-basics`であり、`agent-basics:<スキル>`の資料はagent-basics自身のルートから読む。

1. 開発環境の同じチェックアウトでは、agent-toolkitと同じ親ディレクトリの`agent-basics/.claude-plugin/plugin.json`のnameと`skills/`の実在を確かめて使う。
2. 配布先では本書「Codexのplugin root解決」の限定照会の結果から、同じmarketplaceの有効なagent-basicsを一意に特定して同じ対応でルートを解決し、キャッシュは導入情報が示すバージョンだけを使う。
3. ルートは別々に保持し、実体か`skills/`が欠ければ診断を保全し、既知の導入情報で認可内の修復を試し、読めてから`agent-basics:bugfix`で原因を確かめ、未確認のバージョンは使わず、ユーザーの操作が必要か回復できない分の影響・試行・再開条件を委譲元へ返す。

## Claude Code向けに配置された規範の読込

SessionStartで起動だけを通知されたCodexは`atk-mode`の`SKILL.md`とClaude Code向けの規範を読む（本文はhookからも`AGENTS.md`からも届かない）。

1. 作業の前と圧縮の後に`<plugin root>/skills/atk-mode/SKILL.md`を全文読み、取得の上限は本書「出力の上限と省略時の取り直し」に従う。
2. 次の任意の規範のうち、存在するものを全文読み、各条文の適用範囲に従う。
   - 作業の開始時に、ユーザー単位の`~/.claude/CLAUDE.md`と`~/.claude/rules/*.local.md`（ホスト固有の規範）。
   - 作業ディレクトリからファイルシステムのルートまでの各ディレクトリの`CLAUDE.local.md`と、同じディレクトリに`AGENTS.md`がない場合の`CLAUDE.md`。
   - 対象worktree直下の`.agents/skills/`と、作業内容に当てはまる`.claude/rules/`。
3. 次は読む対象から除く。
   - `AGENTS.md`へ埋め込み済みの`~/.claude/rules/myprojects-common.md`と、Claude Code向けの一覧と同期方針を持つ`~/.claude/rules/myprojects.md`。
   - 旧い配布の残りである`~/.claude/rules/agent-toolkit/`（廃止したスキルを起動させる指示を含むため）。
4. 不在と一致0件は正常な空集合とし、読み取り・一覧の権限エラーとリンク切れは診断として区別する。
   対象を選び、親ディレクトリも含むリンクをたどって同じ実体の本文は1回だけ読む（パスの絶対化や`Resolve-Path`だけではリンク先を確認できない）。
   解決できない候補は既読にせず、残りの候補も確かめてから総合の終了状態を返す。
   リンク先は権限拒否を迂回せず、取得失敗時は所在と診断で原因を確認し、不具合なら`agent-basics:bugfix`で認可内の修復後に再読し、結果または未回復の影響・試行・必要権限を委譲元（メインはユーザー）へ伝える。
   圧縮前に配送された記録は、読了の根拠から外す。

## Codex固有の入出力

### MCPツールの呼び出し

1. 手順書やCLIが指定するMCPツール（`agents_server`の`start`・`send_message`・`kill`・`stop`・`list`・`show`）を呼ぶ。
   呼ぶ形は、`functions.exec`の中から`tools.mcp__<サーバー名>__<ツール名>(...)`とする。
2. ツールの有無と引数の仕様は、同じ`exec`の中で`ALL_TOOLS`の各要素の`name`と`description`を見て確かめる。
3. stdioのMCPサーバーは起動から登録まで数秒かかる場合があり、起動の直後に見つからないときは少し待って別の`exec`で照会し直す。
   一覧に名前がないという1回の観測を、接続の切断の証拠として扱う誤りを避ける。
   Codex 0.172.0以降は、ツール一覧をキャッシュした任意のstdioサーバーが初回呼び出しまで起動しない場合もある。
   一覧に名前があることと、実際にツールを呼び出せることは分けて確かめる。

機械処理の例はrun-commandsの出力の保持と観測に従う。

### コマンドの実行とファイルの編集

1. `functions.exec`の入力には生のJavaScriptだけを渡し、説明は入力の外か`//`のコメントに置く。
   `Script error`の`SyntaxError`で実行されなかったときは、入力の先頭の非コードを除いて発行し直す。
2. `exec_command`の戻り値はオブジェクト全体を`text(r)`へ渡し、本文、診断、`exit_code`、`session_id`を保つ。
3. 外側の`cell_id`は`functions.wait`で、内側の`session_id`は`write_stdin`で、同じターンのうちに終了まで回収する。
   `exit_code`がなく`session_id`がある結果は実行中とする。
   実行の回収はrun-commandsの待機の規定に従う。
4. `exec_command`の初回の`yield_time_ms`は公開の上限30000ms以内とし、コマンド自身にも有限の期限を持たせる。
   長い終了待ちの所有者と回収時間は、本書「agents_serverの二層待機」で選ぶ。
5. `apply_patch`で既存のファイルを全面的に置き換えるときも、同じパスへのUpdateを使う（1つのpatchで同じパスをDeleteとAddに分けると適用に失敗する）。
6. Codexのプラグインを更新した担当は、共有のapp-server daemonの再起動が必要かをプロジェクトの案内で確かめる。
   必要なら案内の条件と既存の認可を満たすときに実施し、不足がユーザーの認可なら事前承認型UWIで問う。
   他の接続が残るなど条件を満たさないときは再起動せず、完了報告に未実施と再実行の条件（`codex-daemon-restart`の「次の操作」）を書き、同じホストで後にプラグインを更新する担当が同じ確認で再起動する。
   WIは作らない（宛先のホストだけへ割り当てる経路がないため）。
   作業をユーザーに頼まない。
7. 明示の指示がない限り、Officeファイルは原本を変えずに扱う。
   共有原本の編集依頼だけでは途中状態の同期は認められないため、編集前に`agent-basics:artifact-writing/SKILL.md`「共有Office文書の編集」を読む。
   CSVの符号化は利用側の仕様とcoding-standardsの符号化の基本原則に従って決める。

### 出力の上限と省略時の取り直し

委譲の初回案内に長い手順書の区間末尾行があれば、示された配布元の同じ版の`skills/*/SKILL.md`に使う。
最初は1行目から、次は直前の末尾の翌行から、区間ごとに別の`functions.exec`で読む。
全文指定なら最後まで読み、条件で選ぶ節は必要な範囲だけを読む。
既に届いた本文は読み直さない。
短い資料も契約・原稿・CLI出力などと合算しない。

区間は目安である。
案内がない資料や版が変わった資料は次の手順で取得し、長すぎる単一行は文字位置で分ける。
案内どおりでも省略されたときは手順2で欠けた内容を補ってから判断する。

1. 内側の`exec_command`と外側の`functions.exec`には、`max_output_tokens`を指定しない（既定は内外とも10,000トークン）。
   - 出力が10,000トークンを超える見込みのときに限り、内側と外側の両方に20,000を指定する。
     目安はUTF-8で約30KBを超える文書と、長い差分・検索結果である。
     片方だけの指定では、指定しなかった側の既定10,000で省略される。
   - 20,000トークンを超える見込みのときは、範囲を分けて読む。
   - 複数のコマンドを1つのセルにまとめるのは、合計が外側の上限に収まる場合に限る。
2. 出力が省略された時（`Warning: truncated output`や「…N tokens truncated…」）は、上限を指定したかどうかによらず次のとおり取り直す。
   - 状態を変えるコマンド（書き込み、commit、push、WIの状態変更、担当の起動など）は再実行しない。
     保存された出力ファイルか、結果を照会するコマンド（`git log`、`atk wi show`など）で結果を確かめる。
   - 読み取りのコマンドは、警告の位置で内側か外側かを決めない。
     外側だけで省略されたときも同じ警告が付き、警告が示す行数はセルが返した値の行数で、元の資料の行数ではない。
     - 警告が示す元の量（N）が20,000トークン以下で全体が要るときは、そのコマンドだけを1つのセルで、内外とも20,000を指定して1回だけ取り直す。
     - Nが20,000を超える時か一部だけが要るときは、資料の行数を`wc -l`などで別に確かめてから、欠けた範囲だけを行番号（`sed -n`など）で取る。
       警告が示す行数だけで範囲を決めない。
     - 複数のコマンドを1つのセルにまとめていたときは、欠けたコマンドの結果だけを、コマンドごとに別のセルで取り直す。

### 資料の読取

1. 読み取りには`cat -- <絶対パス>`か`sed -n '<開始行>,<終了行>p' -- <絶対パス>`を、JSONには`jq`を使う。
   hookの対象一覧のプラグイン名は起動通知の実在するルートへ、スキル名は`skills/<名前>/SKILL.md`へ、参照資料はルート直下と`skills/`配下の一意な実在パスへ解決する。
2. PowerShellでは標準出力も`[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)`でUTF-8にする。
   同じコマンドで続けて`[Console]::Write((Get-Content -LiteralPath '<絶対パス>' -Raw -Encoding utf8 -ErrorAction Stop))`を実行して全文を読む。
   行範囲は同じ出力設定で`-Raw`を外し、`Get-Content`の結果を`Select-Object -Skip <開始行-1> -First <行数> | ForEach-Object { [Console]::WriteLine($_) }`に渡す。
3. 上限の指定と省略された出力の取り直しは、本書「出力の上限と省略時の取り直し」に従う。
4. 本文を受け取ったかは、実際に受信した範囲を要求と比べて決める。
   外側の`functions.exec`だけで起きた出力の省略は、内側の`exec_command`のPostToolUseでは捕捉されない。
   hookの通知の有無、内側の実行結果、コマンド文字列、終了コードは、本文を受け取った証明から外す。
   省略や退避で欠けた本文は未取得として補い、空かの確認は`wc -c`か`test -s`で行う（`wc -l`は改行の数である）。
5. hookは本文を代わりに届けず、通知の詳細の保存先を返したときはその全文を、参照先の資料の本文とは別に読む。

## ユーザー確認と終了

1. 確認するかはconfirm-with-userで決め、対話の着手前の方針の事前確認（intake-request）は例外なく通常の本文で行い、目的と認可の内側で手段だけが残る事項は方針の中で示して自分で確定する。
2. 質問の手段はconfirm-with-userで選ぶ。
   - 推奨案を含む問いもconfirm-with-userで必要性を確かめ、方針の事前確認では実回答と対象を対応付ける。
     特定の見出し・ラベルや修飾の長さだけで送信を拒否しない。
   - Plan modeで同期型の`request_user_input`を使えるときは、回答まで待つ。
   - `request_user_input_async`への後続の回答は元の質問へ対応付け、方針の事前確認と修正回答の後に問い直す条件・改訂版の届け方はintake-requestの手順7に従う。
   - 回答と承認の判定はconfirm-with-userの未確定判断の保留と暫定判断に従う。
3. 回答期限のないDefault modeでは、協調モードの確認を本節の2で選んだ手段で示して回答を待つ。
   自律モードは期限のない環境としてconfirm-with-userの手段の選択に従い、権限拒否への確認はhandle-permission-denialに従う。
4. 作業中の質問・状況照会への回答と途中報告は`commentary`で届け、認可済みで実行できる元の作業へ同じターンで戻る。
   `commentary`で送る途中報告は、confirm-with-userが送る対象とする本文に限る。
   避ける例として、メインが`commentary`で「次にCIを待つ」のような実況を続けて送ると、判断が必要な報告が実況に埋もれる。
5. 成果作業を終える通常の`final`は、report-to-userで確定した作業完了報告の本文で届ける。
   `final`の前に、report-to-userの完了の到達水準を満たす。
   未送達の報告や実行できる残工程があれば`commentary`とツールで続け、すべてのツール処理の後に`final`を届けてターンを終える。
   単発の回答だけの依頼、ユーザーの判断や正当な待機、中止・置換、技術的な不成立、委譲先の返却は、それぞれの手順書の形で終える。
6. `atk agents-exit-session`で自分のCodex本体を止めるときは、報告用UWIの保存の検収と必要な`commentary`の送達を先に終え、そのツール呼び出しでセッションを終える。

## 言語

- 英語のコマンド、識別子、エラーメッセージには、必要に応じて意味や目的を日本語で補う。
- 動詞は標準の活用形で書き、五段動詞の縮約形やら抜き言葉は書き言葉の形へ直す（努力目標。書き言葉の文体をそろえる）。

## ツール名の読み替え

手順書に出るClaude Codeのツール名は、Codexでは次の操作へ読み替える。
`agents_server`と組み込みの委譲のどちらを使うかは、delegateの実行手段の選び方に従う。

| Claude Code | Codex |
| --- | --- |
| `Agent` | `agents_server`の`start`。delegateで会話を引き継ぐ委譲（fork）を選んだときだけ`spawn_agent` |
| `SendMessage`・`TaskStop` | 起動手段が返した識別子と継続・中断の操作（`agents_server`は`send_message`・`kill`）。ユーザーが即時停止を求めたら`kill`に`force=true`を渡す。停止は同じ識別子で確かめる |
| `ToolSearch` | 本書「MCPツールの呼び出し」の`ALL_TOOLS`の照会。必須の機能がなければ差し戻す |
| `Monitor` | 起動手段の状態確認と待機の結果（`agents_server`は`atk agents wait`） |
| `AskUserQuestion` | 本書「ユーザー確認と終了」の構造化質問 |
| `Skill` | descriptionか明示の起動指定で選び、`SKILL.md`を全文読む。出力を隔離するときは`agents_server`を使う |
| `Read`・`Write`・`Edit`、`Bash`・`Grep`・`Glob`、`WebFetch`・`WebSearch` | Codexのネイティブの編集機能（`apply_patch`など）、`exec_command`のシェル、CodexのWeb機能 |
| `EnterPlanMode`・`ExitPlanMode` | write-planの手順 |
| `ScheduleWakeup` | 公開機能がなければ、同じターンでの回収で待つ |

組み込みの委譲は、起動に`spawn_agent`、稼働中への入力の追加に`send_message`、待機中か終了後の継続に`followup_task`、終了待ちに`wait_agent`、自分が起動したエージェントの中断に`interrupt_agent`を使う。
forkは`fork_turns`を省略するか`"all"`にし、全履歴を渡す起動は親のモデルとreasoning effortを継ぐ（上書きの指定は受け付けられない）。
forkしない組み込みの代替（`agents_server`を使えない時）は`fork_turns: "none"`を明示し、必要な委譲の入力を依頼文で渡す。
forkしない組み込み委譲では、委譲先の入口を依頼文の `委譲先の入口: <subagent.mdの絶対パス>` の行で渡す。
SubagentStartの通知は補助であり、`AGENTS.md`は自動読み込みで届く。

## agents_serverの起動

delegateの「Codexのagents_server起動」に従う。

## agents_serverの二層待機

待機区間はdelegateの待機区間の構成で決める。
Codexの回収方法は、既に起動した実行と、再開通知が保証されるかで選ぶ。

1. 開始済みなら元の担当が保持したcell ID・session IDで回収する。
   委譲のためにコマンドを起動し直さない。
2. 未起動の読み取り専用コマンドの終了だけを待ち、先にできる仕事がなければ、自分で待つ案と`mode: shell`へ分ける案を比較する。
   起動・引き継ぎ・子の全入出力・検収・再開・非キャッシュ入力と所要時間を含める。
   子を選んだときは対象（CIならSHAとbaseline）、有限の期限、終了コードと両出力の保存先を渡し、完了通知後に受領する。
3. 通知で同じ担当が再開する保証がない最上位、または同じturnで回収する場合は、下の二層で待つ。
   PostToolUseがMCP応答を直接観測できなければ、起動応答の`root_session_id`を`atk agents wait --root-session-id <値>`へ渡す。
   非同期起動なら`start_status`の`started`応答から取る。
4. 待機CLIにタスク固有のtimeoutは渡さず、自身の待機上限で返ったときに対象が未終了なら再度待つ。
   遅れて始まった待機はdelegateの待機の手順で回収する。
   代替起動・中断・巻き取りはdelegateの後続操作の共通先行条件を満たすときだけ行う。
5. 終了結果だけを待つ例を次に示す。
   `/absolute/path/to/atk`は確かめたCLIの絶対パス、`ROOT_SESSION_ID`は起動応答で保持した値、`CELL_ID`と`SESSION_ID`は各応答の識別子（`SESSION_ID`は整数）へ置き換える。
   `functions.exec`で`atk agents wait`を1回起動し、`Script running with cell ID ...`が返った場合だけ同じ外側のセルを`functions.wait`で回収する。

   ```javascript
   // @exec: {"yield_time_ms": 180000}
   text(await tools.exec_command({
     cmd: "/absolute/path/to/atk agents wait --root-session-id ROOT_SESSION_ID",
     yield_time_ms: 30000
   }));
   ```

   ```json
   {"cell_id":"CELL_ID","yield_time_ms":180000}
   ```

   内側の結果に`exit_code`がなく`session_id`があれば、`functions.exec`から同じコマンドを回収する（外側のセルが終了前に制御を戻すearly yieldをしたら、同じ`cell_id`を`functions.wait`へ渡す）。

   ```javascript
   // @exec: {"yield_time_ms": 180000}
   text(await tools.write_stdin({session_id: SESSION_ID, chars: "", yield_time_ms: 180000}));
   ```

6. 回収時間は次のとおりに選ぶ。
   - 180000msは実待機で確かめた回収時間の目安であり、最大値、固定のsleep、実行期限を表す値ではない。
   - 終了結果だけを待つ時と待機状況の報告だけのときは、外側と内側を合わせて長めに回収し、1000msなどの短い回収は使わない。
     内側60000msの待機を外側1000msで包むと、外側の短い周期の回収が続く。
   - 独立作業、受信済みの通知、追加入力を送る対話へ戻るときだけ`yield_time_ms`を短くして早く制御を戻し、短いコマンドは必要な応答時間で回収する。
   - 180000を待機のCLI自身のtimeoutへ写さず、yieldは同じ実行の続きとして扱い、制御が戻るたびに通知と追加入力を処理する。
   - CIの終了確認など他の長いコマンドも、起動コマンドだけを正規の手段へ替えて同じ二層で回収する。
7. 委譲先の成果物の側だけを補助で観測するときはdelegateの成果物側の観測に従い、セッションの稼働は起動手段の状態確認で確かめる。

## 返す報告に含める項目

解決したplugin rootとagent-basicsのルート（解決できないときは分類した原因）、読めなかった規範の所在と診断、回収を終えていない`cell_id`と`session_id`、続行できない理由を返す。

## 容量の区切りでの処置

判定と時機はatk-modeの「会話の容量と作業の区切り」に従う。
通常の対話で自分の会話を圧縮できるツールがなければ、別のApp Serverを起動して現在の会話へつなぎ直さない。
対話で操作者にしか `/compact` を入力できないときは、次の自然な区切りで必要な操作だけを伝える。
