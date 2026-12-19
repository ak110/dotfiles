# hookの実装とホスト調査の基準

Claude Code・Codex・Antigravityなどのhookを実装・変更・レビューし、ホスト別の仕様と入出力契約に沿わせて誤動作・未発火・セッション停止を防ぐ。
遮断と警告の設計判断は`agent-basics:agent-hook-design/SKILL.md`、エージェント向け文書の全体基準は`agent-basics:agent-document-standards`を参照する。

## hookの実装とホストの調査

ホストやバージョンの差による誤動作を防ぐため、先に対象ホスト・バージョン・イベント・受信者を確定し、公式資料と対象バージョンの観測で入出力・登録・上限を確かめてホスト名を添える。
モデル更新時の指示点検でも対象モデル・ホスト・バージョンの公式ガイドを使い、他モデルの推奨と対象環境の観測効果を区別する。
一次資料と入出力一覧は `agent-basics:agent-hook-design/references/claude-hooks.md` にある。

### hookスクリプトの基本プロトコル

ツール実行の異常停止や通知欠落を防ぐため、ホストの入出力と発火仕様に合わせて実装する。

- 標準入力からJSONを受け取り、標準出力へ仕様どおりの応答JSONを出して正常終了は終了コード0とする。
- 失敗時の挙動（Claude Codeのcommand・HTTP hookは2.1.295以降、`mcp_tool` hookは2.1.328以降）は`onFailure`（既定`"continue"`、障害中も止めるべき保護だけ`"block"`）で制御する。
  スクリプト内で例外を無視して終了コード0を返すとホストが障害を検知できず`onFailure: "block"`も無効になるため、異常時は非0終了か未捕捉とする。
  `Stop`・`SubagentStop`・`TaskCompleted`・`TeammateIdle`と背景command hookでは`onFailure`は無効である（[公式説明](https://code.claude.com/docs/en/hooks#block-the-action-when-a-hook-fails)）。
- `${CLAUDE_PLUGIN_ROOT}`はClaude Codeでは置換されるがCodexではプラグインhookの`command`内でしか置換されないため、スキル本文から呼ぶコマンドは読み込んだ`SKILL.md`の絶対パスからプラグインルートを特定する。
  Codexのプラグイン同梱hookは定義変更後に`/hooks`で信頼を設定するまで実行されない。
- サブエージェントとメインは`agent_id`で区別する。
  `transcript_path`はサブエージェント発火時もメインの記録を指すため、サブエージェント自身の記録は`SubagentStop`の`agent_transcript_path`を読む。
  `PreToolUse`発火時点では同一ターンのテキストが`transcript_path`に未記録のため、同一ターン本文の判定は他イベントに置き、直近本文を遡る処理は思考・ツール呼び出しのみのターンを除いて探す。
- `PostToolUse`は成功時のみ発火する（背景移行したBashは`backgroundTaskId`のみの未完了応答となるため、出力や終了コードを扱う処理は完了通知と対応付けるか対象外とする）。
  `PostToolUseFailure`は実行開始後の失敗で発火し、`PermissionDenied`はauto mode拒否時のみ発火して`hookSpecificOutput.retry`だけを受け付ける（Claude Code 2.1.331以降の`retry: true`はユーザー要求のある呼び出しの再試行を促す値であり、新たな認可ではない）。
- Codexの`PostToolUse`応答には終了コードがないため、`pytest`や`pyfltr`単独実行の終了コードは`transcript_path`の同一ターン・実行IDから取得し、複合コマンドでは誤通知を防ぐため通知しない。
- hook定義の`command`スクリプトを改名・移動・削除する時は、再読込前の旧パス呼び出しによるツール拒否を防ぐため、全セッションの新定義読込まで旧パスに互換スクリプトを残す（共通起動スクリプトのサブコマンド削除では不要）。
- 同じイベントの判定はプロセス起動数とログ行を抑えるため既存の単一エントリーポイントへ集約し、各判定の例外を隔離して1つのJSONへまとめる（努力目標）。

### matcher設定

意図しないツールでの起動を防ぐため、全ツール対象は`"*"`を明記してスクリプト先頭で`tool_name`を判定し、ツール名を持たないイベントでは`matcher`を省く。
Codexでは未確認ツールでのハンドラー起動を防ぐため対象ツール名を明示した`matcher`を渡す（シェル実行と`exec_command`は公式仕様どおり`Bash`に一致させる）。

### Codexの編集ツール入力

ホスト差を判定本体へ持ち込まないよう、入力から取り出す操作記録と変更前後像の2層に正規化し、相対パスは`cwd`起点で解決する。
パッチ構文を解釈できない入力をhookで遮断すると正規のエラー診断を奪うため`apply_patch`本体の検証に任せ、複数警告は標準出力を単一JSONに保つため1つの`additionalContext`へまとめる。
ホスト判別はツール名からの推測を避け、Codex固有の`turn_id`や`UserPromptSubmit`の`prompt`・`model`で行う。

### 出力フィールドの使い分け

登録したhookの出力は公式スキーマで検証し、変更時はスキーマ検証も同時に更新する。

- エージェントへの案内は`hookSpecificOutput.additionalContext`を主に使い、標準エラー出力は終了コード2の遮断と組にする場面だけで使う。
- `systemMessage`はユーザーの判断や是正確認に要る通知のコピーに使う。
  定常の自動補正や規範配送までコピーすると画面を埋めて重要通知を見逃させるため対象外とし、コピーにはエージェント宛てと同じ標識を付ける。
- `Stop`・`SubagentStop`での`decision: "block"`＋`reason`による継続強制は、終了前に必須の是正がある場面に限定する（助言レベルで強制するとターンを終えられなくなるため`additionalContext`や関連操作の通知にとどめる）。
- `PreToolUse`の警告は`permissionDecision`を省いて`additionalContext`だけを返す。
  その呼び出し自体を止めたい場面では`permissionDecision: "deny"`を使い、理由は`permissionDecisionReason`か`additionalContext`の片方へまとめる（努力目標）。

#### 出力上限

上限超過による切り詰めで後半の指示が読まれなくなる害を防ぐため、必須情報はホストの出力上限（Claude Codeでは10,000文字）内に収め、切り詰め時の一時ファイルが自動で読まれる前提を置かない。

### PermissionRequest

確認ダイアログ表示時に許可・拒否を返すイベントであり、`hookSpecificOutput`直下に`decision`を置き`hookEventName: "PermissionRequest"`とする。
組み込みのdenyルールは`allow`でも上書きできず、`updatedInput`だけではダイアログが残るため拒否したい入力は遮断する。
`Read`のdenyにディレクトリなしのglobを書くと任意の深さに一致して走査コマンド全体にダイアログが出る（`PermissionRequest`でも抑止不能）ため、保護対象は具体的なパスで指定する。

### UserPromptSubmit

発話前のコンテキスト注入には`hookSpecificOutput.additionalContext`を使い、Codexでは`hookEventName: "UserPromptSubmit"`も添える。

### 組織向け設定

Claude Code 2.1.304以降の`cc-plugin-sec-default`有効環境では、未登録プラグインの一部Function hooksが省略される。
そのため全配布先で必須の処理は、`hooks.json`のコマンドhookか省略対象外のイベントへ置く。
省略対象外は`classic.*`・`prompt.*`・`skill.prompt`・`attribution.text`・`session.compact`・`settings.read`・指定doorの`session.append`である。
任意の最適化だけで省略対象イベントを登録すると組織環境で毎セッション省略通知が出るため控え、残す要件がある時は理由と代替保証を記録する（[公式の組織向け設定](https://code.claude.com/docs/en/plugins/mods/admin#install-your-organizations-mods-and-set-the-order)）。

### Stop/SubagentStopフック

#### 遮断の条件と再帰呼び出し対策

`agent-basics:agent-hook-design/SKILL.md`「遮断と警告の選択」に従い、報告体裁や未回収診断は通常の終了を妨げないよう警告で返し、委譲先の空返却は委譲元へ通知する。

#### 入力

`background_tasks`で全体完了と背景処理待ちの一時停止を区別し、Desktop以外では最終応答の記録済みを前提にしない。
可視テキスト判定は`last_assistant_message`や送信ツール本文を含むアシスタントの可視テキストから取り出し、記録の読取失敗で誤遮断しないよう判定不能時はログに残して通過させる。
工程の完了はテキストからの推測ではなく実行結果の証拠で判定する。

#### Codexの差分

Codexの`Stop`は`hookSpecificOutput`を受理しないため、継続強制は`decision: "block"`＋`reason`、許可は空JSON`{}`を返す。
遮断なしの通知を送れないからといって支援案内を遮断へ変えると正常終了を妨げるため関連操作の通知や文書へ置き、不安定なrollout記録は完了判定に直接使わず状態欠落時の識別子確認だけにランタイム別変換で使う。

#### 委譲先での発火

委譲先が実行できない処置を求められて進行不能になる害を防ぐため、`Stop`（セッション識別情報で判別）と`SubagentStop`（`agent_id`で判別）の各判定は委譲先で対処可能かを確かめ、対処不能な判定は委譲先を発火対象から外してテストで検証する。

### 子Claudeへ環境値を渡す

通常のClaude Codeではsettingsの`env`（優先順はmanaged、CLI、local、project、userの順）がシェル環境やSDKの`options.env`を上書きする。
そのため子へ確実に渡す値はCLIの`--settings`かSDKの`settings`引数で指定する（DesktopとSelf-hosted runnerでは起動環境が優先。[公式の環境変数](https://code.claude.com/docs/en/env-vars)、[settings](https://code.claude.com/docs/en/settings)）。
秘匿値はログと画面から除き、`NO_PROXY`などのリスト変数は丸ごと置換されるため既存値と結合して渡す。
settingsの空文字`""`はBash・MCP・hookの子プロセスには空文字のまま渡るため、子プロセスへ渡したくない変数は起動元環境でunsetする。

### auto modeのカスタムルール

`~/.claude/settings.json`の`autoMode`配下に公式スキーマで実在を確認したキーで書き、既定一覧を消さないよう各配列には`"$defaults"`を含める。

#### カスタムルール記述の注意点

正規の作業停止と安全境界の毀損の双方を防ぐため、次の基準で書く。

- 許可する操作の種別・対象パス・代表例だけを簡潔に書き、変わりやすいサブコマンドや個別パスの網羅列挙は保守抜けと誤拒否を招くため避ける。
- ホスト・由来・意図の過度な限定は正規手順まで拒否させるため控え、意図判定は既定のUser Intent Ruleに任せる。
- 上書きは`soft_deny`までにとどめて安全境界である`hard_deny`を保ち、`allow`の信頼対象は`autoMode.environment`の宣言とそろえる。
