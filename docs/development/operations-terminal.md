# 運用機能: tmuxと通知ベル

## Claude Code入力待ちの通知ベル

Claude Codeの入力待ちでは端末ベルを鳴らす。
応答の終了はagent-toolkitの`Stop`フックが、質問、許可待ち、MCPの入力の要求、エージェントの入力待ちは`Notification`のhookが鳴らす。

- フックは制御端末のない独立セッションで実行され`/dev/tty`を開けないため、JSON出力の`terminalSequence`フィールドでBELを返し、Claude Code自身の端末への書き込みで送出させる（公式仕様でtmux内動作が明記されている。対話セッションで画面表示中のみ送出される）
- 質問（`AskUserQuestion`）とツールの許可待ちは、実際に入力を待つと`Notification`の`permission_prompt`で鳴る。
  質問の表示から約6秒より早く答えた場合や、質問が遮断されて表示されなかった場合は鳴らない
- アイドル（`idle_prompt`）はベルの対象に含めない。
  応答終了の約60秒後に発火するため、背景のサブエージェント・コマンドの完了を待ってターンを終えた場合も入力待ちと同じ扱いで発火し、ユーザーの入力を要さない待機でベルが鳴るためである
- 応答の終了のベルはすべてのOSで鳴らし、鳴らすかどうかの設定を設けない（2026年12月1日のユーザーの要望）。
  続きが自動で届く待機（process-loopから起動した自律セッション、未完了の背景のサブエージェント・コマンド、登録中のcron、この会話が所有者として待つagents_serverの委譲先）では鳴らさない
- ベルを鳴らすかどうかは、遮断・継続の判定と並行して決めない。
  判定後の通知か、判定する主体の出力で鳴らす
- Windowsでも`Notification`のベルを、POSIXと同じコマンドとmatcherで配布する。
  Claude Codeはhookの`shell`の指定がなければコマンドをbash（WindowsではGit Bash）で実行するため、`printf`の同じコマンドが動く。
  出所はClaude Code公式のhooks仕様（<https://code.claude.com/docs/en/hooks>）の「Command hook fields」の`shell`と「Exec form and shell form」で、2026年12月6日にClaude Code 2.1.337の時点で確かめた。
  同じ仕様では、Git BashがないWindowsは`shell`の既定がPowerShellになり、このコマンドは失敗してベルが鳴らない（`Notification`のhookの失敗は操作を止めない）。
  対処は同じ仕様の「Failed hooks on Windows without Git Bash」の節にあり、Git for Windowsを導入するか、非標準の場所にあれば`CLAUDE_CODE_GIT_BASH_PATH`で指定し、新しいセッションを始める。
  `update-dotfiles`の設定更新は、配布したベルをこのコマンドとmatcherの組で判別して重複を除くため、両OSの値をそろえる
- tmux本体はアタッチ済みセッションの現在のwindowへベルフラグを設定しないため、アクティブなwindow自身ではベルアイコンが増えない（仕様どおりの挙動であり是正対象ではない）
