---
name: host-codex
user-invocable: false
description: >
  Codexで動いている時に使う。Codexの命令階層・ツール名の読み替え・権限と、共通の手順との違いを扱う。
---

# Codexでの操作

守る結果: Codexの命令階層・コード評価型MCP呼出・二層待機の仕様下で共通手順を完遂し、ホスト差による成果の欠落や無認可作用を防ぐ。

ホスト間比較は`agent-toolkit:run-commands/references/hosts.md`にある。

## 読む時機

- 開始時と圧縮後は「Codexのplugin root解決」「agent-basicsの資源解決」「Claude Code向けに配置された規範の読込」を読む。
- 入出力・第三者作用・ツール読み替え・ユーザー確認・委譲起動と二層待機は対応する各節を読む。

## Codexホスト契約の適用

- system・developer・userの命令階層と所与のホスト権限・制限を守る。
  勝手な打ち切りを防ぐため独自のturn予算・時間枠・ツール回数を推定して残工程を止めず、利用上限は`agent-toolkit:report-to-user/references/usage-limit.md`に従う。
- 実行直前の`commentary`要求時は1行だけ出す（コード評価は内容・対象・目的、要承認操作は内容・影響範囲・戻し方を明記）。
  context window切替前は`agent-toolkit:work-contract/SKILL.md`を保存・再読して復元不能範囲だけを報告する。
- `list_agents`の稼働中担当制御は`agent-toolkit:delegate/SKILL.md`に従い、組込委譲は`wait_agent`で終了観測してからターンを終える。

## 第三者への作用と認可

守る結果: 第三者への外部作用で無断送信・なりすまし・確認回避を一切起こさせない（原則4）。

- 依頼・WI・成立済み承認の範囲外の第三者（システム・外部サービス・外部リポジトリ・個人で、不明時は範囲外）へ作用する前に、対象と操作を明示した事前承認を得る。
  対象操作は送信・投稿・PR/Issue作成・コード提供・アカウント作成・認証試行・脆弱性検証とする（公開資料読取は除外、委譲先は委譲元へ返す）。
- 誤作用を防ぐため「安全そう・禁止なし・模擬」の推測や対象不明の継続指示を承認扱いせず、第三者の拒否もユーザー認可で上書きしない。
- 外部発信・貢献はユーザー既存の身元を使い内容と目的を開示する。
  不正アクセスや信用毀損を防ぐため、架空身元・無断アカウント作成・なりすまし・2FAやCAPTCHA回避・信頼獲得目的の先行貢献や支持表明は行わない。

## Codexのplugin root解決

1. 初回`SKILL.md`読取前に次の優先順で`<plugin root>`を確定する。
   最優先は`agents_server`起動本文の`agent-toolkit plugin root: <絶対パス>`、次は起動通知ルートか`atk`絶対パスの`scripts/`親、最後は同一導入バージョンの保持値とする。
2. 未確定時は既知marketplace（不明時は`codex plugin marketplace list --json`で列挙）へ次を実行して一意特定する。
   ルートは`<CODEX_HOMEまたは~/.codex>/plugins/cache/<marketplaceName>/<name>/<version>`とする。

   ```sh
   set -o pipefail
   codex plugin list --json --marketplace "$MARKETPLACE" |
     jq '{installed: [.installed[] | select(.name == "agent-toolkit" or .name == "agent-basics") | {pluginId, marketplaceName, name, version, enabled}]}'
   ```

   有効・無効の候補全体から`agent-toolkit`を一意に特定する。
3. 実体と`skills/`実在を確かめ、バージョン混在を防ぐため内部資源もすべて同じ導入バージョンのルートから読む（失敗時は診断保全と認可内修復を試み、未回復分を委譲元またはユーザーへ返す）。

## agent-basicsの資源解決

同一チェックアウトの開発環境では親ディレクトリの`agent-basics/.claude-plugin/plugin.json`と`skills/`実在を確認して使う。
配布先では前節の限定照会から同一marketplaceの有効な`agent-basics`キャッシュバージョンを一意解決して別保持する（未確認バージョンの混用を避け、欠損時は診断保全と認可内修復後に原因を確認する）。

## Claude Code向けに配置された規範の読込

