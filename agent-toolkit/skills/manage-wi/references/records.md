# 回答済みUWIの取り込みと状態遷移

回答済みUWIの判断を元の作業へ反映し、継続方針の保存漏れなく閉じる手順を示す。

## 回答済みUWIの取り込み

回答済みUWIとそれを`depends_on`に持つ元項目は同一レーン（またはメイン）でまとめて扱い、UWI待機へ入れる際は別セッションでも再開できるよう`atk wi edit --append`で再開条件を元AWIへ残す。

## 回答後の状態遷移

GLATasksの方針を確かめるUWI（`source: glatasks`）は、回答が付くとそのまま選定の候補になる。
回答を受けた会話とオーケストレーターはAWIを作らずUWIも閉じず、割り当てられたレーン担当がAWIを作る。

それ以外では、非`process-wi`セッションは自セッション投入またはユーザー直接伝達のUWIだけを処理し、他セッションのUWIへ勝手に介入しない。

1. `atk wi show <UWI> --pull`で回答を取得し、`atk wi start-processing <UWI>`で押さえる。
2. 追加質問や認識差が残る場合は同UWIスレッドで返事・聞き直しを行う。
   確定した場合（ユーザーの質問に答え、残る判断がない場合を含む）は継続方針を成果物または記録用AWIへ反映したうえで`atk wi adopt`/`reject`に`--reply`と`--answer-dispositions`を添えて閉じる。
   `--reply`の答えは、閉じた後もユーザーが確認するか返信するまで`atk serve`の判断待ちに残るため、確認を待たずに閉じてよい。
3. 元項目の他UWI依存が解消していれば`atk wi start-processing`で未完了工程を再開する。

## `atk run-skill`の過去の実行のUWI

`atk run-skill`の再実行時は着手前に`atk wi show --pull --all --type=uwi --state=active --source=run-skill`で同一`scope`の未終了確認UWIを確認する。
回答済みは上記手順で反映して閉じ、未回答は重複起票せず報告用UWIの`未達・持ち越し:`へ記載する。
