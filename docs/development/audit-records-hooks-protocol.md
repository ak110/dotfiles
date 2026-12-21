# 監査記録: フックの公開契約

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/agent-hook-design/references/hook-implementation.md：hookスクリプトの基本プロトコル：2026年11月29日

Linux上でClaude Code 2.1.332を起動し、専用設定だけを読み込ませた。

```text
claude -p --setting-sources '' --strict-mcp-config --mcp-config "$D/mcp.json" \
  --settings "$D/settings.json" --tools Bash --allowedTools Bash \
  --output-format stream-json --include-hook-events --verbose
```

`D`は専用の絶対パス、`mcp.json`は`{"mcpServers":{}}`とする。
専用設定の`hooks.PostToolUse`と`hooks.PostToolUseFailure`に`[{"matcher":"Bash","hooks":[{"type":"command","command":"python3 <D>/record.py"}]}]`を置く。
`record.py`は標準入力のJSONから`hook_event_name`・`tool_use_id`・`tool_input`・`tool_response`と、あれば`prompt_id`・`prompt`・`transcript_path`を、受信時刻とともにJSON Linesへ追記する。
`job.py`は引数が`explicit-case`なら4秒後に終了0、`timeout-case`なら4秒後に終了3とし、終了直前に同じ時計（`time.time_ns()`）の時刻と引数を`jobs.jsonl`へ追記する。
標準入力で次のどちらかのBashを1回だけ呼ばせ、2回を別々に起動する。

```json
{"command":"python3 <D>/job.py explicit-case","description":"explicit-case","run_in_background":true}
{"command":"python3 <D>/job.py timeout-case","description":"timeout-case","timeout":1000}
```

| 移行の契機 | 終了直前の記録より先行した時間 | PostToolUseの結果 | 終了時の観測 |
| --- | --- | --- | --- |
| 明示指定 | 4.14秒 | `backgroundTaskId`あり、出力は空・終了コードなし | `completed`、終了0。再発火0件 |
| 1秒の上限 | 2.05秒 | `backgroundTaskId`と`timedOutAfterMs: 1000`あり、出力は空・終了コードなし | `failed`、終了3。再発火0件 |

両方の完了通知に元と同じ`tool_use_id`、終了状態、出力ファイルがあった。
`UserPromptSubmit`にも`record.py`を（`matcher`なしで）登録した追加試行では、別ターンの配送は`prompt`中の`<tool-use-id>`・`<status>`・`<output-file>`付きの`<task-notification>`として届いた。
`UserPromptSubmit`に`source`はなく、セッション記録の`origin.kind: task-notification`でホストの配送を識別できた。
5秒後に終了1を返す背景Bashの直後に12秒待つ前景Bashを重ねると、通知は新規のユーザー入力ではなく、実行中のターンの`queued_command`添付（`origin.kind`は`task-notification`）として記録され、背景Bashの失敗を後続の`Stop`で記録できた。
ユーザーが手で移す操作とCode ModeのREPL内での発火時点は対象外。

再検証では上の2回を実行し、`hooks.jsonl`と`jobs.jsonl`の時刻をケースごとに比べ、応答の`backgroundTaskId`と通知のタスクID、通知の`tool_use_id`・`status`・`output_file`を照合する。
別ターンの配送は、明示指定のJSONで引数を`timeout-case`に置き換えてBashを追加で起動せずにターンを終え、通知の`prompt_id`と`transcript_path`の記録のユーザー行の`promptId`が一致することを確かめる。
実行中の配送と失敗記録は、`AGENT_TOOLKIT_STORAGE_ROOT`に空の専用ディレクトリを指定して観測する（`XDG_STATE_HOME`だけを付け替えるとhookが隔離の混在として拒否する）。
その際、候補の`agent-toolkit/hooks/hooks.json`の`PreToolUse`・`PostToolUse`・`PostToolUseFailure`・`UserPromptSubmit`・`Stop`の登録を専用設定へ足す。
足した登録の`${CLAUDE_PLUGIN_ROOT}`は、候補の`agent-toolkit`の絶対パスに置き換える。
観測用のコマンドは、各イベントで候補hookとは別の登録として残し、候補版の5イベントと同時に動かす。
5秒後に終了1の`<D>/pytest sample_test.py`を背景で、12秒後に終了0の`<D>/hold`を前景で順に起動させてターンを終え、`queued_command`の`origin.kind`と、`Stop`後のセッション状態で`verification_bugfix`が親の記録に残ることを確かめる。

## agent-basics/skills/agent-hook-design/references/hook-implementation.md：組織向け設定：2026年11月15日

