# hookの実装と通知

守る結果: 発火条件と通知の宛先・分量を適正に保ち、正当な操作の誤遮断や同期待機による作業停止を防ぐ。

## 同期hookの所要

誤った役割指示の注入を防ぐため、委譲判定と発火条件は本書「起動通知と発火の仕様」に合わせ、SessionStartとSubagentStartで委譲側・メイン側を混ぜない。

[Claude Code公式のhook仕様](https://code.claude.com/docs/en/hooks#run-hooks-in-the-background)では、既定の同期hookは完了まで実行を止める。
[タイムアウト](https://code.claude.com/docs/en/hooks#timeouts)はhookの種類・イベントで異なり、個々の処理に許容される所要時間の目安ではない。
入力の量で所要時間が大きく変わる処理は同期hookから外し、必要な結果を得る手動操作か、結果を回収する主体が明確なバックグラウンド処理へ移す。

## フック実装の配置先（個人フックと配布物）

dotfiles固有の運用（配布先の構成、個人の命名規則など）を前提にするhookは個人のhookへ、前提を持たない汎用の機能はプラグインへ置く。
似たチェックが既にある側へ統合する（努力目標。同じ判定を2か所で保守しないため）。

- `pytools/claude_hook/pretooluse.py`（個人のhook）は、chezmoiで自分のアカウントの`~/.claude/settings.json`にだけマージされる。
  新しいツール名を対象にするときは、`share/claude_settings_json_managed.posix.json`と`share/claude_settings_json_managed.win32.json`の`matcher`を確かめる。
- `hooks.json`と`share/claude_settings_json_managed.*.json`が指すスクリプトの改名・移動・削除は、起動パスの互換性維持に従う。
  定義は`agent-basics:agent-hook-design/references/hook-implementation.md`「hookスクリプトの基本プロトコル」にある。
  導入エラーを防ぐため無効な配置は新配布物に残さず、旧版実体の保持か更新時移行処理で更新前パスの呼び出しを保護する。
- 同じイベントへhookを足すときのエントリーポイントの集約（同節）は、matcherの条件が互いに重ならない登録なら満たすものとして扱う。
  入力契約の違いなどで統合が難しいときは、理由を書いてエントリを分ける。

## agents_serverのツール呼び出しを判定するhook

`agents_server`はユーザーの承認、対話の入力、認証の更新、一覧の取得などの操作を公開せず、実行中のターンの中断だけをセッション単位の`kill`として公開する。
過剰な事前検証で正当なツール入力を拒否する害を防ぐため、これを判定するhookは次の範囲に限定する。

- PreToolUseは、`send_message`と`kill`の保存済みのセッションの妥当性と、`<役割名>.subagent.md`で定義した実行命令を伴う起動かを確かめる。
- `start`の`delegate`、`explore`、`write`のmodeへ、引用枠の外で`<役割名>.subagent.md`の手順による実行命令を直接渡した場合は、タスクの起動形式へ直すよう警告で案内する。
  `Agent`と`Task`の実行命令では、1行目の正式な命令（`<.subagent.mdの絶対パス>の手順を実行せよ。`）と、役割文書が宣言した入力名の行のほかの行を含む場合と、宣言した必須入力が欠けた場合に警告する。
  判定は`agent-toolkit/agent_toolkit/_hooks/pretooluse/task_document_launch.py`にある。
  起動形式の違いだけでは実害がないため遮断せず、入力・所有・認可の検査は実行基盤が持つ。
  誤遮断を防ぐため、遮断を足すのは正規の役割初期化欠落で回復不能な実害が生じる操作を特定できた場面だけに限定し、それ以外は警告にとどめる。
- 誤検出を防ぐため、文書読解・引用・比較でのパス参照や引用内の実行命令例など用途未確定の参照はそのまま通し、文脈推測による遮断・警告は行わない。
- 入力拡張時の誤警告を防ぐため、`start`・`send_message`・`kill`の入力形式検証は実行基盤のエラー応答に任せ、実行権限値はそのまま渡して新ターンを始めない`wait`は判定対象から外す。
- PostToolUseは、成功した`start`（旧名で記録した開始を含むすべてのmode）のcwdと、`wait`、`send_message`、`kill`の後のセッション状態を記録する。

## 複数hook共存時の識別子

`atk-auto`のタグの`source`属性には、agent-toolkit由来のメッセージなら接頭辞を付けない生成元名を、それ以外の生成元なら`<所有者>/<生成元>`の形を書く。
XMLタグの境界と属性の書き方は`agent-basics:agent-hook-design/SKILL.md`「エージェント宛てメッセージの標識」に従う。

## 遮断と警告の選択

遮断か警告か、反復の通知の抑え方は`agent-basics:agent-hook-design/SKILL.md`「遮断と警告の選択」が定め、本リポジトリの実装は次のとおりである。

- 反復の抑止は`agent_toolkit._hooks.notice`の`formatter`と`warning_formatter`が行い、単位は同じ会話、呼び出し主体、操作範囲である。
- 既存の呼び出し元が渡す`removable_cause`、`escalate_on_repeat`、`summary`は、入力の受理形式を保つために受け付けるが、回数の通知と遮断への格上げの判定には使わない。
- 読取観測不能なホストでの回復不能な停止を防ぐため、資料取得・スキル起動の案内は遮断せず、規範未読では書けない引数による拒否も置かない（[操作スキルの取得](../../../../docs/development/internals-session-state-operation-skills.md)、[作業契約の取得](../../../../docs/development/internals-session-state-planning.md)）。
  読み取りの観測はホストごとにhook入力の形が違い、観測できないホストでは遮断から回復できなくなるためである。

## 通知本文の整形

hookの通知は共有のformatterで作る。
二重読込と文脈圧迫を防ぐため、hookは規範・資料の本文を配送せず起動スキル名と資料の所在だけを示す（Codexの出力省略対策でも本文は載せない）。
本文の配送は会話の文脈を消費し、スキルと読込表による読込と二重の経路になるためである。

生成関数の呼び出しは本書「通知本文の整形例」を参照する。

- Pythonでエージェントへ伝える定型の文言は`agent_toolkit._hooks.notice_text`の定義へ置き、呼び出し元から名前付きの値を渡す。
  文言管理の分散を防ぐため、値の並べ方と表示範囲は`notice_render`に集約し実行側へ定型文を書き戻さない。
- block通知は`block_formatter`、warn通知は`formatter`か`warning_formatter`で整形し、定義で解消手段の`fix`を本文と分ける。
  `fix`が空か空白だけなら`ValueError`を送出し、整形関数は本文の末尾へ`次の操作: <fix>`の行を足す。
- `agent-basics:agent-hook-design/SKILL.md`「通知本文の整形」は、次の本文にも適用する。
  TypeScript製のhookの定型は`agent-toolkit/hooks/automated_message.ts`に置き、`automatedMessage`で包む。
  Pythonの`agent-toolkit/agent_toolkit/_common/next_action.py`が組み立てる次の操作にも同じ基準を使う。
- 通知の反復と配送の記録は`agent_toolkit._hooks.notice`で管理する。
- エージェント宛ての通知は本文3,000文字、1回のhook応答は合計6,000文字以内に収める。
  ホスト別の上限が厳しければそちらも守る。
  コンテキスト浪費を防ぐため新しい通知は既存通知と重複させず、同一会話では初回または状態変化時だけ返して同じ本文を反復しない。
  共通の配送枠に収まる代表例を出力契約のテストに含める。

## 出力フィールドの使い分け

- イベントごとの出力契約は、`agent-toolkit/agent_toolkit/_testing/hook_output_contract.py`が公式のHooksリファレンスからJSON Schemaで定義する。
  `agent-toolkit/agent_toolkit/_hooks/output_contract_test.py`が、登録済みのすべてのhookの出力をその契約で検証する。
- 永続のログは`_hooks.stop_session.append_stop_log`などの専用のAPIで書く。

### UserPromptSubmit

- Claude Codeの`UserPromptSubmit`のpayloadは、セッションの現在の名前を`session_title`に持つ。
- Pythonのコマンドhookは`hookSpecificOutput.sessionTitle`でタイトルを設定し、注記は同じオブジェクトの`additionalContext`に入れて返す。
- 手動設定の上書き消失を防ぐため、現在の名前が空か前回自動設定名と一致するときだけ更新し、ユーザー設定のタイトルはそのまま保つ。
- 命名用の種別は`PostToolUse(Skill)`と手動起動時の`UserPromptSubmit`が状態へ記録し、タイトルは`process-loop`の環境印と計画名から決める。
- 未対応ホストでのスキーマエラーを防ぐため、`sessionTitle`の出力はClaude Codeだけに限定し他ホストでは出さない。

### 委譲先で配送本文を検証する

ホストを起動せず、`.claude/skills/develop-dotfiles/SKILL.md`「テスト配置」の `isolated_development_state(root)` 内で `user_prompt_submit` に合成JSONを渡す。
通常発話の対照は子から `AGENT_TOOLKIT_OWNER_SESSION` を除いて `AGENT_TOOLKIT_DELEGATED_SESSION=0`、委譲先の対照は別の隔離先で `AGENT_TOOLKIT_DELEGATED_SESSION=1` とする。
各回の標準出力・標準エラー・終了コードを分けて保存し、通常発話向けの注記が通常発話の対照だけに現れることを確かめる。

## 起動通知と発火の仕様

- `SessionStart`は`agents_server`の委譲先でも発火し、`SubagentStart`は`Agent`ツールのサブエージェントの起動時だけ発火する。
- `agent-toolkit/agent_toolkit/_hooks/rules_context.py`は、`SessionStart`で委譲先を判別してメイン向けの案内を除く。
  `SubagentStart`では、委譲先の入口`agent-toolkit/skills/delegate/references/subagent.md`を読む指示と`atk`の所在を足す。
  起動時の文脈肥大化を防ぐため、両通知の内容は上記の入口案内と必要な警告だけに限定する。
  委譲先の判別には環境変数`AGENT_TOOLKIT_DELEGATED_SESSION`と`AGENT_TOOLKIT_OWNER_SESSION`を使う。
- `Stop`と`SubagentStop`の判別は`agent-toolkit:host-claude-code/SKILL.md`「委譲先での発火」に従う。

## 通知本文の整形例

```python
from agent_toolkit._hooks.notice import formatter

_llm_notice = formatter("myplugin/myhook")
```
