# 定期点検と維持作業

スーパーバイザーから定期点検（`periodic`）が届いた時の確認と記録手順を定める。

## キューの再判定（`queue`）

- `atk wi process-loop candidates --pull`で新規・回答済み・待ち期限到来のWIを取り込み、`agent-toolkit:process-loop/SKILL.md`「選定」に従って空きレーンへの配分と`judgment selection`の更新する。
- Google Tasks連携項目がある場合は`atk wi glatasks update --list-id <list_id> --task-id <task_id> --status running`で着手し、AWI登録後に完了更新する。

## 効率の点検

- `atk run-script wi-stage-costs -- period --since <24時間前> --until <今> --table`および`atk run-script cost-metrics -- --only efficiency`で直近の1件あたりコストと効率指標を確認する。
- 期限切れの運用指示は`atk wi process-loop judgment directive --clear --id <ID>`（伝言解除は`atk wi process-loop tell --release <ID> --note <理由>`）で整理する。
  整理と確認の完了後に`atk wi process-loop periodic-done efficiency`を実行する。

## 画面への点検報告

- `atk wi process-loop snapshot`と公開計画から公開見込み時期と待ち条件だけを簡潔にまとめる（WI一覧は自動表示されるため書かない）。
  まとめた本文は`atk wi process-loop judgment report --checked-at <点検時刻> --file <本文の絶対パス>`で記録する。
- アラートの有無は`atk wi check-alerts --target-repo <作業ツリー>`で確認する。

## 自ホストのdotfilesの更新（`dotfiles-update`）

- `atk serve versions`で稼働版と公開済みcommitの一致を確かめ、未反映の公開変更がある時だけ自ホストのdotfiles更新を適用する（同一実体と確認できないSSH別名先へは書き込まない）。
