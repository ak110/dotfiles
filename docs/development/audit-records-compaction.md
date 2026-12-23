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
- 2.1.318の非対話の会話では、直接の`session.compact`がHooksErrorになり、`command.run({command:"compact"})`は圧縮と背景タスクの結果の回収に成功した（2026年11月4日）。
- 予約の実行方法: 同じpluginからの`$.session.compact()`は、対話会話の2回と、置き換えだけを返す検証用pluginのどちらでも同じ結果になった。
  結果は`session.compact skipped: re-entry (the plugin's own code raised it; origin …)`と`source=compact`の要約要求である。
  同じpluginの`command.run({command:"compact"})`は、そのpluginのhookへ`trigger=manual`で届き、`core never ran`で終わった。
  実会話には`$.session.compact()`の直後の圧縮が原本参照になった例もあるが、再入除外を免れた条件は特定していない。
- 再検証: 使い捨てのディレクトリに大きな文書を置き、上の起動方法で順に読ませて文脈を窓まで増やす。
  デバッグログを`core never ran`、`source=compact`、`precompute`で検索し、メインの置き換えと子の要約要求を数える。
  対話会話はtmuxなどの擬似端末で起動する。
  予約経路は、同じ対話会話で`compact_conversation`を引数なしで1回呼ばせてターンを終える。
  ログに`session.compact (manual)`と`core never ran`の行が出て、`source=compact`と`skipped: re-entry`の行が出ないことを確かめる。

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

## agent-toolkit/hooks/compact_conversation.ts：未応答の入力を残す圧縮：2026年12月24日

- 確認した環境: Claude Code 2.1.357、`claude -p`の`stream-json`入力、`--autocompact 100000`。
  応答は手元に立てた代役のMessages APIが返し、使用量を99,000トークンと答えて自動圧縮を起こした。
- `session.compact`が受け取る`messages`の行を`handle`の付いたまま返すと、次の要求にその行が原文で入った。
  最後の応答の後に届いた入力と、バックグラウンドの処理の完了通知は、行としてそのまま残った。
- ツールの実行中に届いた入力とPostToolUseの`additionalContext`は、`messages`の行に現れない。
  直前のツール呼び出しと結果の行を`handle`の付いたまま返すと、この2つも次の要求に残った。
  結果の行を組み直して返すと、2つとも消えた。
- 圧縮の後のSessionStartのhookが動く時点で、会話の記録には、ツールの実行中に届いた入力の`queued_command`の行がまだなかった。
  このため、記録から未応答の入力を拾う方式は採らない。
- 残した行は、会話の記録の`compact_boundary`の後にも、種類・時刻・本文を保って書かれた。
  書き直した行は`uuid`が新しくなり、元の行の`uuid`を示す`copyOf`が加わる。
  応答の行では、`message.id`が元の行と同じまま、使用量が0になる。
  同じIDの最後の行を採る費用の集計では、元の使用量が消えるため、書き直した行を使用量に数えない。
  `copyOf`は、2.1.355と2.1.357の記録で、書き直した行の全部に付き、ほかの行には付かなかった。
- 圧縮した会話を`--resume <ID> --fork-session`で分岐すると、新しい記録は`compact_boundary`から始まった。
  書き直した行は`copyOf`の付いたまま入り、元の行は入らなかった（2.1.357）。
- 公開文書の[sessions](https://code.claude.com/docs/en/sessions.md)は、記録の行の形式を内部のもので版によって変わるとしており、`copyOf`の記載はない。
- `/compact`（`manual`）では、`messages`の最後の行は応答で、コマンド自身の行は含まれなかった。
- 21日間のメインの自動圧縮168回で、最後の応答と、その後の入力・結果の本文の合計は、中央値が4,589文字、164回が10万文字以下、最大が332,048文字だった。
- 未確認: 対話画面、思考の予算を指定するモデル、実際のMessages APIでの受理。
- 再検証: 隔離したHOMEで、`ANTHROPIC_BASE_URL`を代役のAPIへ向け、作業ツリーの`agent-toolkit`と`agent-basics`を`--plugin-dir`で読み込む。
  1回目の応答の使用量を圧縮の上限の近くにし、応答の後とツールの実行中のそれぞれで次の入力を送る。
  代役が受けた次の要求の`messages`に、その入力があることを確かめる。
  会話の記録の`compact_boundary`より後で、書き直した行に`copyOf`があり、その値の`uuid`を持つ行が境界の前にあることも確かめる。