1. 作業前と圧縮後に`<plugin root>/skills/atk-mode/SKILL.md`を全文読む（省略対策は「出力の上限と省略時の取り直し」参照）。
2. 実在する`~/.claude/CLAUDE.md`と`~/.claude/rules/*.local.md`、cwdからルートまでの`CLAUDE.local.md`（および同階層`AGENTS.md`不在時の`CLAUDE.md`）を読む。
   併せて対象worktreeの`.agents/skills/`と該当`.claude/rules/`を、リンク実体の重複を除いて1回ずつ全文読む。
3. 重複と廃止指示混入を防ぐため、`AGENTS.md`埋込済みの`myprojects-common.md`、Claude専用の`myprojects.md`、旧配布残骸の`~/.claude/rules/agent-toolkit/`は読込対象から外す。
4. 不在・0件は正常空集合とし、権限エラーやリンク切れは迂回せず診断区別と認可内修復を実施し、圧縮前の既読記録は読了根拠に使わない。

## Codex固有の入出力

### MCPツールの呼び出し

1. `agents_server`の各ツールは`functions.exec`内から`tools.mcp__<サーバー名>__<ツール名>(...)`で呼び、仕様は同`exec`内の`ALL_TOOLS`で確認する。
2. stdio起動遅延や0.172.0以降のキャッシュ未起動を切断と誤認しないよう、直後未発見時は少し待って別`exec`で再照会し、一覧存在と実呼出可否を分けて確かめる。

### コマンドの実行とファイルの編集

1. `functions.exec`には生JavaScriptだけを渡し（非コード混入`SyntaxError`時は除去して再発行）、`exec_command`戻り値は全体オブジェクトを`text(r)`へ渡して`exit_code`と`session_id`を保つ。
2. 外側`cell_id`は`functions.wait`、内側`session_id`は`write_stdin`で同ターン終了まで回収する（初回`yield_time_ms`は30000ms以内としコマンド自身にも有限期限を付ける）。
3. パッチ適用失敗を防ぐため、`apply_patch`での既存ファイル全面置換もDelete+Addに分けずUpdateを使う。
4. プラグイン更新時は案内条件と認可を満たし他接続がないときだけapp-server daemonを再起動し、条件未達時はWIを作らず完了報告へ`codex-daemon-restart`の次操作を残して後続更新担当へ委ねる。
5. 共有原本破損を防ぐため明示指示がない限りOfficeファイル原本は直接変えず、`agent-basics:writing-standards/references/artifact-writing.md`「共有Office文書の編集」に従う。
   CSV符号化は`agent-basics:coding-standards/references/encoding.md`に従う。

### 出力の上限と省略時の取り直し

初回案内の区間末尾行がある長文`SKILL.md`は区間ごとに別`functions.exec`で読み、既読再読や他出力との合算を避ける。

1. 通常は内外とも`max_output_tokens`を未指定（既定10,000）とする。
   約30KB超など10,000超見込み時だけ、片側切り詰めを防ぐため内外両方に20,000を指定する。
   20,000超見込み時は範囲分割し、複数コマンド同梱は合計が上限内のときだけにする。
2. 省略警告（`Warning: truncated output`等）発生時、二重副作用を防ぐため状態変更コマンドは再実行せず保存出力や状態照会で確かめる。
   読取コマンドは元量Nが20,000以下なら単独セル内外20,000で1回取り直す。
   20,000超や部分取得なら`wc -l`等で実ファイル行数を確かめてから行範囲指定で補う。

### 資料の読取

1. `cat -- <絶対パス>`・`sed -n '<開始行>,<終了行>p' -- <絶対パス>`・`jq`を使う。
   PowerShellでは`[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)`を先に設定する。
   続けて`Get-Content -LiteralPath '<絶対パス>' -Encoding utf8 -ErrorAction Stop`でUTF-8読取する。
   全文は`-Raw`と`[Console]::Write`、行範囲は`Select-Object -Skip <開始行-1> -First <行数>`を使う。
2. 外側セル省略の見逃しを防ぐためhook通知や終了0だけで読了扱いせず実受信範囲を確認し、空ファイル確認は`wc -c`か`test -s`を使う。
   通知詳細の保存先が返ったときは参照資料とは別に全文を読む。

