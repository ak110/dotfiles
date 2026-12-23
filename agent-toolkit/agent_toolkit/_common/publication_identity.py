"""登録簿への書き込みと照合に使う、書き込み元のプロセスの身元。  pyfltr: allow-comment"""

from __future__ import annotations

import contextvars
import dataclasses

from agent_toolkit._common.process_identity import ProcessIdentity


@dataclasses.dataclass(frozen=True)
class PublicationIdentity:
    owner: ProcessIdentity | None
    server_instance: str | None
    effort_receiver: ProcessIdentity | None


CURRENT: contextvars.ContextVar[PublicationIdentity | None] = contextvars.ContextVar("registry_owner", default=None)
"""束ねた身元。Noneなら、このプロセス自身の身元を使う。  pyfltr: allow-comment"""
