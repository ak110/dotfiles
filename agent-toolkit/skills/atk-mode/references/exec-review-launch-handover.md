# 引き継ぎ再レビューの起動

前の担当が続けられるかを`agent-toolkit:atk-mode/playbooks/delegation-recovery.md`「継続と新規起動」で判断する。
交代する場合は、新しい担当が前回の確認範囲・結果を再利用し、未確認の範囲を検収できるよう、次の入力をそろえてから起動する。

1. 前の担当の引き継ぎ記録から、前回レビューの開始時点とHEAD、Git管理外の文書の識別子と本文の複製のパスを持つ記録ファイルを開く。
   比較元の実在を確かめ、その記録ファイルの絶対パスを `前回確認版` とする。
   取得できない場合は、欠けたHEADか本文の取得元を委譲元へ報告する。
2. `レビュー種別: 引き継ぎ再レビュー`と、`agent-toolkit:atk-mode/playbooks/exec-review-loop.md`「起動」で決めた基準ごとの入力をそろえる。
   同節の手順3で該当する起動方法の資料も使う。
3. `round`は同手順書「ラウンド番号の保持先」で決める。
   `review_contract`は`agent-toolkit:atk-mode/references/review-contract.md`「`review_contract`の生成」で作り直す。
4. `引き継ぎ記録先`の`（継続）`の表記は`agent-toolkit:atk-mode/references/delegation-prompt.md`「引き継ぎ記録先」に従い、`rewrite_map`は`extra_params`で渡す。
