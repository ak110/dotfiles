# 運用機能: Claude Codeの質問と出力設定

## 質問・ダイアログのタイムアウトの配布

Claude Codeの`askUserQuestionTimeout`と`dialogExpiry`は`share/claude_settings_json_managed.json`でいずれも`never`を配布する。
`askUserQuestionTimeout`の対象は`AskUserQuestion`の選択質問だけである。
権限確認や計画承認は自動継続しない。
`askUserQuestionTimeout`による自動継続は、Remote Controlのbridgeが接続したセッションではarmedされない。
bridgeが接続すると、ダイアログの内部表現が持つ`hasExternalRacer`は真になる。
自動継続のarmed条件には、この値が偽であることが含まれるためである。
`~/.claude/settings.json`は`remoteControlAtStartup`が真であり、対話TUIのセッションはこの条件へ該当する。
armedされた場合も、端末フォーカスが`focused`の間は自動継続しない（2.1.319の待機処理は毎秒フォーカスを調べ、`focused`なら待機の起点を現在時刻へ更新する）。
フォーカスは端末のfocus-in報告か、`blurred`でない間のキー入力・マウス押下で`focused`になり、focus-out報告まで続く。
タイマー発火後のユーザー操作も自動継続を取り消す。
このため、端末多重化ツールがペインのfocus-inを報告する環境では、常駐実行のペインをアクティブにしているだけで、設定した期限は満了しない。
2026年11月7日、herdrのペインで実行したprocess-loopのオーケストレーターの質問が5分で自動継続せず、ユーザーの回答まで約3時間52分待った。
この事象はこの条件によると推定している（herdrがfocus-inを報告することは観測していない）。
2026年11月10日のユーザー回答に従い、process-loopのClaudeのオーケストレーターも`AskUserQuestion`を使える。
フォーカスによる待機延長はユーザーが離席時のペイン状態に気を付けて対処し、質問を拒否してUWIへ固定するhookは撤去した。
Claude Code 2.1.331で`askUserQuestionTimeout`を`never`にしても、REPL経由の質問は2時間後に`REPL execution exceeded its wall-clock limit`で中断した。
`dialogExpiry`は対話TUIが描画する`AskUserQuestion`を対象にしない。
`dialogExpiry`が未設定の場合の値を解決する関数の呼び出し元は、bridgeへ転送したダイアログの駐留、制御プロトコルのユーザーダイアログ要求、cross-sessionのHELDメッセージの失効の3箇所だけであり、`AskUserQuestion`の転送はいずれにも該当しない。
このため`atk wi process-loop`のClaude起動は`--settings`へ`remoteControlAtStartup`の偽を渡し、常駐実行のセッションでbridgeを接続しない。
常駐実行のセッションでは別端末からの回答ができなくなるが、質問待ちに上限を与える利益を優先する。
本節の記述は2026年9月7日にClaude Code 2.1.263のバイナリを実読して確定し、フォーカスの判定は2026年11月7日に2.1.319のバイナリで再確認した。
再検証ではバイナリから`hasExternalRacer`を設定する箇所と自動継続のarmed条件を読む。
`CLAUDE_AFK_TIMEOUT_MS`を参照する待機関数と`terminalFocus`を更新する入力処理も読む。
`dialogExpiry`が未設定の場合の値を解決する関数の呼び出し元を読み、`AskUserQuestion`の転送が含まれないことを確かめる。

本節が記録する配布の事実が規範の判断へ及ぼす影響は、[concepts.md](concepts.md)の「確認・合意の運用」が保持する。

