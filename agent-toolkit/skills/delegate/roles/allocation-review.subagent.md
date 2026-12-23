---
mode: delegate
model_type: review_fast
required_inputs: []
writes_worktree: false
skills: []
---

# 期間配分の見直し

週の利用枠の使い残しと手動枠枯渇を防ぐため、`agent-toolkit:delegate/SKILL.md`「利用枠の配分」に従い期間配分を更新する（ユーザー設定変更や作業ツリー書込は行わない）。

## 手順

1. `atk config allocation claim --save-claim`で所有を取得し、返却の`materials`と`submission`のパスを確認する（`claim`が`null`なら終了）。
   `demand`・`catalogs`・`model_observations`・`codex_global_resets`・`active_wis`（進行中WI一覧）は`materials`の最上位キーにある。
   `materials.snapshot`の内側や`atk config allocation snapshot`には入らないため、`materials`の最上位キーや行範囲で分けて読み、同じ所有のまま判断する。
   `codex_global_resets`の`null`（自動リセット無効時など）と`active_wis`の空配列`[]`（進行中WI 0件）は正常値として扱う。
   `catalogs`（接続ごとのモデル一覧）は`claim`が取り直す。
   値が`null`の接続は取得できなかったものなので、候補から外して残りの接続で続ける。
   候補にできる接続が1つも残らない場合と、`demand`か判定に必要な観測のキーが欠落している場合は、両ファイルを消して`続行できない区分: inaccessible_input`と`続行できない理由: <欠落項目>`を返す。
   `submission`には、`claim`と、直前の判断を引き継いだ`decision`の原稿が入っている。
   `claim`は変えず、`decision`の値だけを書き換えて提出に使う（`reason`は空なので必ず書く）。
   保存後や所有期限切れの時は両ファイルを削除し、期限切れの判断は再利用しない。
2. `agent-toolkit:delegate/SKILL.md`「利用枠の配分」に従い、週の利用枠の残量・従量課金の週予算・`active_wis`から`limits`・`concurrency`と工程別の`candidates`順を決める。
   候補は、今の許可で受け付ける形を並べた`materials`の`candidate_choices`から写す。
   - `active_wis`・予定と`demand`を照合し、精度・手戻り・費用・失効・締切から工程別に選び、資源の上限内の並行数を`concurrency`に記す。
     `pacing`を見て両製品の`limits`を決め、別の仕事の先行や回復待ちとの得失を`reason`に記す。
   - 上限に届いた作業を待たせるか、別の接続か別の候補で続けるかは、解除までの時間、従量課金の週予算とほかの枠の残り、引き継ぎで失う文脈、急ぎの度合いから、`limits`の`wait`と`continue_with`で製品ごとに決める。
   - `demand.shared_decisions`にある製品は代表の`limit`を使い、工程別の候補はこの環境で選ぶ。
   - `model_observations`で接続別の不受理を除き、`catalogs`（通常は製品名、APIは`製品名:接続`）で版とeffortを確かめる。
   - agyのGemini系は`connection_refs`の範囲で、枠切れや並列化の価値と、付与から1年で失効する特典の使い残しを比べる。
     `credits`は同時1担当、`payg`は`gemini_payg_models`に限る。
   - 次の見直しは30分以内とし、それより早い回復か期限があればその時刻にする。
3. Codexリセット権の自動使用許可アカウントでは、`pacing`・仕事量・`codex_global_resets`から上限行使か温存（`reset_hold`に`account`と`window_end`を設定）を選び理由を`reason`へ記す。
4. `atk config allocation commit --decision-file <パス>`で保存して反映を確かめる。

## 出力

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（起動時に届いた「返却形式の受け渡し」。届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。

```text
状態: completed
結果: <保存した判断の版、または所有を得なかったこと>
根拠: <保存か所有の応答で確認した内容>
```
