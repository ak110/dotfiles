# 監査記録: プロジェクト指示

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## プロジェクト指示のAGENTS.md対応：2026年9月20日

2026年9月20日、Claude Code v2.1.277の公式リリースノート<https://github.com/anthropics/claude-code/releases/tag/v2.1.277>で、`CLAUDE.md`が無いプロジェクトで`AGENTS.md`を読む機能が追加されたことを確認した。
再検証は同バージョンのリリースノートを読み、`AGENTS.md`対応の記載を確認する。

## プロジェクト指示のCLAUDE.mdアダプター：2026年9月26日

2026年9月26日、Claude Codeの公式文書<https://code.claude.com/docs/en/memory.md>で、設定を変えていない状態では`CLAUDE.md`・`.claude/CLAUDE.md`・`CLAUDE.local.md`のいずれかがあると`AGENTS.md`を読まないことを確認した。
該当する記載は次のとおりである。

```text
Because `CLAUDE.local.md` counts, adding one to keep your own uncommitted instructions in a project that relies on `AGENTS.md` stops Claude from reading `AGENTS.md` for you.
```

同日、Claude Code 2.1.283の`claude -p --model haiku`で観測した。
合言葉を書いた`AGENTS.md`と`CLAUDE.local.md`だけを置いたディレクトリでは、合言葉を答えなかった。
`claudize`が置く`# CLAUDE.md`と`@AGENTS.md`の2行のアダプターを加えると、合言葉を答えた。
再検証は同じ構成の一時ディレクトリで、アダプターの有無ごとに`claude -p`へ合言葉を尋ねる。

## 個人の規範とスキルの共通の置き場所：2026年12月27日

2026年12月27日、LinuxでHOMEを隔離し、規範とスキルに書いた目印の文が会話の最初の入力に何回入るかを数えた。
Claude Code 2.1.358とOpenCode 1.19.6は送信本文を手元の記録用サーバーで受け、Codex 0.180.0は`codex debug prompt-input`で見た。
Antigravity CLI 1.6.4は送信本文を取れないため、モデルに文脈中の目印を数えさせた。

- Claude Codeは、`~/.claude/rules/`の下のディレクトリのリンクの先を読む。
  `@`での取り込みは、ファイルを指せば届き、ディレクトリとglobでは届かない。
- Claude Codeは`~/.agents/skills/`を読まず、ほかの3つは読む。
  OpenCodeは、`~/.claude/skills/`に同じ実体へのリンクがあっても1つだけ出す。
- Codexの`~/.codex/AGENTS.md`には`project_doc_max_bytes`の上限がかからず、`AGENTS.override.md`があると届かない。
- Antigravity CLIは、frontmatterに`trigger`のない規範を捨て、規範1ファイルを展開した後の24,000バイトで切る。
- OpenCodeの`instructions`は、`~`で始まるパスと`*.md`を読み、`/**/*.md`は読まない。

同日、Windows（stheno）でも同じバージョンのClaude CodeとCodexを確かめた。
Claude Codeはジャンクションの先の規範とスキルを1回ずつ読み、Codexは`AGENTS.md`の区間を1回読んだ。
chezmoi 2.74.2は、配布先の途中にジャンクションがあると`unsupported file type`で失敗する。
WindowsのAntigravity CLIとOpenCodeは確かめていない。
再検証は、`chezmoi apply`の配布先と`HOME`を一時ディレクトリに向け、`~/.config/opencode`を作ってから`connect_personal_norms.run()`を実行した後に、同じ方法で目印を数える。

## 個人の規範の置き場所の移動とサブディレクトリ：2026年12月28日

2026年12月28日、Linuxで`~/.agents/rules/`に置いた規範の届き方を数えた（CLIのバージョンは前節と同じ）。
Claude Code・Codex・OpenCodeは前節と同じ方法、Antigravity CLIは本節の末尾の、会話の記録を読む方法で数えた。

- `~/.agents/rules/`に置くだけでは、Claude Code・Codex・OpenCodeのどれにも届かない。
- Claude Codeは、リンクの先のサブディレクトリを深さによらず読み、循環するリンクがあっても1つの規範を1回だけ読む。
- OpenCodeの`instructions`は、`*/*.md`と`**/*.md`では下の段を読まず、`sub/*.md`のようにディレクトリごとに書けば読む。
  `instructions`に書いた1つのファイルは、37万バイトでも末尾まで届く。
- Antigravity CLIは、`~/.gemini/config/rules/`の`%2F`を含む名前のファイルを読む。
  ホームを作業フォルダーにすると`~/.agents/rules/`も探すが、`trigger`のない規範は捨てるので、写しと二重にならない。
- つなぐ処理の後は、直下・サブディレクトリ・リンクの先・旧い場所の規範が、4つのCLIに1回ずつ届く。
  元を消すか内容を変えて処理をやり直すと、消した規範は届かず、変えた規範は新しい内容だけが届く。

同日、Windows（stheno）でも、Claude Code 2.1.358・OpenCode 1.19.5・Codex 0.180.0へ、サブディレクトリ、ジャンクションの先、旧い場所の規範が1回ずつ届き、変えた規範は新しい内容だけが届いた。
Codexは`USERPROFILE`を差し替えても元のホームを読むため、隔離には`CODEX_HOME`を指定する。
Antigravity CLI 1.6.4は、`%2F`を含む名前の規範を作業フォルダーから読むことと、`~/.gemini/config/rules/`の規範を読むことを別々に確かめた。

Antigravity CLIは、モデルに送った本文を`~/.gemini/antigravity-cli/conversations/<会話ID>.db`の`gen_metadata`に残す。
利用枠がなく応答が失敗した会話にも残るため、これで数えた（同じ本文が2組入るので、`GEMINI.md`の区間の数と比べる）。
再検証では、`unshare -rm`の中で一時ディレクトリを`~/.gemini/config/rules`と`~/.agents`へ`mount --bind`し、`agy --no-server -p`の後にこの表を読む。
ログインと設定を複製も変更もせずに、実物で確かめられる。
