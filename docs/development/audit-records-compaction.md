# 監査記録: 会話圧縮

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/hooks/compact_conversation.ts：会話圧縮の予約：2026年10月9日

Claude Code 2.1.295で、`CLAUDE_CODE_ENABLE_FUNCTION_HOOKS=1`を設定し、`--plugin-dir`に作業ツリーのagent-toolkitを指定して検証した。
当時の予約は任意指示を受け付けていた。

- 対話UI: モデルが予約した後に現在ターンを終えると、予約の受付と、その後の`Conversation compacted`・`Compacted`表示がPTYに残った。
  人による`/compact`入力はなく、セッションは正常終了した。
- 非対話（`claude -p --verbose --output-format stream-json --include-hook-events`）: モデルがBashのバックグラウンドタスクで65秒待機を起動し、予約後にターンを終えた。
  PreCompact・PostCompact、manual compact境界とホストの圧縮成功結果が現れ、待機終了のtask-notificationから同じ会話が再開した。
- 故障: 隔離プラグインの`command.run`呼び出し直前に一度だけ例外を注入すると、セッションへ失敗原因と再予約可能の通知が届き、モデルの再予約で圧縮が成功した。
  実ホスト自身のコマンド拒否は観測していない。

再検証では隔離ディレクトリで作業ツリーのプラグインを読み込み、対話と非対話の両方でモデルへ引数なしの予約を指示する。
受付応答、ターン終了、ホストの圧縮成功を順に記録する。
非対話はBashのバックグラウンドタスクと組み合わせ、圧縮後に注入された要約から同じ工程を再開でき、同じsessionと担当・監視対象が続行することを確かめる。
故障と再予約は隔離した検証用プラグインだけへ例外を注入して試し、製品のプラグインを改変しない。

## agent-toolkit/hooks/compact_conversation.ts：会話圧縮の予約：2026年10月23日

Claude Code 2.1.309の`claude plugin test agent-toolkit`で、公開modの登録・時計・turn・背景タスク・圧縮APIを使う結合テストを実行した。
`session.compact()`はturn間に呼ぶと、成功のmessages、見送りのskip、例外を別の結果として返した。
外部モデルによる実際の要約生成はこの試験へ含まない。
再検証では公開testコマンドで手動予約を、`wait_compaction_context_test.py`で再起動に使う所有確認を確かめる。

## agent-toolkit/hooks/compact_conversation.ts：原本参照圧縮：2026年11月2日

- 観測日: 2026年11月2日。
- 確認した環境: Claude Code 2.1.316、Claude Agent SDK 0.2.174。
  直接の`/compact`入力は`session.compact`の返却messagesで原本所在へ置換でき、復元turnがReadで元の目的・訂正・認可・未完了を確認した。
  同pluginの`$.session.compact()`予約では、debugの`session.compact skipped: re-entry (the plugin's own code raised it; origin ...)`と`source=compact`のAPI要求を観測した。
  公開`SessionCompactArgs`はinstructionsのみを受け付ける。
- 再検証: 読み取りと予約ツールだけを持つ新規対話セッションへ、目的・色の訂正・認可・未完了を含む検証入力を与える。
  最初は直接`/compact`、別の新規セッションでは予約ツールを1回使いターンを終える。
  原本の圧縮境界、要約要求の有無、復元時のReadと回答を比較する。
  実際の作業セッションは再開しない。
  `claude plugin test agent-toolkit`で公開hook入力のmanual・auto・plugin・precomputeと、記録未解決・失敗時の標準処理を検証する。
  同plugin予約はテストハーネスの外からのplugin入力と区別する。

## agent-toolkit/hooks/compact_conversation.ts：要約モデルを呼ばない圧縮：2026年12月8日

- 観測日: 2026年12月8日。
- 確認した環境: Claude Code 2.1.339（一部は2.1.337の記録）。
- 手元の会話記録（`~/.claude/projects/`、リポジトリ外）では、直近7日の主会話の圧縮52件のうち、2.1.337・2.1.339の手動・自動の48件はすべて原本参照だった。
  LLM要約は2.1.336の1会話の4件だけだった。
- `claude -p`に`--autocompact 100000`と`--debug-file`を付けたメイン会話: 自動圧縮6回がすべて`session.compact (auto): a hook's 1 messages stand …; core never ran`で終わった。
  `source=compact`のAPI要求はなかった。
- 同じ条件でAgentツールの子に読ませた会話: 子の自動圧縮4回で`source=compact`の要約要求が出た（窓100kで1回あたり約12〜18秒）。
- tmux上の対話会話（同じ窓）: 自動圧縮11回がすべて置き換えで終わり、`source=compact`はなかった。
- いずれも`routing through reactive`で、先行要約の経路は出なかった。
  hookの`precompute`の`skip`自体は実機で観測していない。
