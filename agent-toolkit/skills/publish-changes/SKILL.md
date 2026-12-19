---
name: publish-changes
user-invocable: false
description: >
  変更をpush・公開・リリースする時、公開範囲を確かめる時、CIの結果を判定し失敗に対処する時に使う。
---

# 公開工程

## 目的

認可された公開範囲と宛先・取り消せない影響を事前に確かめてからpush・CI検収・リリースを実行し、無断公開やCI未通過の放置を防ぐ（原則3・4・7）。

## 主な手順

### 公開範囲

協調モードでは依頼文と既存承認から「commitしない・commitまで・pushとCIまで・リリースまで」を判定し、範囲内の段階は尋ね直さない。

### バージョンと生成物

リリース採番が必要な公開先でのみ配布差分に応じて1回採番（MAJOR更新はユーザー明示指示時のみ）し、派生マニフェストと生成物を同期してcommitする。

### 検証とCI

CI定義がない公開先やCIが覆わない範囲はpush前にローカル検証し、CIがある公開先では検証記録再利用とCI時間を比べて事前確認範囲を選ぶ。
詳細は`agent-toolkit:publish-changes/references/ci-checks.md`および`agent-toolkit:publish-changes/references/ci.md`を参照する。

#### 公開先に対応するCI定義の判定

`.github/workflows`やGitLab CI設定から`CI定義なし`・`CI実行対象外`・`run未登録`を正確に切り分け、未登録や照会失敗を通過と誤認しない。

### push前

`git remote get-url --push`と宛先完全refが認可範囲と一致し、保存データ非互換などの取り消せない影響に保護があることを確かめる。
`--no-verify`なしの`git push --dry-run --porcelain`を通した引数でpushする（`process-wi`公開担当は`atk run-script publish-candidate`を使用）。

### CIの待機

push前にbaselineを作り、`atk run-script wait-ci`をバックグラウンドで実行して同一ref・完全SHAのCI完了と全ジョブ成功を確認し、作業ツリーの公開状態（ベース一致・未push残存なし・rebase等進行なし）を確かめる。

### プロジェクト固有の公開後の操作とリリース

CI通過後に認可済みのPR/MRマージ確認・タグ・リリースを実行する。
`merge_from`登録系統があるリポジトリではリリース前に次のコマンドで未取り込みcommitがないか確認する。

```sh
git -C <対象リポジトリの絶対パス> fetch origin
git -C <対象リポジトリの絶対パス> log --oneline origin/<取り込む側>..origin/<取り込み元>
```

## 注意点

### CI失敗の証拠と対処

`wait-ci`保存ログやジョブ単位API（64KiB欠落があり得る`gh run view --log-failed`は避ける）で全失敗ジョブの原因と今回変更への帰属を分類し、今回変更起因および公開阻害欠陥は修正して新baselineで再監視し、無関係な既存揺れはAWIへ切り出す。
push済みブランチでamend/fixup＋`--force-with-lease`を使えるのは、リモートHEAD指し先でなくforce push禁止でもなく他ブランチ未包含の作業ブランチに限る。
3条件を1つでも満たさない場合は通常commitを積む。

### 公開工程の続行不能の受渡し

権限不足や外部障害で公開担当が続行不能になった場合は、push済みSHA・公開先・完了済み工程・baselineパス・解除条件を返却および記録へ明記して委譲元へ引き渡す。

### 公開工程の続行不能からの再開

障害や承認待ちが解消した後は、引き継いだ到達点を現物と照合し、完了済みの採番やpushを繰り返さず未完了工程だけを再開する。
