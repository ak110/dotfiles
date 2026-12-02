# 引き継ぎ再レビューの起動

前の担当が続けられるかをdelegateの継続と新規起動の判断で決める。
交代する場合は、新しい担当が前回の確認範囲・結果を再利用し、未確認の範囲を検収できるよう、次の入力をそろえてから起動する。

1. 前回の開始時点とHEADは保存済みのレビュー返却から取得し、Git管理外の文書は前回の識別子と本文の複製を使う。
   比較元の実在を確かめ、その記録ファイルの絶対パスを `前回確認版` とする。
   取得できない場合は、欠けたHEADか本文の取得元を委譲元へ報告する。
   前回確認版の引き継ぎ情報と一緒に、前のレビュー指摘管理表の絶対パスも渡す。
2. `レビュー種別: 引き継ぎ再レビュー`と、exec-reviewの「起動」で決めた基準ごとの入力をそろえる。
   exec-reviewの「起動」の手順3で該当する起動方法の資料も使う。
3. `round`はexec-reviewの「ラウンド番号の保持先」で決める。
   `review_contract`は`agent-toolkit:exec-review/references/review-contract.md`「`review_contract`の生成」で作り直す。
   前の表が現行の`.exec-review.tsv`で実行レビューの行だけを持つ場合は、複製せず別セッションでも同じ絶対パスを`atk review-table add`・`respond`・`recheck`・`show`へ渡す。
   旧形式などで書き込めない表は`atk review-table show <前の表の絶対パス> --format=jsonl`で読み、まだ有効な指摘だけを新しい`.exec-review.tsv`へ`atk review-table add <新しい表の絶対パス> --round <番号> --track exec-review --items-file <指摘原稿の絶対パス>`でまとめて登録する。
4. `引き継ぎ記録先`の`（継続）`の表記はdelegateの委譲文の作り方に従い、`rewrite_map`は`extra_params`で渡す。
