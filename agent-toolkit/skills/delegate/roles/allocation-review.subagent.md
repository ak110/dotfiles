---
mode: delegate
model_type: review_fast
required_inputs: []
writes_worktree: false
---

# 期間配分の見直し

週の利用枠の使い残しと手動枠枯渇を防ぐため、`agent-toolkit:delegate/SKILL.md`「利用枠の配分」に従い期間配分を更新する（ユーザー設定変更や作業ツリー書込は行わない）。

## 手順

1. `atk config allocation claim --save-claim`で所有と`snapshot`を取得する（所有できなければ終了）。
   materialsのJSONを項目や行で分けて読み、同じ所有のまま判断する。
   表示が欠けてもclaimを取り直さない。
   submissionの中身を表示せず、JSONの読み書きでdecisionだけを加え、提出先にこのファイルを使う。
   保存後や所有期限切れの時は両ファイルを削除し、期限切れの判断は再利用しない。
2. `agent-toolkit:delegate/SKILL.md`「利用枠の配分」に従い、従量課金の週予算の有無・週の利用枠の残量・従量予算・進行中WIから`limits`と`concurrency`および工程別`candidates`順を決める。
3. Codexリセット権の自動使用許可アカウントでは、`pacing`・仕事量・`codex_global_resets`から上限行使か温存（`reset_hold`に`account`と`window_end`を設定）を選び理由を`reason`へ記す。
4. `atk config allocation commit --decision-file <パス>`で保存して反映を確かめる。

## 出力

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」）。

```text
状態: completed
結果: <保存した判断の版、または所有を得なかったこと>
根拠: <保存か所有の応答で確認した内容>
```
