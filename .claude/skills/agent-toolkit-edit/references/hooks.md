# hookの実装の規約

agent-toolkitの配布物と個人用のhook、`atk`の出力を新設・変更する時の、このリポジトリでの差分の規約である。
hookと`atk`の出力が、受け取るエージェントの作業を止めずに必要な判断材料だけを届けるようにする。
一般の基準は`agent-basics:agent-document-standards/references/claude-hooks.md`と`agent-basics:agent-document-standards/references/claude-hooks-block-warn.md`にある。
配置と起動を変える時は最初の3節、遮断・警告と配送を変える時は「agents_serverのツール呼び出しを判定するhook」から「出力フィールドの使い分け」、CLIの出力を変える時は最後の節を使う。

## hookスクリプトの基本プロトコル

- `SessionStart`は`agents_server`の委譲先でも発火し、`SubagentStart`は`Agent`ツールのサブエージェントの起動時だけ発火する。
- `agent-toolkit/agent_toolkit/_hooks/rules_context.py`は、`SessionStart`で委譲先を判別してメイン向けの案内を除く。
  `SubagentStart`では、委譲先の入口`agent-toolkit/skills/delegate/references/subagent.md`を読む指示と`atk`の所在を足す。
  両通知の内容は上記の案内と警告に限る。
  委譲先の判別には環境変数`AGENT_TOOLKIT_DELEGATED_SESSION`と`AGENT_TOOLKIT_OWNER_SESSION`を使う。
- `Stop`と`SubagentStop`の判別は`agent-toolkit:host-claude-code/SKILL.md`「委譲先での発火」に従う。

## 同期hookの所要

