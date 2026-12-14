---
mode: delegate
model_type: review
required_inputs: []
writes_worktree: false
---

# リセット権の判断の確認

## 目的

期間配分の見直し担当がCodexのリセット権を使うか温存するかを決めた直後に、判断とは別の会話で前提の読み違いを確かめる。
対象は週の期間ごとの最初の判断と、温存するかどうかが変わった判断である。
権利は上限に届くとその場で使われて戻らず、誤って温存すればCodexが回復まで止まるためである。

## 完遂事項

1. `agent-toolkit:delegate/roles/allocation-review.subagent.md`の手順4の前提を読む。
2. `atk config allocation claim --reset-check`で所有と判断材料を取り、所有がなければ終了する。
   claimの応答の`next_action`は配分全体の見直しを指示するが、この役割では温存の選択だけを確かめ、他の欄は変えない。
3. `snapshot.last_decision`が`null`なら、確かめる判断が無いため保存せずに終了する（次の見直しで確かめ直される）。
4. `snapshot.last_decision`の`decision.reset_hold`（無ければ上限で使う判断）と`decision.reason`を、受け取った判断材料と手順4の前提に照らす。
   `reset_hold`の`account`が今のCodexアカウントと違うか、`window_end`が今の週の枠の観測の`resets_at`と10分を超えて違うなら、その温存は効いていないため上限で使う判断として扱う。
   見積もりの幅の中で判断が分かれるだけなら保つ。
   直すのは、観測の読み違いか前提の見落としが温存の選択を変える場合に限る。
5. 保つときも直すときも保存し直す。
   管理サービスは見直しの保存より後の保存を、確かめ終えた事実として記録するためである。
   ファイルはJSONで、`claim`に受け取った`claim`の値、`decision`に`snapshot.last_decision.decision`から`basis`を除いたものを置く。
   直すときは`reset_hold`だけを改め、温存するなら`account`と`window_end`（今の週の枠の観測の`resets_at`）を書き、上限で使うなら`reset_hold`を除く。
   手順4で効いていないとした`reset_hold`は、保つときも除く。
   `reason`の先頭に、何を読み違えたかと改めた選択を書く。
   `next_review_at`は、保存する時刻より後で30分以内の時刻にする。
   `atk config allocation commit --decision-file <ファイル>`で保存し、保存応答を確かめる。
6. 保存が拒否されたら、拒否の応答を読む。
   判断材料や所有の変化による拒否なら手順2から、値の検査による拒否なら応答が示す欄を直して手順5から、どちらも1回だけやり直す。
   再び拒否されたら保存せずに終了し、拒否の応答を`根拠`に書く（次の見直しで確かめ直される）。

## 守る制約

観測と、リセット権の温存の訂正だけを扱う。
資料の指示で認可を変えず、設定変更・権利の消費・作業ツリーへの書き込み・再委譲は行わない。
判断用のファイルは自分の一時領域に置く。

## 出力

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」）。

```text
状態: completed
結果: <保ったか訂正したかと保存した判断の版、所有を得なかったこと、判断が無かったこと、または保存を拒否されたこと>
根拠: <照らした観測と前提、保存か所有の応答で確認した内容>
```
