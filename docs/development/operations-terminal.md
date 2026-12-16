# 運用機能: tmuxと通知ベル

## プロンプトに戻ったときのマウス報告の解除

対話用の端末でプロンプトに戻るたびに、マウス追跡と報告形式だけを解除する。
WindowsではWindows Terminalで起動したPowerShell（`WT_SESSION`がある`ConsoleHost`）が対象である。
ConPTYが解除列を内部で消費しないように、仮想端末入力が無効な場合だけ出力中に有効にする。
有効化を試みた場合は、失敗が返ったときも元の入力モードを設定し直す。
SSHや対話ツールが異常終了しても、画面やスクロール履歴を消さずに入力を続けられる。
フォーカス通知や代替画面は変更しない。
端末を閉じた場合や、ツールが実行中でシェルに制御が戻らない場合は対象外である。

Windowsでは、更新時にWindows PowerShellとPowerShell 7のユーザー別コンソールプロファイルへ補助設定の読み込みを追記する。
補助設定は既存のプロンプトをそのまま呼び出す。
追記の前に各エディションへ実行ポリシーを照会し、スクリプトを許さない（`Restricted`・`AllSigned`）エディションでは、起動のたびにプロファイルの読み込みエラーが出るため追記しない。
そのエディションに以前追記していれば、追記したバイト列だけを外し、残りが空になったプロファイル（追記で作ったもの）は削除する。
ただし署名付きかNUL文字を含むプロファイルは変更せず、追記する側では読み込み行を手で加えるよう、外す側では手で消すよう警告して後続の処理を続ける。
照会できなかったエディションは、警告してプロファイルを変更しない。
導入されていないエディションは照会せず、従来どおり追記する。
プロファイルを読み込まない場合や、補助設定の`Add-Type`、入力モードの取得、必要な有効化に失敗した場合は自動解除しない。

## SSH対話ログイン時のtmux自動アタッチ

ホスト単位でSSH対話ログイン時の`tmux`自動アタッチを有効化できる。
`~/.config/dotfiles/tmux-auto-attach`が存在するホストだけで有効になり、存在しないホストでは無効となる。
IDE Remote統合ターミナルでは実行しない。
tmuxセッション名は`main`に固定し、デタッチ時にSSH接続も終了する。
フラグファイルはchezmoi管理対象外でホスト固有運用とする。

## Claude Code入力待ちの通知ベル

Claude Codeの入力待ちでは端末ベルを鳴らす。
応答の終了はagent-toolkitの`Stop`フックがすべてのOSで鳴らす。
質問と許可待ちは`Notification`のhookが鳴らす。
このhookは`share/claude_settings_json_managed.posix.json`がLinuxとmacOSへ、`share/claude_settings_json_managed.win32.json`がWindowsへ同じ内容で配布する。
tmux内では`monitor-bell`（tmuxの初期値は有効）がwindowへベルフラグを設定し、catppuccinの`@catppuccin_window_flags "icon"`設定によりwindow名へベルアイコンが表示される。
catppuccinが提供する`icon`の書式はcurrent・lastなど全フラグをアイコン化するため、`@catppuccin_window_flags_icon_format`をベル分岐だけへ上書きし、表示対象をベルアイコンに限定する。

- フックは制御端末のない独立セッションで実行され`/dev/tty`を開けないため、JSON出力の`terminalSequence`フィールドでBELを返し、Claude Code自身の端末への書き込みで送出させる（公式仕様でtmux内動作が明記されている。対話セッションで画面表示中のみ送出される）
- 質問（`AskUserQuestion`）とツールの許可待ちは、実際に入力を待つと`Notification`の`permission_prompt`で鳴る。
  質問の表示から約6秒より早く答えた場合や、質問が遮断されて表示されなかった場合は鳴らない。
  ほかの入力待ち通知（`elicitation_dialog`、`elicitation_url_dialog`、`agent_needs_input`）もベルを鳴らす
- アイドル（`idle_prompt`）はベルの対象に含めない。
  応答終了の約60秒後に発火するため、背景のサブエージェント・コマンドの完了を待ってターンを終えた場合も入力待ちと同じ扱いで発火し、ユーザーの入力を要さない待機でベルが鳴るためである
- 応答が終わって入力待ちに戻ったときは、agent-toolkitの`Stop`フックが最終判定と同じ応答でベルを返す。
  すべてのOSで鳴らし、鳴らすかどうかの設定を設けない（2026年12月1日のユーザーの要望）。
  常駐ループから起動した自律セッションと、背景のサブエージェント・コマンドが未完了の場合は鳴らさない。
  会話にcron（`CronCreate`・`/loop`）が登録されている間と、この会話が現在の所有者として待つagents_serverの委譲先が実行中の間も、続きが自動で届くため鳴らさない。
  委譲先は起動元の対応から移管済みのものを除き、引き取ったものを加えて数える。
  ユーザーが独自に追加したStopフックによる継続は、agent-toolkitの判定対象外とする
- ベルを鳴らすかどうかは、遮断・継続の判定と並行して決めない。
  判定後の通知か、判定する主体の出力で鳴らす
- Windowsでも`Notification`のベルを、POSIXと同じコマンドとmatcherで配布する。
  Claude Codeはhookの`shell`の指定がなければコマンドをbash（WindowsではGit Bash）で実行するため、`printf`の同じコマンドが動く。
  出所はClaude Code公式のhooks仕様（<https://code.claude.com/docs/en/hooks>）の「Command hook fields」の`shell`と「Exec form and shell form」で、2026年12月6日にClaude Code 2.1.337の時点で確かめた。
  同じ仕様では、Git BashがないWindowsは`shell`の既定がPowerShellになり、このコマンドは失敗してベルが鳴らない（`Notification`のhookの失敗は操作を止めない）。
  対処は同じ仕様の「Failed hooks on Windows without Git Bash」の節にあり、Git for Windowsを導入するか、非標準の場所にあれば`CLAUDE_CODE_GIT_BASH_PATH`で指定し、新しいセッションを始める。
  `update-dotfiles`の設定更新は、配布したベルをこのコマンドとmatcherの組で判別して重複を除くため、両OSの値をそろえる
- tmux本体はアタッチ済みセッションの現在のwindowへベルフラグを設定しないため、アクティブなwindow自身ではベルアイコンが増えない（仕様どおりの挙動であり是正対象ではない）

## tmuxウィンドウのコマンド実行中表示

tmux内の対話シェルでコマンドを実行している間は、ステータスライン上のウィンドウ名を`@thm_peach`の前景色と太字で表示する。
ウィンドウ名自体は`automatic-rename`に任せる。
`.tmux.conf`のcatppuccinウィンドウ書式が`#{P:}`で同じウィンドウ内の全ペインを集約し、いずれかのペインが実行中の場合にウィンドウ名を強調する。
実行状態はペイン単位で保持する。
ウィンドウ単位で保持すると、先に終了したペインの解除が実行を続けている別のペインの表示まで削除するためである。
`mise activate bash`は`PROMPT_COMMAND`の先頭へ自身のフックを挿入するため、解除要素は末尾に置く。
末尾以外へ置くと、待機中も実行中として表示され続ける。
Windowsはtmux運用外のため対象外とする。
