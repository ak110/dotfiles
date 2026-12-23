# 監査記録: Codexの入出力とプラグイン

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/skills/host-codex/SKILL.md：Codex固有の入出力：2026年10月19日

2026年10月19日、Codex CLI 0.163.0で、戻り値の一部だけを表示すると識別子を失い、待機を重ねた。
戻り値全体を表示した対照では、`write_stdin`で1つの待機を回収した。
この観測は保存済みの記録の比較で、実機では再現していない。
再検証では、長時間コマンドのyield結果が`session_id`を持ち`exit_code`を持たないこと、`text(r)`で両欄と本文が保持されること、同じ識別子で終了を回収できることを比べる。
一次記録はリポジトリ外の作業記録にある。

## agent-toolkit/skills/host-codex/SKILL.md：Codex固有の入出力：2026年10月22日

WI原本の2026年10月22日の観測（Codex CLI 0.163.0）では、起動直後の`ALL_TOOLS`へstdio MCPがまだ登録されず、20秒後の別の`exec`ではagents_serverの6ツールとpyfltrが現れた。
2026年10月20日の比較記録では`tools.mcp__agents_server__start`の呼び出しが成功している。
2026年10月22日の`functions.exec`でも`ALL_TOOLS`から同じ6ツールの名前と公開説明を取得した。

再検証は同じ設定のCodex CLIで、起動直後と20秒後の別の`exec`から`text(ALL_TOOLS.map(x => x.name).filter(n => n.startsWith("mcp__")))`を実行する。
引数は該当要素の`description`のexec tool declarationから読み、同じ`exec`から`tools.mcp__agents_server__list({})`を呼ぶ。

## agent-toolkit/skills/host-codex/SKILL.md：agents_serverの二層待機：2026年11月15日

2026年11月15日、Codex CLI 0.169.0で、外側の`functions.exec`のpragma・`functions.wait`・空入力の`write_stdin`が180,000msを受理し、先に終わったコマンドは指定時間を待たずに回収できた。
同じ待機を直接行う方法と`shell`の担当に任せる方法を190秒の検体で比べ、担当に任せる方が安いとは確かめられなかった。
再検証は、有限の190秒・210秒のコマンドを1回ずつ起動し、同じ識別子で終了まで回収する。
