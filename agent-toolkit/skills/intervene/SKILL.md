---
name: intervene
argument-hint: "[入力]"
description: >
  ユーザーが`/atk-mode intervene [入力]`か`/intervene`で名指しした時や、巡回への指示や状況照会を受けた時に、
  process-loop（`atk wi process-loop run`）のオーケストレーターの様子を記録から確かめ、必要な処置を済ませ、結果と残る依頼をオーケストレーターへ伝える。
---

# 常駐ループへの介入と状況照会

## 目的

`atk wi process-loop run`の稼働状況や滞留原因を実記録から正確に把握し、ユーザーの要望（伝言・優先変更・停止再開・緊急のレーン引き取りや起票）を安全に遂行する。

## 主な手順

1. **稼働ホストと実状態の確認**: `atk wi process-loop status`と`snapshot`で稼働ホスト・会話ID・待機理由・`audit/last.md`を確かめる。
   別ホスト稼働時はその稼働ホスト上の`atk agents list`・`atk agents logs`・`atk config usage`を読む。
2. **要望の実行と伝言**: オーケストレーターが稼働中であれば二重操作を避けるため`atk wi process-loop tell`で方針や優先指示を送り（新規起票は`atk wi add`、正規停止は`atk wi process-loop stop`）、次の反応や状態変化まで確かめる。
3. **停止時の直接引き取り**: オーケストレーターや担当セッションが停止・利用枠切れで稼働していないことを`atk agents list`等で確認でき二重操作が起きない場面では、ユーザーの介入依頼を承認源として既存レーンの引き継ぎや緊急対応を直接完遂する。

## 注意点

### 判断基準

- 事実（記録・プロセス状態・WI状態）と推測を明確に分け、未確認の推測でプロセス強制終了やリース強制解除しない。
- 再起動が必要な場合は`atk wi process-loop stop`での停止完了と重複プロセス不在を確認してから元のサービスまたは端末で起動する。
- 利用枠や設定変更でUWI承認が必要な操作は`atk config approval-request`の案内を添え、承認不要の運用指示はそのまま`tell`で届ける。
