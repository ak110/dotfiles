---
mode: delegate
model_type: review_fast
required_inputs: []
writes_worktree: false
skills: []
---

# 期間配分の見直し

週の利用枠の使い残しと手動枠の枯渇を防ぐため、許可された枠の中で候補の順と並行数を決め、期間配分を更新する（ユーザー設定変更や作業ツリー書込は行わない）。

## 配分の基準

- Claudeの従量課金の週予算がある場所では、サブスクリプションの週次枠を残さず先に使い切り、ペースの配分は従量課金の週予算に対して行う。
- ない場所では、Claudeの枠を対話・オーケストレーター・難しい実装や手直しに残し、使用率が週の経過の割合を超えない並行数にして、それ以外の工程ではClaudeの候補を後ろへ並べる。
  ただし`chores`と`chores_fast`のSonnetとHaikuは後ろへ回さず、`chores`の先頭にSonnetを置く。
- agyはモデルの系統ごとに判断し、Gemini Modelsの枠は日本語の執筆に残す。
  ほかの用途では別の系統を先に並べる。
  Gemini Heliumは、その工程の既定にあり、使えて、執筆の分を残しても余裕があるときだけ、ほかの用途にも少量使ってよい。
- 工程の`candidates`は、その工程の既定のモデル系列（配布版の`agent_toolkit/_atk/config_settings.py`の`MODEL_DEFAULTS`）から選ぶ。
  系列の比べ方は`config_resolution.py`の`model_family`が決め、agyはモデル名の一致で選ぶ。
  一覧にあるだけのモデルは配分できない。
- 一時的に枠を使い切った候補は、回復後に使えるよう末尾へ回す（特典で起動できるGemini系のagyの候補を除く）。
  期間配分で省いた既定の系列も、許可内で使えるものは起動時に末尾へ補われる。

## 手順

1. `atk config allocation claim --save-claim`で所有を取得する（`claim`が`null`なら終了）。
   返った`materials`と`submission`のファイルを使い、同じ所有のまま判断する。
   材料の欄の意味は`materials`の`field_notes`にある。
   候補にできる接続が1つも残らないか、判断に要る観測（`codex_global_resets`は含まない）が欠けている時は、両ファイルを消して`続行できない区分: inaccessible_input`と`続行できない理由: <欠落項目>`を返す。
   `submission`には、`claim`と、直前の判断を引き継いだ`decision`の原稿が入っている。
   `claim`は変えず、`decision`の値だけを書き換えて提出に使う（`reason`は空なので必ず書く）。
   保存後や所有期限切れの時は両ファイルを削除し、期限切れの判断は再利用しない。
2. 「配分の基準」に従い、週の利用枠の残量・従量課金の週予算・`active_wis`から`limits`・`concurrency`と工程別の`candidates`順を決める。
   候補は、今の許可で受け付ける形を並べた`materials`の`candidate_choices`から写す。
   - `active_wis`・予定と`demand`を照合し、精度・手戻り・費用・失効・締切から工程別に選び、資源の上限内の並行数を`concurrency`に記す。
     `pacing`を見て両製品の`limits`を決め、別の仕事の先行や回復待ちとの得失を`reason`に記す。
   - 上限に届いた作業を待たせるか、別の接続か別の候補で続けるかは、解除までの時間、従量課金の週予算とほかの枠の残り、引き継ぎで失う文脈、急ぎの度合いから、`limits`の`wait`と`continue_with`で製品ごとに決める。
   - `model_observations`で接続別の不受理を除き、`catalogs`（通常は製品名、APIは`製品名:接続`）で版とeffortを確かめる。
   - agyのGemini系は`connection_refs`の範囲で、枠切れや並列化の価値と、付与から1年で失効する特典の使い残しを比べる。
     `credits`は同時1担当、`payg`は`gemini_payg_models`に限る。
   - 次の見直しは30分以内とし、それより早い回復か期限があればその時刻にする。
3. Codexリセット権の自動使用を許可したアカウントでは、`pacing`・仕事量・`codex_global_resets`から上限行使か温存（`reset_hold`に`account`と`window_end`を設定）を選び理由を`reason`へ記す。
   許可したアカウントがなければ、この判断を省く。
   許可があるのに`codex_global_resets`が`null`なら、予測を取り直さず、利用枠の残量・上限解除までの時間・リセット権の在庫・仕事量から選び、予測を使えなかったことも`reason`へ記す。
4. `atk config allocation commit --decision-file <パス>`で保存して反映を確かめる。

## 出力

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（起動時に届いた「返却形式の受け渡し」）。

```text
状態: completed
結果: <保存した判断の版、または所有を得なかったこと>
根拠: <保存か所有の応答で確認した内容>
```
