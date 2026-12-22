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
採番の区分と互換性の決め方は`agent-basics:design-standards/SKILL.md`「設計の判定順」に従う。

### 検証とCI

1. `agent-basics:check-execution`で公開候補と取り込み前の基点から検証対象を選ぶ。
2. CIが覆わない範囲はプロジェクト規範、明文がなければCIの実行設定・有効なチェック・参照設定・実行環境の比較で特定し、push前に手元で検証する（範囲は`agent-basics:check-execution`「ローカルとCIの分担」）。
3. CIと重なる検証は欠陥の流出・待ち時間・再pushとCPUの費用・同じtreeと条件での成功記録の再利用を比べ、省略や待ちの根拠を残す。

詳細は`agent-toolkit:publish-changes/references/ci-checks.md`および`agent-toolkit:publish-changes/references/ci.md`を参照する。

#### 公開先に対応するCI定義の判定

`.github/workflows`やGitLab CI設定から`CI定義なし`・`CI実行対象外`・`run未登録`を正確に切り分け、未登録や照会失敗を通過と誤認しない。

### push前

`git remote get-url --push`と宛先完全refが認可範囲と一致し、保存データ非互換などの取り消せない影響に保護があることを確かめる。
`--no-verify`なしの`git push --dry-run --porcelain`を通した引数でpushする（`process-wi`公開担当は`atk run-script publish-candidate`を使用）。

### CIの待機

push前にbaselineを作り、`atk run-script wait-ci`をバックグラウンドで実行して同一ref・完全SHAのCI完了と全ジョブ成功を確かめる。
baselineのない送信済み候補は`--wait-sha <完全SHA>`で待つ。
GitLabで別プロジェクトの下流パイプラインが必須なら監視対象外なので別に成功を確かめる。
先行runを取り消す同時実行グループでは、必要な先行CIを次のpush前に検収する。

#### 公開状態の4項目

`git ls-remote`の公開先refと送信した完全OIDの一致を確かめる。
常駐はこれに宛先の認可・検証済みtree・統合の証拠を加える。
単回はベース一致・公開すべき未push分なし・rebaseやmergeなどの進行なしを加える。

### プロジェクト固有の公開後の操作とリリース

CI通過後に認可済みのPR/MRマージ確認・タグ・リリースを実行する。
`merge_from`登録系統があるリポジトリではリリース前に次のコマンドで未取り込みcommitがないか確認する。

```sh
git -C <対象リポジトリの絶対パス> fetch origin
git -C <対象リポジトリの絶対パス> log --oneline origin/<取り込む側>..origin/<取り込み元>
```

## 注意点

### CI失敗の証拠と対処

`wait-ci`保存ログやジョブ単位API（64KiB欠落があり得る`gh run view --log-failed`は避ける）で全失敗ジョブを調べ、原因と今回変更への帰属を`agent-basics:bugfix`で切り分ける。
今回変更起因および公開阻害欠陥は修正し、push前に新しいbaselineを作って再監視し、前回失敗したジョブが新しい実行に含まれて成功したことを確かめる。
無関係な失敗は`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」で扱う。
push済みブランチでamend/fixup＋`--force-with-lease`を使えるのは、リモートHEAD指し先でなくforce push禁止でもなく他ブランチ未包含の作業ブランチに限る。
3条件を1つでも満たさない場合は通常commitを積む。

### 公開工程の続行不能の受渡し

権限不足や外部障害で公開担当が続行不能になった場合は、push済みSHA・公開先・完了済み工程・baselineパス・解除条件を返却および記録へ明記して委譲元へ引き渡す。

### 公開工程の続行不能からの再開

障害や承認待ちが解消した後は、引き継いだ到達点を現物と照合し、完了済みの採番やpushを繰り返さず未完了工程だけを再開する。
