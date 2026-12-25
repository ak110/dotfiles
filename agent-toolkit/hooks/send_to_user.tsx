export const toolDescription = "作業の途中で、ユーザーにそのまま読んでもらう内容を送る。作業の実況には使わない。最後の回答は通常のテキストで届くが、作業が全部終わった時の完了報告は kind: completion で送る。";
export const recoveryRoute = "作業が全部終わった時の完了報告は kind: completion で送る（モデル別の起動コマンドで始めた会話は、ターンの後に自動で終了する）。拒否後は通知の `body_ref` だけで保存本文を渡し、修正が必要な場合だけ本文の該当箇所を編集する。";
export const questionRoute = "回答を求める質問・選択と操作の承認は、ツール一覧に`AskUserQuestion`があればそれで尋ね、なければmessageで送る。";
