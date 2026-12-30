CORRECTION_GUIDANCE = (
    "是正（不足・誤り・疑いの指摘）なら、直す前に`agent-basics:bugfix`で原因を調べ、再発防止まで決めてから返事を書く"
    "（`agent-toolkit:atk-mode`「発話を受けた最初の応答」）。"
)
ROLE = "user-reply"


def classification(shown: set[str]) -> str:
    if ROLE in shown:
        return ""
    shown.add(ROLE)
    return (
        "起動案内のある各発話について、すぐ答えられる質問と補足・認可・好みの回答にはそのまま応えてください。"
        "調査が要る発話（是正と、原因・仕組み・案の比較などの問い・提案）だけ、調査も返事も専用の担当に任せてください。"
    )


def _launch(utterance: str, name: str, *, claim: str = "") -> str:
    """読む案内では、受け手が手順を開かずにほかの仕事の合間に答えたため、起動のコマンドを渡す。
    pyfltr: allow-comment(判断の理由)
    """
    label = f"{ROLE}-{name.removesuffix('.md')}"
    recovery = f"回答待ちか起動を断られた時は`atk wi return-to-inbox {name}`で戻してください。" if claim else ""
    return (
        "調査を任せる時は、"
        f"`atk agents list`で`{label}`が動作中なら、起動せず`atk agents send-message`で追加の投稿を伝えてください。"
        f"動作中でなければ、{claim}次のコマンドで起こしてください: "
        f"`atk agents start --role {ROLE} --param 発話='{utterance}' --label {label}"
        f" --claude-quota-override 'ユーザーが返事を待っている'`。{recovery}"
    )


def launch_for_uwi(filename: str, *, shown: set[str] | None = None) -> str:
    if shown is None:
        shown = set()
    guidance = classification(shown)
    if "UWI" not in shown:
        shown.add("UWI")
        guidance += (
            "各UWIの着手後に最新の投稿と添付を読み、聞き直しへの回答待ちなら起動せず戻してください。"
            "「発話の理解」だけを投稿して止まった担当の仕事は引き継ぎます。"
            "`source: glatasks`の質問型で要求の全文が添付済みなら、起動せずレーンへ渡してください。"
            "報告への訂正は通常の返事として扱い、関連する作業へ反映してください。"
        )
    claim = f"`atk wi start-processing {filename}`に成功した時だけ、`atk wi show {filename}`を読み、まだ担当が必要なら"
    return guidance + _launch(f"UWI {filename}", filename, claim=claim)


def launch_for_wi(filename: str | None = None) -> str:
    return _launch(f"WI {filename or '<ファイル名>'}", filename or "<ファイル名から.mdを除いた名前>")


def launch_for_message(ident: str) -> str:
    """担当の名前は32文字までのため、伝言のIDのうち時刻の部分だけを使う。
    pyfltr: allow-comment(判断の理由)
    """
    return _launch(f"伝言 {ident}", ident.removeprefix("msg-").partition("-")[0])
