# オーケストレーターの記録と照会

選定・配分・処理中の取り込みと不良の処置の手順は `agent-toolkit:process-wi/SKILL.md` の「選定」から「all-repos」までの節にあり、本書は記録の所在だけを持つ。

| 記録 | 所在・照会 |
| --- | --- |
| 選定原本 | managed-temp直下の `pick-wi.yaml` |
| 直前の同期結果 | `state_dir` の `sync-report.json` |
| 横断状況 | `atk status` |
| 要対応の全件 | `atk run-script progress-check-detail` |
| 着手・再開の記録 | `atk run-script plan-progress --handoff` |
| 現在のWI状態 | `atk wi list --state=all` |

選定YAMLの公開入力契約は `atk run-script pick-wi-check -- --help` にある。
