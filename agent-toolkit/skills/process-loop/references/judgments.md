# 巡回の選定とレーン運用

常駐ループにおける候補選定、モデル配分、レーン進行管理の基準を定める。

## 選定

- 候補一覧は`atk wi process-loop candidates --pull`で取得し、通信失敗を候補0件と誤認しない。
  個別確認は`atk wi list --jsonl --state=processable --selection-candidates --target-repo=<絶対パス> --target-branch=auto --pull`を使う。
  語句検索は`atk wi grep --state=processable <語>`を使う。
- 選定結果は`atk wi process-loop judgment selection --file <JSON>`でまとめて記録し、外部条件待ちの再確認設定には`atk wi edit <WI> --recheck`を使う。
- 改善受付の未処置分は`atk run-script improvement-intake -- list --undecided`で確認する。
  処置は`atk run-script improvement-intake -- decide --id <受付ID> --status <区分> --reason <根拠>`で記録する。

## レーンの進め方

- 各turnでは`atk wi process-loop status`と`atk wi process-loop snapshot`で実績・滞留工程を確認し、律速になっている工程（レビュー待ち・統合待ち・公開待ち）を優先して解消する。
- レーン起動は`atk run-script lane-run -- --record <所有登録>`（または`atk agents start --arguments-file <JSON>`）で行い、結果待ちは`atk agents wait`で居座らずturnを返してスーパーバイザー通知を待つ。
- 孤立した作業リースを回収する必要がある時だけ、実プロセスの不在を確認した上で`atk wi return-to-inbox <WI> --force-lease <理由>`で解放する。