`dialogExpiry`の対象はリモートクライアントへ転送された権限ダイアログとユーザーダイアログが回答を待って駐留できる上限、およびHELD状態のcross-sessionメッセージが承認を待つ時間である。
上限を超えるとキャンセルまたは拒否付きのdropへ解決するため、エージェントは期限切れとユーザーの拒否を区別できない。
リモートクライアントが接続していないローカル専用の権限プロンプトは影響を受けない。
`~/.claude/settings.json`は`remoteControlAtStartup`が真であり、権限ダイアログが転送されるため、
`dialogExpiry`を設定せず`5m`のままでは離席が5分を超えた時点で自動キャンセルされる。
環境変数`CLAUDE_CODE_USER_DIALOG_TIMEOUT_MS`を設定した環境では、設定ファイルよりも環境変数の値を優先する。

`atk wi process-loop`のClaude起動だけが`--settings`で両設定の値と`remoteControlAtStartup`を明示する。
自律モードでは無期限の駐留が工程の停止を招くため、配布値の`never`を常駐実行だけ有限値へ上書きする。
値は実行環境のプロンプトキャッシュTTLに合わせ、TTLが5分の環境（Amazon Bedrock、Claude Platform on AWSなど）では`60s`、
TTLが1時間の環境では`5m`とする。
CLI設定はユーザー設定より優先されるため、ユーザーが`~/.claude/settings.json`の`promptCacheTtl`でTTLを明示した環境でも、常駐実行ではこの値が適用される。
Claude起動分岐では`CLAUDE_CODE_RETRY_WATCHDOG=1`だけを子プロセス環境へ設定する。
`API_TIMEOUT_MS`、
`CLAUDE_STREAM_IDLE_TIMEOUT_MS`および`CLAUDE_CODE_MAX_RETRIES`はprocess-loopが子プロセス環境へ常に設定する値に含めず、該当する障害を確認した環境でだけ原因に対応する変数を個別に設定する。
Codex起動と`update-dotfiles`実行の環境へはClaude専用の値を渡さない。

## Claude CodeのBash出力の上限

`share/claude_settings_json_managed.json`はClaude Codeの`bashOutputMaxChars`へ62,000を配布する。
`pytools/_internal/update_claude_settings.py`がこの値を`~/.claude/settings.json`へ反映し、Claude CodeのBashとPowerShellは62,000バイト以下の出力を退避せずに全文で返す。
値はCodexへ配布する`tool_output_token_limit = 20000`（`share/codex_config.toml`）をバイトへ換算したもので、1回のツール出力で受け取る量を両ホストでそろえる。
換算には1トークンあたり3.10バイトを用いる。
これは2026年9月29日にtiktoken 0.14.0のo200k_baseで`agent-toolkit/skills/`・`share/`・`rules/`配下のMarkdownを数えた最小値である。
20000トークンとの積は約62000バイトになる。
実行環境が付け加える分の余裕を引いた48KiB（49152バイト）は、最悪の比率でも約15900トークンに収まる。
再検証は同じ集合をo200k_baseで数え直し、1トークンあたりバイト数の最小値と`tool_output_token_limit`の積が62,000バイトと48KiBを上回るか確かめる。
62,000バイトを超える出力は退避され、agent-toolkitのPostToolUseが抜粋を保存先と次の操作を示す本文へ置き換える。
置き換えの設計は`design-hooks-posttooluse.md`「退避したシェル出力の抜粋の置き換え」にある。
`share/claude_settings_json_managed.json`はコメントを持てないため、値の理由は本節だけが保持する。

本体の設定スキーマにある`bashOutputMaxChars`の説明は次のとおりである。

```text
How many characters of a successful Bash or PowerShell command's output Claude receives inline (default 30000; values clamp to 4000-128000)
```

指定しない場合は50,000バイト（19,774文字）のファイルも退避されるため、比較はバイト数で行われる。
観測は2026年10月7日にClaude Code 2.1.291で、`claude -p --settings share/claude_settings_json_managed.json`へファイルを`cat`させて行った。
61,500バイトのファイルは全文で返り、63,000バイトのファイルは`<persisted-output>`で返った。
同じ形で上限の前後の大きさのファイルを`cat`させ、ストリームの`tool_use_result`の`persistedOutputPath`の有無で再検証する。
上限値の解釈が変わった疑いがある場合は、本体のバイナリから`bashOutputMaxChars`の説明と、BashツールとPowerShellツールの`maxResultSizeChars`が指定値を4,000から128,000へ収める関数を確かめる。
検索の手順は`.claude/skills/develop-dotfiles/SKILL.md`「ホスト本体のバイナリの検索」に従う。

