export const toolDescription = "作業の途中で、ユーザーにそのまま読んでもらう内容を送る。作業の実況や最後の回答には使わない。最後の回答は通常のテキストで届く。";
export const recoveryRoute = "自動終了など送信後にツールを呼ぶ完了報告は kind: completion で送る。拒否後は通知の `body_ref` だけで保存本文を渡し、修正が必要な場合だけ本文の該当箇所を編集する。";
export const questionRoute = "回答を求める質問・選択と操作の承認は、ツール一覧に`AskUserQuestion`があればそれで尋ね、なければmessageで送る。";

export function reportWarnings(_message: string, _deliveryId?: string, _skipped: readonly string[] = []): string[] {
  return [];
}