## ユーザー確認と終了

1. 確認要否と手段は`agent-toolkit:confirm-with-user/SKILL.md`で決め、着手前の方針確認（`agent-toolkit:intake-request/SKILL.md`）は通常本文で行う。
   目的と認可内の技術手段は質問せず方針内で示して自ら確定する。
2. Plan modeの同期`request_user_input`や非同期`request_user_input_async`の回答は元質問へ対応付け、Default modeの協調確認は回答を待つ。
   自律モードは期限なし環境として手段を選び、権限拒否確認は`agent-toolkit:handle-permission-denial/SKILL.md`に従う。
3. 重要報告が実況に埋もれる害を防ぐため、`commentary`は質問回答と`confirm-with-user`対象の途中報告だけに限定して同ターンで作業へ戻る。
4. 成果作業の`final`は全ツール処理と`agent-toolkit:report-to-user/SKILL.md`の到達水準・報告UWI保存検収を終えてから届け、`atk agents-exit-session`での自己停止は全送達完了後に呼ぶ。

## 言語

英語のコマンド・識別子・エラー文には必要に応じて日本語で意味を補い、書き言葉の標準活用形に整える。

## ツール名の読み替え

| Claude Code | Codex |
| --- | --- |
| `Agent` | `agents_server`の`start`（fork選択時のみ`spawn_agent`） |
| `SendMessage`・`TaskStop` | 起動手段の識別子操作（`agents_server`は`send_message`・`kill`、即時停止要求時は`force=true`） |
| `ToolSearch` | `ALL_TOOLS`照会（必須機能不在時は差し戻し） |
| `Monitor` | 起動手段の状態確認と待機（`atk agents wait`） |
| `AskUserQuestion` | 「ユーザー確認と終了」の構造化質問 |
| `Skill` | `SKILL.md`全文読取（出力隔離は`agents_server`） |
| `Read`・`Write`・`Edit`・`Bash`・`Grep`・`Glob`・`WebFetch`・`WebSearch` | `apply_patch`等の編集、`exec_command`シェル、Web機能 |
| `EnterPlanMode`・`ExitPlanMode` | `agent-toolkit:write-plan/SKILL.md`の手順 |
| `ScheduleWakeup` | 同ターン回収待機 |

組込委譲は`spawn_agent`・`send_message`・`followup_task`・`wait_agent`・`interrupt_agent`を使う。
fork時は`fork_turns`省略か`"all"`（親モデル継承）、非fork代替時は`fork_turns: "none"`と`委譲先の入口: <subagent.mdの絶対パス>`を明示する。

## agents_serverの起動

`agent-toolkit:delegate/references/continuation.md`「Codexのagents_server起動」に従う。

## agents_serverの二層待機

1. 開始済み実行は重複起動を避け保持済みの`cell_id`・`session_id`で回収し、未起動の読取専用待機は自待機案と`mode: shell`委譲案を総費用で比べる。
2. 再開通知保証がない最上位や同ターン回収では下の二層で待つ。
   MCP応答未観測時は`--root-session-id <値>`を渡し、待機CLI自身の待機上限で返ったら未終了時に再待機する。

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

   ```javascript
   // @exec: {"yield_time_ms": 180000}
   text(await tools.write_stdin({session_id: SESSION_ID, chars: "", yield_time_ms: 180000}));
   ```

   外側セルが終了前に制御を戻した場合は同じ`cell_id`を`functions.wait`へ渡す。
3. 短周期ポーリング浪費を防ぐため、待機専念時は内外を180000ms目安で長めに合わせる（1000ms等で包まずCLI自身のtimeoutへも写さない）。
   独立作業や通知処理へ戻るときだけ`yield_time_ms`を短く指定して回収する（CI待機等の長時間コマンドも同様）。

## 返す報告に含める項目

解決した両plugin root（未解決時は分類原因）、未読規範の所在と診断、未回収の`cell_id`・`session_id`、続行できない理由を返す。

## 容量の区切りでの処置

`agent-toolkit:atk-mode/SKILL.md`「会話の容量と作業の区切り」に従い、接続破壊を防ぐため別App Server起動でのつなぎ直しは行わず、操作者入力の`/compact`が必要な環境では自然な区切りで必要操作だけを伝える。
