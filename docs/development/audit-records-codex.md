# 監査記録: Codexの入出力とプラグイン

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/skills/host-codex/SKILL.md：Codex固有の入出力：2026年10月19日

2026年10月19日、Codex CLI 0.163.0で、戻り値の一部だけを表示すると識別子を失い、待機を重ねた。
戻り値全体を表示した対照では、`write_stdin`で1つの待機を回収した。
この観測は保存済みの記録の比較による。
再検証では、長時間コマンドのyield結果が`session_id`を持ち`exit_code`を持たないこと、`text(r)`で両欄と本文が保持されること、同じ識別子で終了を回収できることを比べる。
一次記録はリポジトリ外の作業記録にある。

## agent-toolkit/skills/host-codex/SKILL.md：Codex固有の入出力：2026年10月22日

WI原本の2026年10月22日の観測（Codex CLI 0.163.0）では、起動直後の`ALL_TOOLS`へstdio MCPがまだ登録されず、20秒後の別の`exec`ではagents_serverの6ツールとpyfltrが現れた。
2026年10月20日の比較記録では`tools.mcp__agents_server__start`の呼び出しが成功している。
2026年10月22日の`functions.exec`でも`ALL_TOOLS`から同じ6ツールの名前と公開説明を取得した。

再検証は同じ設定のCodex CLIで、起動直後と20秒後の別の`exec`から`text(ALL_TOOLS.map(x => x.name).filter(n => n.startsWith("mcp__")))`を実行する。
引数は該当要素の`description`のexec tool declarationから読み、同じ`exec`から`tools.mcp__agents_server__list({})`を呼ぶ。

## agent-toolkit/skills/host-codex/SKILL.md：Codex固有の入出力：2026年12月27日

2026年12月24日から27日のeuryaleのCodex（12月27日の時点で0.180.0）の会話記録を調べた。
外側は`functions.exec`のセルの1行目の`// @exec: {"yield_time_ms": ...}`、内側はセルの中の`write_stdin`の`yield_time_ms`を指す。

- 外側の指定なしで内側だけを60秒以上にしたセルは、32件中31件が31秒で、終了を待たずに戻った。
- 外側を910,000ミリ秒にし、300,000ミリ秒の`write_stdin`を3回繰り返したセルは、900秒を1回の応答で待てた。
- 内側の上限は、0.180.0の実体に入っている`write_stdin`の宣言「empty polls wait 5000-300000 ms by default」による。
- 追送の時刻（ランナーのDBの`messages`のうち`kind='send'`の`created_at`）と比べると、セルの実行中に追送が届いた29件は、どれも5秒以内に`cell_id`を返して戻った。
  開始から20秒を超えていた15件では0.5秒以内に戻り、1.1秒以内に追送の本文が会話へ入ったため、1つのセルで待つ長さは制限しない。

再検証は次のとおりである。

1. `~/.codex/archived_sessions`と`~/.codex/sessions`の記録で、`call_id`が同じ`custom_tool_call`と`custom_tool_call_output`の時刻の差を、待った時間とする。
2. `input`の1行目の`@exec`の有無と、内側の`yield_time_ms`の値で分け、出力が`Script running with cell ID`か`Script completed`かを数える。
3. 上限は、`codex`の実体から`empty polls`を検索して読む。
4. 追送は、`~/.local/state/agent-toolkit/agents-runner/state.db`の`messages`を、`conversations`の`conv_id`（記録のファイル名の末尾のID）で会話へ対応付け、2つの時刻の間に`created_at`があるものを数える。

## agent-toolkit/skills/host-codex/SKILL.md：agents_serverの二層待機：2026年11月15日

2026年11月15日、Codex CLI 0.169.0で、外側の`functions.exec`のpragma・`functions.wait`・空入力の`write_stdin`が180,000msを受理し、先に終わったコマンドは指定時間を待たずに回収できた。
同じ待機を直接行う方法と`shell`の担当に任せる方法を190秒の検体で比べ、担当に任せる方が安いとは確かめられなかった。
再検証は、有限の190秒・210秒のコマンドを1回ずつ起動し、同じ識別子で終了まで回収する。