- 予約の実行方法: 同じpluginからの`$.session.compact()`は、対話会話の2回と、置き換えだけを返す検証用pluginのどちらでも同じ結果になった。
  結果は`session.compact skipped: re-entry (the plugin's own code raised it; origin …)`と`source=compact`の要約要求である。
  同じpluginの`command.run({command:"compact"})`は、そのpluginのhookへ`trigger=manual`で届き、`core never ran`で終わった。
  実会話には`$.session.compact()`の直後の圧縮が原本参照になった例もあるが、再入除外を免れた条件は特定していない。
- 再検証: 使い捨てのディレクトリに大きな文書を置き、上の起動方法で順に読ませて文脈を窓まで増やす。
  デバッグログを`core never ran`、`source=compact`、`precompute`で検索し、メインの置き換えと子の要約要求を数える。
  対話会話はtmuxなどの擬似端末で起動する。
  予約経路は、同じ対話会話で`compact_conversation`を引数なしで1回呼ばせてターンを終える。
  ログに`session.compact (manual)`と`core never ran`の行が出て、`source=compact`と`skipped: re-entry`の行が出ないことを確かめる。

## agent-toolkit/hooks/compact_conversation.ts：会話圧縮の予約：2026年11月4日

- 観測日: 2026年11月4日。
- 確認した環境: Claude Code 2.1.318。
  背景Bashの結果は`result.backgroundTaskId`で識別できた。
  headlessの直接`session.compact`は未対応のHooksErrorを返した。
  slash commandsが有効な同じ隔離会話で`command.run({command:"compact"})`を使うと、compact_boundaryと背景タスクの結果回収を観測した。
  試行では使用量の閾値を縮小し、所有照会と原本所在をfixtureへ差し替えたため、実データでの成立はこの観測の対象外である。
- 再検証: 隔離したheadless会話で手動予約し、turn完了後の`command.run`、compact_boundary、同一会話の背景結果回収を確認する。
  対話画面を持つ会話も同じく手動予約し、turn完了後の`command.run`とcompact_boundaryを確認する。
  `claude plugin test agent-toolkit`で手動予約の成功、自動再開の明示指定、置換hookへ届かない圧縮と例外を確認する。
  通常の作業会話へ検証用の圧縮を送らない。

## agent-toolkit/skills/work-contract/SKILL.md：圧縮と再開の後の復元：2026年12月20日

- 対象: 手順1内の取得から起動までの順序と、同じ順序を案内する`agent-toolkit/agent_toolkit/_hooks/notice_text.py`の`ENTRY_COMPACT_NOTICE`。
- 確認した環境: Claude Code 2.1.353、Code Modeが有効な対話会話、Opus 5.5。
- 観測: 圧縮の後のターンをプラグインの通知で始めると、スキル・エージェント・MCPの一覧は、最初の応答のツール実行の後に会話へ入る。
  その最初の操作の中で`Skill`を起動すると、起動したスキルの本文にも同じ一覧が付き、合計2回（約56,000文字）入る。
  2026年12月19日以降の会話6件の圧縮45回では、43回で2回入っていた（会話の記録はこのリポジトリの外にある）。
  残る2回のうち1回は人の発話で再開して一覧が1回だけ入り、もう1回はスキルを起動しなかった。
- 対照: 2行のファイルへ1行を足す残作業を作業契約に書いて圧縮し、再開してその1行を足す依頼で、圧縮の後の4応答の`cache_creation_input_tokens`の合計を比べた。
  起動の時機を示さない案内は、一覧が2回で80,770トークンだった。
  取得結果が届いた後の次の操作で起動させる案内は、3回の試行とも一覧が1回で、56,281、54,996、56,081トークンだった。
  応答の回数は増えなかった。
- 会話の開始では、スキルを起動した98会話のすべてで一覧は1回だった。
- 再検証: 使い捨てのGitリポジトリで、tmux上の対話会話を、Code Modeを有効にして`claude --plugin-dir <作業ツリー>/agent-toolkit`で起動する。
  作業契約に残作業を書かせ、`resume=true`の`compact_conversation`を1回呼ばせてターンを終える。
  会話の記録の`compact_boundary`より後で、次の2つを確かめる。
  `agent-toolkit:atk-mode`を起動する`Skill`の呼び出しが、作業契約と要約の取得結果より後にあること。
  `attachment.type`が`skill_listing`の行が1つであること。
  順序の指定を外すかを決める時は、指定を外した案内でも同じ試行をして、一覧の回数を比べる。
