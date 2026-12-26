from __future__ import annotations

import dataclasses
import pathlib
from collections.abc import Callable

from agent_toolkit._common import plugin_manifest, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.plugin_roots import PluginRootError


def manifest_version(root: pathlib.Path) -> str | None:
    return plugin_manifest.text(plugin_manifest.load(root), "version")


@dataclasses.dataclass(frozen=True)
class RuntimeCode:
    root: pathlib.Path
    version: str | None

    @classmethod
    def capture(cls, root: pathlib.Path) -> RuntimeCode:
        root = root.resolve()
        return cls(root, manifest_version(root))

    def check_role[T](self, stage: str, document: pathlib.Path, operation: Callable[[], T]) -> T:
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
                action = (
                    "`--role`へ役割文書の絶対パスではなく役割名（例: `exec`）を渡して、同じ`atk agents start`を再実行する"
                    "（起動する`atk`と同じ配布物の役割文書が使われる）。"
                    "それでも失敗する場合は、元診断の入力・文書を直す"
                )
            raise ActionableError(f"{context}元診断: {error}", next_action=action) from error