## 配布する設定と除去する旧設定

ユーザー向けの推奨設定は[Claude Codeの推奨設定](../guide/claude-code-settings.md)にある。

- 以前に配布していた`env.CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`と`env.CLAUDE_CODE_AUTO_COMPACT_WINDOW`は、`/autocompact`より優先されて会話の途中で変えられないため、設定更新時に除去する。
- `/autocompact`が保存するモデルごとの`modelSettings.<モデル>.autoCompactWindow`は、`full`モードの設定更新（`update_claude_settings.py`）で、値を問わず全モデルから一律に除去する。
  空になったモデルの項目も除去する。
  `minimal`モードはClaude設定の更新を実行しないため、上書きを除去しない。
  除去する理由: agent-toolkitの会話の容量の区切り（`context_policy.py`の`BOUNDARY_TOKENS`、385,000）は、配布値500,000での実際の自動圧縮より前に置かれている。
  Claude Codeの自動圧縮は設定値（名目）より手前で始まる（配布値500,000では約467,000で圧縮した記録がある。[設計記録](design-hooks-compaction-resume.md)）。
  このため名目が区切りより大きい上書きでも、実際の圧縮開始が区切りより手前になれば、区切りの判定より先に自動圧縮が起きて作業の途中で文脈を失う。
  2026年12月10日には、名目400,000の上書きが残ったホストで、約378,773トークン（区切りの手前）で自動圧縮が起きた。
  一律に除去する理由: 実際の圧縮開始は名目の値から正確には決まらないため、害の有無を値ごとに判定せず、配布値と同じ値も含めてすべての上書きを除去する。
  `"auto"`はモデル標準の値へ戻す指定で配布値へは戻らないため、同じく除去する。
  `/autocompact`による変更は次の設定更新まで有効なため、会話の途中で境界を変える使い方は保たれる。
- 旧`CLAUDE_CODE_ENABLE_FUNCTION_HOOKS`はFunction hooksに不要になったため、設定更新時に除去する。
- `context7`は認証が必要なため推奨を廃止し、インストール済みなら自動で無効化する。
- `pyright-lsp`はClaude Codeがインストールを推奨するが、誤動作が発生するため無効にする。
- `claude-md-management`は`CLAUDE.local.md`を`.claude.local.md`と誤認し、`AGENTS.md`を走査しないため、インストール済みなら自動で無効化する。
- TypeScriptのコンパイラーは最新のリリースを使い、`typescript-lsp`には言語サーバーが必要とする6系列を自動で併設・接続する。

## 完了報告の後の自動終了の対象

ユーザー向けの説明は[導入ガイド](../guide/claude-code-guide.md#claude-codeのモデル別ランチャー)にある。
判定の実装は[完了報告の後の自動終了の要求](design-hooks-stop-handler.md#完了報告の後の自動終了の要求)にある。

- モデルを明示した場合や会話を再開した場合も、端末だけに対話画面がある明示起動の作業を対象にする。
  同じターンの完了報告が送達され、未回答の質問や保留条件がないときに自動終了する。
- 管理コマンド、Claude Desktopへ開く起動、背景起動では自動終了せず、報告も追記しない。
- 公式の`claude`を直接起動したとき、`poteto-mode`や非対話起動、Function hooksを読み込めない場合は対象外とする。
- 自動終了の確認でセッションに残り、その後に手動で終了した場合も完了報告が表示されることがあるため、報告の表示だけでは自動終了したかどうかは分からない。