[Claude Code公式のhook仕様](https://code.claude.com/docs/en/hooks#run-hooks-in-the-background)では、既定の同期hookは完了まで実行を止める。
[タイムアウト](https://code.claude.com/docs/en/hooks#timeouts)はhookの種類・イベントで異なり、個々の処理に許容される所要時間の目安ではない。
入力の量で所要時間が大きく変わる処理は同期hookから外し、必要な結果を得る手動操作か、結果を回収する主体が明確なバックグラウンド処理へ移す。

## フック実装の配置先（個人フックと配布物）

dotfiles固有の運用（配布先の構成、個人の命名規則など）を前提にするhookは個人のhookへ、前提を持たない汎用の機能はプラグインへ置く。
似たチェックが既にある側へ統合する（努力目標。同じ判定を2か所で保守しないため）。

- `pytools/claude_hook/pretooluse.py`（個人のhook）は、chezmoiで自分のアカウントの`~/.claude/settings.json`にだけマージされる。
  新しいツール名を対象にする時は、`share/claude_settings_json_managed.posix.json`と`share/claude_settings_json_managed.win32.json`の`matcher`を確かめる。
- `hooks.json`と`share/claude_settings_json_managed.*.json`が指すスクリプトの改名・移動・削除は、起動パスの互換性維持に従う。
  定義は`agent-basics:agent-document-standards/references/claude-hooks.md`「hookスクリプトの基本プロトコル」にある。
  配布先で導入エラーになる配置は新しい配布物に残さず、以前のバージョンの実体の保持か更新時の移行処理で、更新前の配置を参照する呼び出しを保つ。
- 同じイベントへhookを足す時のエントリーポイントの集約（同節）は、matcherの条件が互いに重ならない登録なら満たすものとして扱う。
  入力契約の違いなどで統合が難しい時は、理由を書いてエントリを分ける。

## agents_serverのツール呼び出しを判定するhook

`agents_server`はユーザーの承認、対話の入力、認証の更新、一覧の取得などの操作を公開せず、実行中のターンの中断だけをセッション単位の`kill`として公開する。
これを判定するhookは、次の範囲に限る。

- PreToolUseは、`send_message`と`kill`の保存済みのセッションの妥当性と、`<役割名>.subagent.md`で定義した実行命令を伴う起動かを確かめる。
- `start`の`delegate`、`explore`、`write`のmodeへ、引用枠の外で`<役割名>.subagent.md`の手順による実行命令を直接渡した場合は、タスクの起動形式へ直すよう警告で案内する。
  `Agent`と`Task`の実行命令では、1行目の正式な命令（`<.subagent.mdの絶対パス>の手順を実行せよ。`）と、役割文書が宣言した入力名の行のほかの行を含む場合と、宣言した必須入力が欠けた場合に警告する。
  判定は`agent-toolkit/agent_toolkit/_hooks/pretooluse/task_document_launch.py`にある。
  起動形式の違いだけでは実害が無いため遮断せず、入力・所有・認可の検査は実行基盤が持つ。
  遮断を足すのは、正規の役割初期化を欠くことで回復できない実害が生じる操作を特定できた時に限る。
- 文書の読解、引用、比較の対象としてのパスの参照、引用の中の実行命令の例、参照だけでは用途が決まらない場合は通し、会話の文脈を推測した遮断と警告をしない。
- `start`の入力の検証（modeごとの必須項目の不足や不正な混在）と、`send_message`・`kill`の入力形式の検証（`prompt`、`instruction`、`extra_params`、`session_id`の不備）は実行基盤に任せ、原因と次の操作はツールのエラー応答で伝える。
  hookにツールと同じ受理条件を持たせると、ツールの入力形式が広がった時に正当な入力を誤って警告するためである。
  実行権限の値はそのままツールへ渡し、新しいターンを始めない`wait`は判定しない。
- PostToolUseは、成功した`start`（旧名で記録した開始を含む全てのmode）のcwdと、`wait`、`send_message`、`kill`の後のセッション状態を記録する。

## 複数hook共存時の識別子

`atk-auto`のタグの`source`属性には、agent-toolkit由来のメッセージなら接頭辞を付けない生成元名を、それ以外の生成元なら`<所有者>/<生成元>`の形を書く。
XMLタグの境界と属性の書き方は`agent-basics:agent-document-standards/references/claude-hooks-block-warn.md`「エージェント宛てメッセージの標識」に従う。

## 遮断と警告の選択

遮断か警告か、反復の通知の抑え方は`agent-basics:agent-document-standards/references/claude-hooks-block-warn.md`「遮断と警告の選択」が定め、本リポジトリの実装は次のとおりである。

- 反復の抑止は`agent_toolkit._hooks.notice`の`formatter`と`warning_formatter`が行い、単位は同じ会話、呼び出し主体、操作範囲である。
- 既存の呼び出し元が渡す`removable_cause`、`escalate_on_repeat`、`summary`は、入力の受理形式を保つために受け付けるが、回数の通知と遮断への格上げの判定には使わない。
- 資料の取得・スキルの起動の案内は遮断しない（[操作スキルの取得](../../../../docs/development/internals-session-state-operation-skills.md)、[作業契約の取得](../../../../docs/development/internals-session-state-planning.md)）。
  読み取りの観測はホストごとにhook入力の形が違い、観測できないホストでは遮断から回復できなくなるためである。

## 通知本文の整形

hookの通知は共有のformatterで作る。

```python
from agent_toolkit._hooks.notice import formatter

_llm_notice = formatter("myplugin/myhook")
```

- Pythonでエージェントへ伝える定型の文言は`agent_toolkit._hooks.notice_text`の定義へ置き、呼び出し元から名前付きの値を渡す。
  値の並べ方と表示範囲は`notice_render`に置き、定型文を実行側へ書き戻さない。
- block通知は`block_formatter`、warn通知は`formatter`か`warning_formatter`で整形し、定義で解消手段の`fix`を本文と分ける。
  `fix`が空か空白だけなら`ValueError`を送出し、整形関数は本文の末尾へ`次の操作: <fix>`の行を足す。
- `agent-basics:agent-document-standards/references/claude-hooks-block-warn.md`「通知本文の整形」は、次の本文にも適用する。
  TypeScript製のhookの定型は`agent-toolkit/hooks/automated_message.ts`に置き、`automatedMessage`で包む。
  Pythonの`agent-toolkit/agent_toolkit/_common/next_action.py`が組み立てる次の操作にも同じ基準を使う。
- 通知の反復と配送の記録は`agent_toolkit._hooks.notice`で管理する。
- エージェント宛ての通知は本文3,000文字、1回のhook応答は合計6,000文字以内に収める。
  ホスト別の上限が厳しければそちらも守る。
  新しい通知は既存の通知と重複させず、同じ会話で同じ本文を毎回返さない。
  共通の配送枠に収まる代表例を出力契約のテストに含める。

## 出力フィールドの使い分け

- イベントごとの出力契約は、`agent-toolkit/agent_toolkit/_testing/hook_output_contract.py`が公式のHooksリファレンスからJSON Schemaで定義する。
  `agent-toolkit/agent_toolkit/_hooks/output_contract_test.py`が、登録済みの全てのhookの出力をその契約で検証する。
- 永続のログは`_hooks.stop_session.append_stop_log`などの専用のAPIで書く。

### UserPromptSubmit

- Claude Codeの`UserPromptSubmit`のpayloadは、セッションの現在の名前を`session_title`に持つ。
- Pythonのコマンドhookは`hookSpecificOutput.sessionTitle`でタイトルを設定し、注記は同じオブジェクトの`additionalContext`に入れて返す。
- 現在の名前が空か、前回自動で設定した名前と一致する時だけ更新し、ユーザーが手で設定したタイトルを保つ。
- 命名用の種別は`PostToolUse(Skill)`と手動の起動時の`UserPromptSubmit`が通常の状態に記録し、タイトルは`process-loop`の環境の印と計画名から決める。
- セッションタイトルの設定はClaude Codeに限る。

### 委譲先で配送本文を検証する

ホストを起動せず、`.claude/skills/develop-dotfiles/references/verification.md`「テスト配置」の `isolated_development_state(root)` 内で `user_prompt_submit` に合成JSONを渡す。
通常発話の対照は子から `AGENT_TOOLKIT_OWNER_SESSION` を除いて `AGENT_TOOLKIT_DELEGATED_SESSION=0`、委譲先の対照は別の隔離先で `AGENT_TOOLKIT_DELEGATED_SESSION=1` とする。
各回の標準出力・標準エラー・終了コードを分けて保存し、通常発話向けの注記が通常発話の対照だけに現れることを確かめる。

## atkの実行結果出力

- サブコマンドを新設・変更する前に、誰が何を確かめ、結果を受けて次に何をするかを決める。
  人が実行する入口では、結果・差・要判断の項目・選択の影響・次の操作を、内部キーやデータ形式の解読を求めずに伝える。
  適用前の比較と適用済みの結果を区別し、値の削除・上書き・他ホストへの同期などは実行を選ぶ前に示す。
- 同じ入口を機械も使う場合は、既存の機械出力と終了コードを保つ。
  人向けの表示は標準出力を指定して `is_human_terminal(sys.stdout)` で選ぶ。
  エージェント環境とパイプ・リダイレクトでは機械向けの既定を保ち、端末からも `--json` などの明示指定で取得できるようにする。
  一方で設定画面へのデータ供給など機械専用の入口は、人向けの入口を別に示し、出力を混ぜない。
  人の端末、エージェント、リダイレクト、明示指定のうち公開契約が区別する条件をテストする。

- `atk`のサブコマンドと出力の行を足す・変える時は、接頭辞の文字列を直接書かず、`agent-toolkit/agent_toolkit/_atk/outcome.py`の接頭辞と区分を使う（末端のサブコマンドの区分の登録の欠けは`atk_help_test.py`が検出する）。
- 出力する行は、実行の結果、失敗と警告の詳細、次に行う操作に限る。
- 末端のサブコマンドの登録か区分を変えた時は、子プロセスの標準出力が成功のメッセージより先に出る場合も含め、結果の行が区分に応じた出力先と順序に従うことをテストで確かめる。
- 設計の目的と見送った代替案は`docs/development/design-cli-output.md`「atkの結果行の接頭辞と出力先」にある。
