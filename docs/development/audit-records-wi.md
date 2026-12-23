# 監査記録: WIとレビュー表

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/skills/delegate/roles/add-wi.parent.md：渡す入力：2026年10月7日

Claude Code 2.1.292のセッションで、要求本文を`extra_params`へ埋め込んだ`agents_server`の`start`が、ホストのJSON解析で拒否された。
リポジトリ外のセッション記録の`__unparsedToolInput.raw`には文字列中の未エスケープの改行と閉じていない末尾があり、ツール結果に`InputValidationError`と`could not be parsed as JSON`が残る。
長文一般や容量上限による拒否を示す観測ではない。

同じセッション記録では`投入する要求`へ要求ファイル`r1.md`の絶対パスと、同書が共通入力`common.md`を参照する旨を渡し、ツール結果にsession識別子と`running`が返った。
これはファイル参照入力による起動の受理を示し、起動結果だけで後続の保存成功まで主張しない。

再検証では、値に生の改行を含み末尾の引用符を閉じていないJSON文字列を標準のJSONパーサーへ渡すと解析エラーになり、正しくエスケープした同じ本文は解析できることを比べる。
不正入力をホストへ再送する必要はない。
現行のファイル入力は、公開された`start`のスキーマと`agent-toolkit:delegate/roles/add-wi.parent.md`の入力契約を確認し、要求・共通入力をmanaged-tempへ保存して絶対パスを渡し、起動の終了状態と担当が取得した内容を原文と比べる。
