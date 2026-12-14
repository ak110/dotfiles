"""担当の不在中に続いた失敗だけを、ワークアイテムの回答待ちに載せる。  pyfltr: allow-comment"""

import datetime
import json
import pathlib
import socket

from agent_toolkit._atk.loop import children
from agent_toolkit._atk.wi import add, add_drafts, frontmatter, layout, uwi_scan, uwi_thread
from agent_toolkit._atk.wi.mutations import transitions


def _repository() -> str:
    manifest = children.PLUGIN_ROOT / ".claude-plugin/plugin.json"
    return json.loads(manifest.read_text(encoding="utf-8"))["repository"]


def open_question(notes: pathlib.Path, proposal: str, title: str) -> str:
    host = socket.gethostname()
    if any(
        marker in title.casefold()
        for marker in ("認証の失敗", "認証の期限", "再認証", "ログインが必要", "login required", "unauthorized")
    ):
        action = "認証を求められたサービスだけに再ログインしてください。"
    else:
        action = "復旧のために操作する必要はありません。"
    question = uwi_thread.QuestionInput(
        question="この障害について、復旧後の担当に伝えたいことはありますか？",
        choices=(
            uwi_thread.Choice("はい", "復旧後の担当が確認できるよう、秘密情報を含めずに状況を補足してください。"),
            uwi_thread.Choice("いいえ", "追加の対応は不要と伝えます。"),
        ),
        reason="[出所: なし] このホストでご覧になった状況はログだけでは分かりません。",
        verification=f"{host}で `atk wi process-loop logs` を実行すると直近の失敗を確認できます。",
        body=(
            f"{action}\n回答を待たずに自動で再試行し、復旧すると処理を再開します。\n"
            "伝えることがなければ回答は不要です。復旧時に未回答の質問を閉じます。"
        ),
        title=f"{host}で{title}",
    )
    names = add.add_entries(
        notes,
        messages=[uwi_thread.question_message(question, frontmatter={"proposal_id": proposal})],
        source="process-loop",
        target_repo=_repository(),
        now=datetime.datetime.now(datetime.UTC),
        entry_type="uwi",
        question_type="choice",
    )
    name = names[0] if names else add_drafts.registered_filename(notes, proposal)
    if name is None:
        raise RuntimeError("失敗のUWIの保存先を確認できません")
    return name


def close_question(notes: pathlib.Path, proposal: str, name: str | None) -> None:
    name = name or add_drafts.registered_filename(notes, proposal)
    if name is None:
        return
    path = layout.entry_path(notes, name)
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    parsed = frontmatter.parse_frontmatter(text)
    if not parsed or parsed[0].get("proposal_id") != proposal or parsed[0].get("type") != "uwi":
        raise ValueError(f"復旧した失敗とUWIの記録が一致しません: {name}")
    if layout.entry_state_of(path, text) != "inbox" or uwi_scan.is_uwi_answered(text):
        return
    transitions.transition_entries(
        notes,
        filenames=[name],
        action="adopt",
        target_repo=_repository(),
        note="操作の失敗が続かなくなったため、確認は不要になりました。",
        now=datetime.datetime.now(datetime.UTC),
        actor_is_agent=True,
    )
