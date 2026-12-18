"""起動時の実装と後から読む役割資源のバージョンを、起動前の失敗診断へ対応付ける。"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
from collections.abc import Callable

from agent_toolkit._common import task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.plugin_roots import PluginRootError


def manifest_version(root: pathlib.Path) -> str | None:
    try:
        data = json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) and version else None


@dataclasses.dataclass(frozen=True)
class RuntimeCode:
    root: pathlib.Path
    version: str | None

    @classmethod
    def capture(cls, root: pathlib.Path) -> RuntimeCode:
        root = root.resolve()
        return cls(root, manifest_version(root))

    def check_role[T](self, stage: str, document: pathlib.Path, operation: Callable[[], T]) -> T:
        """役割検査の失敗に稼働実装と役割資源のバージョンを添え、両方を取得できて一致しない場合は再接続か新プロセスからの回復を案内する。"""
        try:
            return operation()
        except (ActionableError, OSError, UnicodeError, ValueError) as error:
            if isinstance(error, PluginRootError):
                raise
            resource_root = task_documents.document_plugin_root(document)
            version = manifest_version(resource_root)
            context = (
                f"起動前の{stage}で失敗した。委譲先はまだ起動していない。"
                f"稼働実装: root={str(self.root)!r} version={self.version!r}。"
                f"役割資源: root={str(resource_root)!r} version={version!r}。"
            )
            action = error.next_action if isinstance(error, ActionableError) else "元の文書診断を直して同じstartを再実行する"
            if self.version is not None and version is not None and self.version != version:
                context += "バージョン不一致: 稼働実装と役割資源のバージョンが一致しない。"
                if all(re.fullmatch(r"\d+\.\d+\.\d+", value) for value in (self.version, version)) and tuple(
                    map(int, self.version.split("."))
                ) < tuple(map(int, version.split("."))):
                    context += "古い稼働実装が更新後の役割資源を検査している。"

                action = (
                    "ホストのMCP再接続でコードを更新し、同じstart入力を再発行する。"
                    "再接続手段がない場合は、既存の自由本文delegateを新しいプロセスから役割起動する中継として使う。"
                    "原要求・入力・全体作業契約・担当識別子と結果の受領責任を維持する。"
                    "再接続の前に、再接続後に照会できない未回収の実行や再開の入力だけを保持する。"
                    "途中成果の喪失を防ぐため稼働中の担当は一括で停止せず継続させ、再接続の後は同じ担当を照会して継続と結果の回収を引き継ぐ。"
                    "同じバージョンの新しい組でも失敗する場合は元診断の入力・文書を直す"
                )
            raise ActionableError(f"{context}元診断: {error}", next_action=action) from error
