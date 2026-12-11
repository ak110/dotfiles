# ユーザー介入と確認の判定

介入分析で除外する区分ごとに、分析結果へ記録する根拠。
区分の条件は `agent-toolkit:interpret-user-input/SKILL.md`「ユーザー介入と確認の判定」にある。

| 区分 | 根拠 |
| --- | --- |
| `single-inquiry`（単発の照会） | 発話の本文 |
| `non-changing-request`（判断を変えない追加要求） | 変更が無いことを示す本文の箇所 |
| `unexplained-refusal`（理由のない拒否・中断） | 直後の発話の本文か、発話が無いこと |
| `credential-report`（資格情報の所在の報告） | 発見箇所の位置と、所在ごとの報告UWIか同じ所在の既存報告（値は再掲しない） |
| `necessary-confirmation`（必要な確認） | 判断に必要だった値、または新たに具体化した外部仕様と確認した利用結果 |
