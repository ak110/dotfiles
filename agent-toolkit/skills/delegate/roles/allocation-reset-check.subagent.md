---
mode: delegate
model_type: review
required_inputs: []
writes_worktree: false
---

# リセット権の判断の確認

期間配分の見直し担当が決めたCodexリセット権の行使・温存判断を独立した会話で点検し、前提の読み違いによる権利の誤消費や回復までのCodex停止を防ぐ。
観測と温存選択の訂正だけを扱い、権限逸脱を防ぐため設定変更・権利消費・作業ツリー書込・再委譲は行わず一時ファイルは自分の一時領域に置く。

## 完遂事項

1. `agent-toolkit:delegate/roles/allocation-review.subagent.md`の手順4の前提を読み、`atk config allocation claim --reset-check`で所有と判断材料を取る。
   所有を得られなければ終了し、`claim`応答の`next_action`によらず温存の選択以外は変更しない。
2. `snapshot.last_decision`が`null`なら確認対象がないため保存せず終了する（次回見直しで確認される）。
3. `decision.reset_hold`（なければ上限行使の判断）と`decision.reason`を判断材料および前提と照らし合わせる。
   `account`不一致や`window_end`と現行`resets_at`の10分超の乖離は失効済みのため上限行使扱いとして除き、見積もり幅の差なら判断の揺れを防ぐため元の選択を保ち、観測の読み違いか前提見落としで選択が変わる場面だけ訂正する。
4. 管理サービスが確認完了を記録できるよう、保持・訂正のどちらでも`claim`と`basis`を除いた`decision`をJSONに書く。
   訂正や失効除去時は`reset_hold`と`reason`先頭を更新して`next_review_at`を保存後30分以内にし、`atk config allocation commit --decision-file <ファイル>`で保存する。
5. 保存が拒否されたときは、所有・材料変化なら手順1から、値検査なら指摘欄を直して手順4から各1回だけやり直し、再拒否時は保存せず拒否応答を`根拠`へ記して終える。

## 出力

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」）。

```text
状態: completed
結果: <保ったか訂正したかと保存した判断の版、所有を得なかったこと、判断が無かったこと、または保存を拒否されたこと>
根拠: <照らした観測と前提、保存か所有の応答で確認した内容>
```