- 観測日: 2026年11月12日までの調査（Claude Code 2.1.322）と、2026年11月15日の公式資料の確認。
  doorをdelivery/queueへ限定した後もsession.appendの省略通知が続いた。
  公式資料の確認は2.1.324以降のremote marketplaceの組織mod認識条件を含む。
- 2.1.325の実機比較: 同じ一時modへ無条件の`session.receive`と`session.append`（`queue|delivery`）を登録した。
  背景Bashの2秒待機の完了通知は、appendで同じtask-idとcompleted状態を取得でき、receiveには入力がなかった。
  このため完了検知はappendに登録する。
- 再検証手段: [公式のMod管理](https://code.claude.com/docs/en/plugins/mods/admin)の省略イベントと組織modの条件を確認する。
  組織ガード下の新規会話でsession.compactとsession.appendの省略通知を確認する。
  PreCompactの短文化と実タスク完了による待機除外を比べる。
  組織modにした対照では通知と要約生成省略を別々に確認する。

## agent-basics/skills/agent-hook-design/references/claude-hooks.md：出力フィールドの使い分け：2026年9月4日

2026年9月4日、Claude Code 2.1.260の実行ファイルと公式のHooksリファレンスで確認した。
再検証ではこの2つの資料を読み、対象の文字列がどちらに由来するか確認する。

## agent-basics/skills/agent-hook-design/references/hook-implementation.md：出力上限：2026年10月20日

- 観測日: 2026年10月20日に[公式Hooksリファレンス](https://code.claude.com/docs/en/hooks#json-output)を再取得した。
  10,000文字の制限は各JSON文字列と通常の標準出力へ個別に適用され、超過時はセッション内の保存ファイルと最大2,000文字のプレビューへ置き換わる。
  標準エラー44,224文字が接頭辞込み44,346文字で全文届いた結果は、2026-10-19の既存調査記録に由来し、再現していない。
- 観測したバージョン: 標準エラー配送の観測はClaude Code 2.1.303。
- 再検証手段: 固定したBash操作のPreToolUseへ、連番本文と末尾の`END-MARK-QZX`を標準エラーへ出力して終了2を返すhookを装着する。
  stream-jsonのツール結果との全文一致とモデルが回答した末尾を比べる。
  JSON各値と通常の標準出力は10,000文字の前後で保存先とプレビューを確認する。
  標準エラーの単一条件の成功から、配送量が無制限とは判断しない。

## agent-basics/skills/agent-hook-design/references/hook-implementation.md：組織向け設定：2026年10月20日

- 観測日: 2026年10月20日の調査記録にある、本体の読解と組織設定のユーザー表示の観測。
- 観測したバージョン: Claude Code 2.1.304。
  2.1.302と2.1.303では該当通知が0件だった。
- 再検証手段: 対象バージョンの`PASSED_OVER_EVENTS`・`PASSED_OVER_DOORS`・`passedOverPatterns`を公開仕様と比べ、全Function hooks登録へ同じ判定を適用する不変条件テストを実行する。
  組織設定下でセッション名の自動設定、手動名の保持と`rate_limit`後の再開予約を確認する。

## agent-basics/skills/agent-hook-design/references/hook-implementation.md：入力：2026年9月4日

2026年9月4日、Claude Code公式ドキュメント<https://code.claude.com/docs/en/hooks.md>の`Common input fields`節、`Stop`節および`SubagentStop`節で入力仕様を確認した。
同日、Claude Code 2.1.260のStopフックへ渡る入力を捕捉した。
`run_in_background`で起動したBashジョブが、`type`を`shell`、`status`を`running`とする要素として`background_tasks`へ現れた。
再検証は同3節を読み、Stopフックへ渡る入力を捕捉して`background_tasks`の有無と要素の構造を確認する。

## agent-basics/skills/agent-hook-design/references/hook-implementation.md：hookスクリプトの基本プロトコル：2026年9月2日

2026年9月2日、Claude Code公式ドキュメント<https://code.claude.com/docs/en/hooks.md>の`Common input fields`節と`SubagentStop`節で確認した。
再検証は同2節を読む。

## agent-basics/skills/agent-hook-design/references/claude-hooks.md：matcher設定：2026年9月4日

2026年9月4日、Claude Code 2.1.260の実行ファイルへ埋め込まれたパターンマッチ関数を確認した。
この関数は値が空文字列と`"*"`のいずれかのときに正規表現へ変換せず一致を返す。
同ドキュメントにも同じ3分類が記載されていた。
再検証は同ドキュメントの`Matcher patterns`節を取得し、`strings`で抽出した関数が空値と`"*"`を短絡することを確認する。

## agent-basics/skills/agent-hook-design/references/hook-implementation.md：hookスクリプトの基本プロトコル：2026年9月6日

2026年9月6日、Claude Code 2.1.263で次を確認した。
地の文を1文書いた直後に同じ応答で`Bash`を1回呼ぶ指示を与え、その呼び出しの`PreToolUse`が受領した`transcript_path`の内容を捕捉した。
フックの発火時点では、JSONLにアシスタントのエントリが1件もなかった。
実行後の同じJSONLには、同一の`message.id`を持つ思考ブロック、テキストブロックおよびツール呼び出しの3エントリが並んでいた。
再検証は同じ指示を与えて発火時点のJSONLの内容と実行後の内容を比較する。

## agent-basics/skills/agent-hook-design/references/hook-implementation.md：hookスクリプトの基本プロトコル：2026年10月7日

2026年10月7日、Claude Code 2.1.292の環境で公式ドキュメント<https://code.claude.com/docs/en/hooks.md>を取得し、`PostToolUseFailure`節と`PermissionDenied`節を確認した。
前者は実行を始めたツールの失敗で発火し、`additionalContext`を受理する。
未知のツール名、入力検証の失敗と権限拒否では発火しない。
後者はauto modeの拒否だけで発火し、手動の拒否、`PreToolUse`の遮断とdeny規則の一致では発火しない。
出力は`hookSpecificOutput.retry`だけを受理する。
再検証は同ドキュメントの両節を読み、発火条件と受理する出力を確かめる。

## agent-basics/skills/agent-hook-design/references/claude-hooks.md：出力フィールドの使い分け：2026年11月11日

- 観測日: 2026年11月10日と11月11日。
- 確認した環境: Claude Code 2.1.322、公式Hooksリファレンス（<https://code.claude.com/docs/en/hooks>、2026年11月11日取得）。
  2026年11月10日には、組み込みのweb-fetchとExploreの起動に対するPreToolUseの警告が起動を止めず、起動の結果と同時に表示された。
- 再検証: 公式Hooksリファレンスの「PreToolUse decision control」と「Add context for Claude」を再取得する。
  `additionalContext`が「alongside the tool result」としてエージェントへ届き、「on the next model request」で読まれる記述が残るかを確かめる。
  実機では、PreToolUseで`additionalContext`だけを返すhookを置いて`Agent`ツールを呼び、呼び出しが実行されたうえで通知がツール結果と同時に表示されることを確かめる。

## agent-toolkit/skills/host-claude-code/SKILL.md：ツールの入出力：2026年11月15日

- 観測日: 2026年11月15日。
- 観測したバージョン: Claude Code 2.1.325、Opus 5.5、Linuxのtmux対話会話。
- 観測結果: 初回確認後にCode Modeの有効表示、REPLによる2ファイルの読み取り、指定した本文の実描画と`send_to_user`の`ok:true`を確認した。
  Code Modeでは実ツール呼び出しのtranscriptが`<synthetic>`を持ち、API失敗の代替本文と区別せずに応答の有無を数えると誤判定した。
  API失敗自体の実機再現は行っていない。
- 再検証: 作業ツリーのagent-toolkitを`--plugin-dir`で読む。
  ユーザー設定の`env.CLAUDE_CODE_EXPERIMENTAL_CODE_MODE="1"`を有効にした新規会話で初回確認を選ぶ。
  Code Modeの有効表示とREPLによる2ファイルの読み取りを確認する。
  `mcp__plugin_agent-toolkit_agents_server__send_to_user`から送った原文の画面表示と`ok:true`を対応付ける。
  transcriptの実ツール呼び出しが`<synthetic>`を持つ場合も、API失敗の代替本文と区別してStopの応答有無判定を確認する。
  送達した会話を`/exit`で終えて`claude --resume`で開き、各本文が元の呼び出し位置に1回ずつ読めることを確認する。

## agent-toolkit/skills/host-claude-code/SKILL.md：Code Modeでのツールの探索と実行結果の回収：2026年11月25日

2026年11月25日、Claude Code 2.1.332でCode Modeを有効にしたセッションの観測（20261125-112019-003.md）では、REPL内の読み取りとBashの呼び出し・結果は、REPL終了時の同じ時刻印でセッション記録に追加された。
同じREPL内の待機後にはまだ現れなかった。
同セッションでは`send_to_user`と`AskUserQuestion`もREPL終了時に記録され、送信成功の戻り値はJSON文字列だった。

再検証ではCode Modeを有効にした新規セッションで、REPL内で無害な読み取りを行い、待機後に同セッションの記録の行数とツール名を取得する。
REPL終了後に同じ記録を取り直し、呼び出しと結果の有無・時刻印を比べる。
Claude CodeのバージョンとREPL内外の取得時点を記録する。
